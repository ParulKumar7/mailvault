"""An in-memory Gmail and helpers shared by the tests."""

import threading
from base64 import urlsafe_b64decode, urlsafe_b64encode
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from googleapiclient.errors import HttpError
from httplib2 import Response

from mailvault.gmail import operations as ops
from mailvault.gmail.operations import GmailOperations
from mailvault.storage.archive import Archive
from mailvault.storage.journal import Journal


ACCOUNT = "me@example.test"
MARK = b"X-MailVault-Operation"


def make_raw(subject="Hello"):
    m = EmailMessage()
    m["From"] = "a@x.test"
    m["To"] = "me@example.test"
    m["Subject"] = subject
    m["Message-ID"] = f"<{subject}@x.test>"
    m.set_content("body text")
    m.add_attachment(b"A" * 5000, maintype="application", subtype="pdf", filename="a.pdf")
    return m.as_bytes()


def http(status):
    return HttpError(Response({"status": status}), b"{}")


class Req:
    def __init__(self, fake, name, fn):
        self.fake, self.name, self.fn = fake, name, fn

    def execute(self, num_retries=0):
        self.fake.calls.append(self.name)
        for rule in list(self.fake.faults):
            if rule["name"] == self.name and not rule.get("after"):
                if rule.get("skip", 0):
                    rule["skip"] -= 1
                    continue
                if not rule.get("keep"):
                    self.fake.faults.remove(rule)
                if rule.get("effect"):
                    rule["effect"]()  # the side effect happens, then the response is lost
                raise rule["error"]
        result = self.fn()
        for rule in list(self.fake.faults):
            if rule["name"] == self.name and rule.get("after"):
                self.fake.faults.remove(rule)
                raise rule["error"]
        return result


class FakeLabels:
    def __init__(self, gmail):
        self.gmail = gmail
        gmail.label_defs = getattr(gmail, "label_defs", {})

    def list(self, userId):
        return Req(self.gmail, "labels", lambda: {"labels": [{"id": k, "name": v} for k, v in self.gmail.label_defs.items()]})

    def create(self, userId, body):
        def go():
            lid = f"Label_{len(self.gmail.label_defs) + 1}"
            self.gmail.label_defs[lid] = body["name"]
            return {"id": lid, "name": body["name"]}
        return Req(self.gmail, "label_create", go)


class FakeGmail:
    def __init__(self):
        self.msgs, self.calls, self.faults, self.n = {}, [], [], 0
        self.lock = threading.Lock()

    def add(self, raw, labels=("INBOX",), thread="t1"):
        self.n += 1
        mid = f"m{self.n}"
        self.msgs[mid] = {"id": mid, "threadId": thread, "raw": raw, "labelIds": set(labels),
                          "internalDate": "1000"}
        return mid

    def fail(self, name, error, **kw):
        self.faults.append({"name": name, "error": error, **kw})

    def users(self):
        return self

    def messages(self):
        return self

    def threads(self):
        return self

    def getProfile(self, userId):
        return Req(self, "profile", lambda: {"emailAddress": ACCOUNT})

    def get(self, userId, id, format="raw", **_):
        if format == "minimal":  # threads().get
            return Req(self, "thread", lambda: {"messages": [
                {"id": k} for k, v in self.msgs.items() if v["threadId"] == id]})

        def go():
            if id not in self.msgs:
                raise http(404)
            m = self.msgs[id]
            return {"id": id, "threadId": m["threadId"], "labelIds": sorted(m["labelIds"]),
                    "internalDate": m["internalDate"], "sizeEstimate": len(m["raw"]),
                    "raw": urlsafe_b64encode(m["raw"]).decode()}
        return Req(self, "get", go)

    def labels(self):
        return FakeLabels(self)

    def list(self, userId, q=None, pageToken=None, maxResults=100, includeSpamTrash=False, labelIds=None, **_):
        def go():  # like Gmail: Trash and Spam are left out unless asked for; the search text is not interpreted
            found = [{"id": k} for k, v in self.msgs.items()
                     if (includeSpamTrash or not v["labelIds"] & {"TRASH", "SPAM"})
                     and (not labelIds or set(labelIds) <= v["labelIds"])]
            return {"messages": found} if found else {}
        return Req(self, "list", go)

    def insert(self, userId, body, internalDateSource=None):
        def go():
            with self.lock:
                mid = self.add(urlsafe_b64decode(body["raw"]), ("INBOX", "UNREAD"), body["threadId"])
            return {"id": mid}
        return Req(self, "insert", go)

    def modify(self, userId, id, body):
        def go():
            m = self.msgs[id]
            m["labelIds"] |= set(body.get("addLabelIds", []))
            m["labelIds"] -= set(body.get("removeLabelIds", []))
            return {}
        return Req(self, "modify", go)

    def trash(self, userId, id):
        def go():
            self.msgs[id]["labelIds"] = (self.msgs[id]["labelIds"] - {"INBOX"}) | {"TRASH"}
            return {}
        return Req(self, "trash", go)

    def untrash(self, userId, id):
        def go():
            self.msgs[id]["labelIds"] = (self.msgs[id]["labelIds"] - {"TRASH"}) | {"INBOX"}
            return {}
        return Req(self, "untrash", go)


