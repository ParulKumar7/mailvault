"""Runs the real MailVault app (real endpoints, real journal/archive on disk) against an in-memory fake Gmail.
Usage: python scripts/demo_server.py [port]. It never touches a real account."""

import base64
import email
import sys
import tempfile
from email import policy
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import uvicorn

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]  # the fake Gmail lives in the tests

from mailvault.accounts import Accounts  # noqa: E402
from mailvault.gmail.operations import GmailOperations  # noqa: E402
from mailvault.storage.archive import Archive  # noqa: E402
from mailvault.storage.drive import DriveStore, token_path  # noqa: E402
from mailvault.web.server import create_hub  # noqa: E402
from mailvault.web.session import SecurityLog, SessionGuard  # noqa: E402
from test_drive import FakeDrive  # noqa: E402
from test_edge_recovery import ACCOUNT, FakeGmail, Req, http  # noqa: E402


def b64(b):
    return base64.urlsafe_b64encode(b).decode()


def raw_mail(subject, sender, files, date="Mon, 12 Oct 2026 09:00:00 +0000"):
    m = EmailMessage()
    m["From"] = sender
    m["To"] = ACCOUNT
    m["Subject"] = subject
    m["Date"] = date
    m["Message-ID"] = f"<{subject.replace(' ', '')}@x.test>"
    m.set_content("Hello, see attached.")
    for name, mime, data in files:
        a, b = mime.split("/")
        m.add_attachment(data, maintype=a, subtype=b, filename=name)
    return m.as_bytes()


class DemoGmail(FakeGmail):
    def __init__(self):
        super().__init__()
        self.atts = {}

    def _payload(self, mid, raw):
        msg = email.message_from_bytes(raw, policy=policy.default)

        def walk(p, path):
            d = {
                "mimeType": p.get_content_type(),
                "filename": p.get_filename() or "",
                "headers": [{"name": k, "value": str(v)} for k, v in p.items()],
                "partId": path,
            }
            if p.is_multipart():
                d["parts"] = [walk(c, f"{path}.{i}" if path else str(i)) for i, c in enumerate(p.iter_parts())]
                d["body"] = {"size": 0}
            else:
                payload = p.get_payload(decode=True) or b""
                if p.get_filename():
                    aid = f"{mid}-{path}"
                    self.atts[(mid, aid)] = payload
                    d["body"] = {"size": len(payload), "attachmentId": aid}
                else:
                    d["body"] = {"size": len(payload), "data": b64(payload)}
            return d

        return walk(msg, "")

    def get(self, userId, id, format="raw", **kw):
        if format == "full":

            def go():
                if id not in self.msgs:
                    raise http(404)
                m = self.msgs[id]
                return {
                    "id": id,
                    "threadId": m["threadId"],
                    "labelIds": sorted(m["labelIds"]),
                    "internalDate": m["internalDate"],
                    "payload": self._payload(id, m["raw"]),
                }

            return Req(self, "get", go)
        if format == "minimal" and id in self.msgs:
            return Req(self, "get", lambda: {"id": id, "labelIds": sorted(self.msgs[id]["labelIds"])})
        return super().get(userId, id, format, **kw)

    def list(self, userId, q=None, **kw):
        if q is None:
            return Req(self, "label-list", lambda: {"labels": []})

        def go():
            if q.startswith("rfc822msgid:"):
                n = q.removeprefix("rfc822msgid:").encode()
                return {"messages": [{"id": k} for k, v in self.msgs.items() if n in v["raw"]]}
            ids = [k for k, v in self.msgs.items() if "TRASH" not in v["labelIds"]]
            return {"messages": [{"id": i} for i in ids], "resultSizeEstimate": len(ids)}

        return Req(self, "list", go)

    def getProfile(self, userId):
        return Req(self, "profile", lambda: {"emailAddress": ACCOUNT, "messagesTotal": len(self.msgs)})

    def attachments(self):
        return self

    def labels(self):
        return self

    def create(self, userId, body):
        return Req(self, "lc", lambda: {"id": "Label_1"})


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    tmp = Path(tempfile.mkdtemp(prefix="mailvault-demo-"))
    gm = DemoGmail()
    gm.add(
        raw_mail("Workshop recording", "Events <events@example.test>", [("talk.mp4", "video/mp4", b"V" * 400000)]),
        thread="t1",
    )
    gm.add(
        raw_mail(
            "October handover",
            "Projects <projects@example.test>",
            [
                ("handover.pdf", "application/pdf", b"%PDF" + b"P" * 90000),
                ("notes.xlsx", "application/vnd.ms-excel", b"X" * 20000),
            ],
        ),
        thread="t2",
    )
    gm.add(
        raw_mail("Photos", "Ann <ann@example.org>", [("beach.png", "image/png", b"\x89PNG" + b"I" * 60000)]),
        thread="t3",
    )

    def att_get(userId, messageId, id):
        return Req(gm, "att", lambda: {"data": b64(gm.atts[(messageId, id)])})

    gm.attachments = lambda: SimpleNamespace(get=att_get)

    home = tmp / "home"
    home.mkdir()
    registry = Accounts(home)
    state = tmp / "state"
    state.mkdir()
    registry.register_existing(ACCOUNT, state, tmp / "archive")
    (state / f"token-{Archive(tmp / 'archive', ACCOUNT).directory.name}.dpapi").write_bytes(b"x")
    args = SimpleNamespace(port=port, credentials=None, max_connection_days=30)

    fake_drive = FakeDrive()
    (state / token_path(state, Archive(tmp / "archive", ACCOUNT).directory.name).name).write_bytes(
        b"x"
    )  # Drive shows as connected

    def drive(folder_id=None):
        return DriveStore(fake_drive, folder_id=folder_id, cache=state / "drive-cache.json")

    def connector(a, arch, jr):
        return GmailOperations(gm, arch, jr, store_root=state / "attachments", drive=drive)

    guard = SessionGuard(1800, 28800, log=SecurityLog(home / "security.log"))
    print("Demo ready", port, tmp, flush=True)
    print("LINK http://127.0.0.1:%d/?key=%s" % (port, guard.launch_key), flush=True)
    uvicorn.run(
        create_hub(args, registry, connector=connector, guard=guard), host="127.0.0.1", port=port, log_level="warning"
    )


if __name__ == "__main__":
    main()