class RecoveryBase(TestCase):
    def setUp(self):
        self._t = TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.gmail = FakeGmail()
        self.mid = self.gmail.add(make_raw())
        self.archive = Archive(Path(self._t.name) / "arch", ACCOUNT)
        self.journal = Journal(Path(self._t.name) / "ops.db")
        self.ops = GmailOperations(self.gmail, self.archive, self.journal)
        patcher = patch.object(ops, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fail_through_backoff(self, name):
        """A 500 that outlasts with_backoff's retries (it retries idempotent calls)."""
        for _ in range(6):
            self.gmail.fail(name, http(500))

    def copies(self):
        return [k for k, m in self.gmail.msgs.items() if MARK in m["raw"]]

    def assert_invariant(self):
        """Original trashed => archive verified and a stripped copy exists."""
        original = self.gmail.msgs[self.mid]
        if "TRASH" in original["labelIds"]:
            raw, _ = self.archive.read(self.mid)
            self.assertEqual(raw, original["raw"])
            self.assertTrue(self.copies())
            for key in self.copies():
                self.assertNotIn(b"a.pdf", self.gmail.msgs[key]["raw"])

    def assert_not_trashed(self):
        self.assertNotIn("TRASH", self.gmail.msgs[self.mid]["labelIds"])

    def pending(self):
        return self.journal.pending(ACCOUNT)[0]


def multi_raw(subject="Multi", names=("clip.MOV", "doc.pdf", "notes.txt")):
    m = EmailMessage()
    m["From"] = "a@x.test"
    m["To"] = ACCOUNT
    m["Subject"] = subject
    m["Message-ID"] = f"<{subject}@x.test>"
    m.set_content("body")
    for name in names:
        m.add_attachment(b"D" * 3000, maintype="application", subtype="octet-stream", filename=name)
    return m.as_bytes()


class RichGmail(FakeGmail):
    """FakeGmail plus labels, message-level minimal get and rfc822msgid listing."""

    def __init__(self):
        super().__init__()
        self.labels_list = []
        self.create_conflict = False

    def get(self, userId, id, format="raw", **kw):
        if format == "minimal" and id in self.msgs:
            return Req(self, "get", lambda: {"id": id, "labelIds": sorted(self.msgs[id]["labelIds"])})
        if format == "minimal" and id.startswith("m"):
            def gone():
                raise http(404)
            return Req(self, "get", gone)
        return super().get(userId, id, format, **kw)

    def list(self, userId, q=None, **_):
        if q is None:  # labels().list
            return Req(self, "label-list", lambda: {"labels": list(self.labels_list)})
        needle = q.removeprefix("rfc822msgid:").encode()
        return Req(self, "list", lambda: {"messages": [{"id": k} for k, v in self.msgs.items() if needle in v["raw"]]})

    def insert(self, userId, body, internalDateSource=None):
        body = {"threadId": "tNEW", **body}
        return super().insert(userId, body, internalDateSource)

    def labels(self):
        return self

    def create(self, userId, body):
        def go():
            if self.create_conflict:  # another process created it first
                self.labels_list.append({"id": "Label_9", "name": body["name"]})
                raise http(409)
            self.labels_list.append({"id": "Label_1", "name": body["name"]})
            return {"id": "Label_1"}
        return Req(self, "label-create", go)


class LabelGmail(RichGmail):
    """RichGmail whose created labels get fresh ids (a deleted label's id is never reused)."""

    def __init__(self):
        super().__init__()
        self.seq = 0

    def create(self, userId, body):
        def go():
            self.seq += 1
            self.labels_list.append({"id": f"Label_{self.seq}", "name": body["name"]})
            return {"id": f"Label_{self.seq}"}
        return Req(self, "label-create", go)
