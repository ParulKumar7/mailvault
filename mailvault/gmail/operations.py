"""Verified, journaled Gmail replacement and restoration."""

import json
from base64 import urlsafe_b64decode, urlsafe_b64encode
from email import policy
from email.parser import BytesParser
from random import uniform
from time import sleep

from googleapiclient.errors import HttpError

from mailvault.gmail.mime import clean_name_pattern, strip_attachments
from mailvault.gmail.rules import protect
from mailvault.storage.archive import Archive, checksum
from mailvault.storage.drive import DriveNotConnected
from mailvault.storage.journal import Journal
from mailvault.storage.store import LocalStore

PLACEHOLDER_LINK = "https://drive.google.com/file/d/" + "x" * 33 + "/view?usp=drivesdk"
OPERATION_HEADER = "X-MailVault-Operation"
COPY_HEADERS = ("From", "Sender", "To", "Cc", "Bcc", "Reply-To", "Date",
                "Subject", "Message-ID", "In-Reply-To", "References")
RETRYABLE = {429, 500, 502, 503, 504}
PROCESSED_LABEL = "MailVault/Processed"
DRIVE_LABEL = "MailVault/Drive links"  # on every email copy with Drive links, so Gmail can list them instantly


class Refused(ValueError):
    """A plain-language refusal that is safe to show to the user (nothing was changed)."""


class MailboxGone(Refused):
    """The Gmail message is no longer there (for example Trash was emptied)."""


def network_errors():
    """Exceptions that mean 'cannot reach Google right now' (offline, DNS, timeout, dropped connection)."""
    import socket
    from httplib2 import ServerNotFoundError
    return (ConnectionError, TimeoutError, socket.timeout, socket.gaierror, ServerNotFoundError)


def retry_after(error):
    """Seconds the server asked us to wait (Retry-After header in seconds), 0 when absent or unusable."""
    try:
        value = float(str(error.resp.get("retry-after", "")).strip())
    except (ValueError, AttributeError, TypeError):
        return 0.0
    return value if 0 < value < 86400 else 0.0


def with_backoff(request, attempts=6, pause=None, max_wait=60):
    """Run an idempotent Gmail request, retrying transient failures (429, 403 rateLimit, 5xx).

    Exponential delay with jitter; the total time spent waiting is capped at max_wait seconds.
    Never use this for messages.insert: a lost response could create duplicates.
    """
    waited = 0.0
    for attempt in range(attempts):
        try:
            return request.execute(num_retries=0)
        except network_errors():
            delay = min(30, 2 ** attempt) * uniform(0.5, 1.0)
            if attempt == attempts - 1 or waited + delay > max_wait:
                raise
            (pause or sleep)(delay)
            waited += delay
        except HttpError as error:
            transient = error.resp.status in RETRYABLE or (
                error.resp.status == 403 and any(
                    word in str(error.reason or "") + bytes(error.content or b"").decode("utf-8", "replace")
                    for word in ("rateLimitExceeded", "userRateLimitExceeded", "Rate Limit")))
            delay = min(30, 2 ** attempt) * uniform(0.5, 1.0)
            delay = max(delay, retry_after(error))  # Retry-After is a floor, never ignored
            if not transient or attempt == attempts - 1 or waited + delay > max_wait:
                raise
            (pause or sleep)(delay)
            waited += delay


def parse(raw):
    return BytesParser(policy=policy.SMTPUTF8).parsebytes(raw)


def fingerprint(raw):
    message = parse(raw)

    def mime(part):
        headers = tuple((name, str(part.get(name, ""))) for name in
                        ("Content-Disposition", "Content-ID", "Content-Location"))
        payload = (tuple(mime(child) for child in part.get_payload())
                   if part.is_multipart() else part.get_payload(decode=True))
        return (part.get_content_type(), part.get_content_charset(), headers, payload)

    return tuple(message.get_all(name, []) for name in COPY_HEADERS), mime(message)


def decode(message):
    raw = message["raw"]
    return urlsafe_b64decode(raw + "=" * (-len(raw) % 4))


class GmailOperations:
    def __init__(self, gmail, archive: Archive, journal: Journal, store_root=None, drive=None):
        self.drive = drive  # callable(folder_id=None) -> DriveStore, or None when Drive is not connected
        self._drive_stores = {}
        self.store_root = store_root  # folder for linked attachments (None: links unavailable)
        self.gmail = gmail.users()
        self.archive = archive
        self.journal = journal
        self.messages = self.gmail.messages()
        self._verify_account()

    def _verify_account(self):
        actual = with_backoff(self.gmail.getProfile(userId="me"))["emailAddress"]
        if actual.casefold() != self.archive.account:
            raise Refused(f"You are signed in to Google as {actual}, but this is the {self.archive.account} "
                          "account. Nothing was changed. Choose the right account, or disconnect and "
                          "reconnect with the right Google login.")

    def _get(self, message_id):
        return with_backoff(self.messages.get(userId="me", id=message_id, format="raw"))

    def optimize(self, message_id, selected=None, *, apply=False, min_bytes=0, note=False, kinds=None,
                 links=False, name_pattern=None, label=False):
        source = self._get(message_id)
        raw = decode(source)
        self._protect(source, raw)
        report = []
        name_pattern = clean_name_pattern(name_pattern)
        kinds = None if kinds is None else sorted(set(kinds))
        store = self._open_store(links) if links else None
        collected = []
        # A Drive link only exists after the upload, so the first pass uses a placeholder link.
        link_for = None if store is None else ((lambda name, digest: PLACEHOLDER_LINK) if store.kind == "drive" else store.url)
        stripped = strip_attachments(raw, selected, min_bytes=min_bytes, note=note, kinds=kinds, report=report,
                                     links=link_for, collected=collected, name_pattern=name_pattern)
        if stripped == raw:
            raise Refused("No eligible attachments were selected.")
        if set(source.get("labelIds", [])) & {"TRASH", "SPAM", "DRAFT"}:
            raise Refused("MailVault cannot replace a draft or a message in Spam or Trash.")
        if not apply:
            by_type = {}
            for category, size in report:
                by_type[category] = by_type.get(category, 0) + size
            return {"message_id": message_id, "estimated_bytes_saved": len(raw) - len(stripped),
                    "by_type": by_type}
        self._require_archive()
        self.archive.backup(raw, source)
        options = {"min_bytes": min_bytes, "note": note, "kinds": kinds}
        if name_pattern:
            options["name_pattern"] = name_pattern
        if label:
            options["add_label"] = PROCESSED_LABEL
        if store:
            # Written and hash-verified before the journal starts, so before anything can be trashed.
            self._save_links(store, collected)
            options["link_store"] = store.spec()
        done = self._start("optimize", source, message_id, selected, options)
        if store and store.kind == "drive" and done["state"] == "complete" and done["details"].get("candidate_id"):
            self._tag_drive_copies([done["details"]["candidate_id"]])
        return done

    def _require_archive(self):
        """Refuse before any Gmail change when earlier backups exist but their folder is gone."""
        if not self.archive.directory.is_dir() and self.journal.history(self.archive.account):
            raise Refused(f"The backup folder {self.archive.directory.parent} is missing (moved, renamed, deleted, or on a "
                          "drive that is not plugged in). Put it back or reconnect the drive, then try again. "
                          "Nothing was changed in Gmail.")

    def _open_store(self, mode):
        """Local folder (True/"local"/a journaled path), or Google Drive ("drive"/journaled dict)."""
        folder = None
        if isinstance(mode, dict):
            if mode.get("kind") != "drive":
                raise ValueError("Unknown attachment store.")
            mode, folder = "drive", mode.get("folder_id")
        if mode == "drive":
            if self.drive is None:
                raise DriveNotConnected("Google Drive is not connected. Connect it in Settings first.")
            if folder not in self._drive_stores:
                self._drive_stores[folder] = self.drive(folder)
            return self._drive_stores[folder]
        if mode in (True, "local"):
            if self.store_root is None:
                raise ValueError("No attachment folder is configured for links.")
            return LocalStore(self.store_root)
        return LocalStore(mode)

    @staticmethod
    def _save_links(store, collected):
        if hasattr(store, "put_many"):
            store.put_many(collected)  # a few files at a time
        for name, data, digest in collected:
            if store.put(name, data, digest) != store.url(name, digest):
                raise ValueError("The attachment store returned an unexpected link.")

    def _protect(self, source, raw):
        protect(parse(raw), source.get("labelIds", []), self.journal.rules(self.archive.account))

    def restore(self, optimized_id, original_id, *, apply=False):
        try:
            source = self._get(optimized_id)
        except HttpError as error:
            if error.resp.status == 404:
                raise MailboxGone("The shortened email is no longer in Gmail (Trash may have been emptied). "
                                  "Use Re-insert from archive to put the original back as a new email.") from None
            raise
        if "TRASH" in source.get("labelIds", []):
            raise Refused("This email is already in Trash, so it was probably restored already. "
                          "Nothing was changed.")
        _, manifest = self.archive.read(original_id)
        optimized = self.journal.get(str(parse(decode(source))[OPERATION_HEADER]), self.archive.account)
        if optimized["kind"] == "relink" and optimized["state"] == "complete":
            if optimized["details"]["candidate_id"] != optimized_id:
                raise ValueError("This message is not the verified replacement for the selected backup.")
            # The copy with rebuilt Drive links stands in for the first shortened copy.
            optimized = {**self.journal.get(optimized["details"]["root_operation"], self.archive.account),
                         "relinked_copy": optimized_id}
        if (optimized["kind"] != "optimize" or optimized["state"] != "complete"
                or optimized["message_id"] != original_id
                or optimized.get("relinked_copy", optimized["details"]["candidate_id"]) != optimized_id):
            raise ValueError("This message is not the verified replacement for the selected backup.")
        if not apply:
            return {"message_id": optimized_id, "original_id": original_id,
                    "original_eml_bytes": manifest["size"]}
        # Preserve the current optimized email as well, in case the restore is undone.
        self.archive.backup(decode(source), {**source, "mailvault_copy": True})  # not a user original: Restore lists skip it
        return self._start("restore", source, original_id, None)

    def _start(self, kind, source, original_id, selected, options=None):
        labels = set(source.get("labelIds", []))
        if labels & {"TRASH", "SPAM", "DRAFT"}:
            raise Refused("MailVault cannot replace a draft or a message in Spam or Trash.")
        details = {"original_id": original_id, "thread_id": source["threadId"],
                   "source_sha256": checksum(decode(source)), "labels": sorted(labels),
                   "internal_date": source["internalDate"],
                   "selected": None if selected is None else sorted(selected),
                   **(options or {})}
        operation_id = self.journal.start(self.archive.account, source["id"], kind, details)
        return self.run(operation_id)

    def run(self, operation_id, *, retry_insert=False):
        """Run or reconcile an operation. Unknown insert outcomes stay pending.

        With retry_insert, an operation stuck in 'inserting' whose thread holds no
        copy carrying its operation header is inserted again (the header makes a
        duplicate detectable, and the thread was just checked).
        """
        self._verify_account()
        operation = self.journal.get(operation_id, self.archive.account)
        details = operation["details"]
        state = operation["state"]
        if state in {"complete", "cancelled", "undone"}:
            return operation
        if state in {"undoing", "undo_verified"}:
            return self.undo(operation_id, apply=True)

        def advance(next_state):
            nonlocal state
            self.journal.advance(operation_id, state, next_state, details)
            state = next_state

        if operation["kind"] == "reinsert":
            return self._run_reinsert(operation, retry_insert)
        if operation["kind"] == "relink":
            return self._run_relink(operation, retry_insert)
        self.archive.read(operation["message_id"])
        if state in {"prepared", "inserting"}:
            self._ensure_links(operation)  # a Drive link is only known once the file is uploaded
        intended = self._expected_copy(operation)

        if state == "prepared":
            if operation["kind"] == "optimize":
                source = self._get(operation["message_id"])
                self._protect(source, decode(source))
            self._ensure_links(operation)
            if details.get("add_label") and "label_id" not in details:
                details["label_id"] = self._ensure_label(details["add_label"])  # journaled before the insert
            advance("inserting")
            inserted = self._insert(details, intended)
            details["candidate_id"] = inserted["id"]
            advance("inserted")
        elif state == "inserting":
            self._ensure_links(operation)
            candidates = self._candidates(details["thread_id"], operation_id)
            if len(candidates) > 1:
                return operation
            if not candidates and retry_insert:
                # Thread views can lag behind an insert whose response was lost: wait, look again.
                sleep(5)
                candidates = self._candidates(details["thread_id"], operation_id)
                if len(candidates) > 1:
                    return operation
                if not candidates:
                    details["candidate_id"] = self._insert(details, intended)["id"]
            if not candidates:
                if "candidate_id" not in details:
                    return operation
            else:
                details["candidate_id"] = candidates[0]
            advance("inserted")

        candidate_id = details["candidate_id"]
        candidate = self._get(candidate_id)
        candidate_raw = decode(candidate)
        if (candidate_id == operation["message_id"]
                or candidate["threadId"] != details["thread_id"]
                or parse(candidate_raw)[OPERATION_HEADER] != operation_id
                or fingerprint(candidate_raw) != fingerprint(intended)):
            raise ValueError("The inserted message failed content or conversation verification.")
        if candidate["internalDate"] != details["internal_date"]:
            details["observed_internal_date"] = candidate["internalDate"]
        labels = set(candidate.get("labelIds", []))
        source_expected = set(details["labels"])
        expected = source_expected | ({details["label_id"]} if details.get("label_id") else set())
        if state == "inserted":
            if labels != expected:
                def relabel():
                    with_backoff(self.messages.modify(
                        userId="me", id=candidate_id,
                        body={"addLabelIds": sorted(expected - labels),
                              "removeLabelIds": sorted(labels - expected)}))
                try:
                    relabel()
                except HttpError as error:
                    if error.resp.status not in {400, 404} or not details.get("label_id"):
                        raise
                    # The Processed label was deleted after it was journaled: make it again and retry once.
                    expected = (expected - {details["label_id"]}) | {self._ensure_label(details["add_label"])}
                    details["label_id"] = next(iter(expected - source_expected))
                    relabel()
            advance("verified")
        if set(self._get(candidate_id).get("labelIds", [])) != expected:
            raise ValueError("The inserted message failed label verification.")
        source = self._get(operation["message_id"])
        if operation["kind"] == "optimize" and "TRASH" not in source.get("labelIds", []):
            self._protect(source, decode(source))
        source_labels = set(source.get("labelIds", []))
        if (checksum(decode(source)) != details["source_sha256"]
                or ("TRASH" not in source_labels and source_labels != source_expected)
                or source["threadId"] != details["thread_id"]):
            # Gmail drops INBOX when trashing, so a source trashed before a crash keeps no labels to compare.
            raise ValueError("The source changed while the operation was pending.")
        if state == "verified":
            advance("trashing")
        if "TRASH" not in source_labels:
            with_backoff(self.messages.trash(userId="me", id=source["id"]))
        if "TRASH" not in self._get(source["id"]).get("labelIds", []):
            raise ValueError("Gmail did not confirm the source was moved to Trash.")
        advance("complete")
        return self.journal.get(operation_id, self.archive.account)

    def _ensure_label(self, name):
        """Id of a user label, created if missing; a concurrent creator (409) is handled by looking again."""
        def find():
            listing = with_backoff(self.gmail.labels().list(userId="me"))
            return next((item["id"] for item in listing.get("labels", [])
                         if item.get("name", "").casefold() == name.casefold()), None)
        found = find()
        if found:
            return found
        try:
            return with_backoff(self.gmail.labels().create(userId="me", body={
                "name": name, "labelListVisibility": "labelShow", "messageListVisibility": "show"}))["id"]
        except HttpError as error:
            if error.resp.status != 409:
                raise
            found = find()
            if not found:
                raise
            return found

    def _existing_label_id(self, name):
        listing = with_backoff(self.gmail.labels().list(userId="me"))
        return next((item["id"] for item in listing.get("labels", [])
                     if item.get("name", "").casefold() == name.casefold()), None)

    def _tag_drive_copies(self, copy_ids):
        """Best effort: label copies that carry Drive links so later checks can ask Gmail for them directly.
        A failure changes nothing important (the full search still finds them)."""
        try:
            label_id = self._ensure_label(DRIVE_LABEL)
            for copy_id in copy_ids:
                with_backoff(self.messages.modify(userId="me", id=copy_id, body={"addLabelIds": [label_id]}))
        except (HttpError, ValueError, OSError):
            pass

    def _index_path(self):
        base = self.store_root.parent if self.store_root else self.archive.directory.parent
        return base / "drive-links-indexed.json"

    def _indexed(self):
        try:
            return json.loads(self._index_path().read_text(encoding="utf-8")).get("account") == self.archive.account
        except (OSError, ValueError):
            return False

    def _mark_indexed(self):
        try:
            self._index_path().write_text(json.dumps({"account": self.archive.account}), encoding="utf-8")
        except OSError:
            pass

    def _labeled_candidates(self, label_id):
        ids, token = [], None
        while label_id:
            listing = with_backoff(self.messages.list(userId="me", labelIds=[label_id], pageToken=token, maxResults=500))
            ids += [item["id"] for item in listing.get("messages", [])]
            token = listing.get("nextPageToken")
            if not token:
                break
        return ids

    def _ensure_links(self, operation):
        """Re-create and verify stored attachments from the archived original (idempotent)."""
        details = operation["details"]
        if not details.get("link_store"):
            return
        store = self._open_store(details["link_store"])
        collected = []
        raw, _ = self.archive.read(details["original_id"])
        selected = details["selected"]
        strip_attachments(raw, None if selected is None else {tuple(path) for path in selected},
                          min_bytes=details.get("min_bytes", 0), note=True, kinds=details.get("kinds"),
                          links=store.url, collected=collected, name_pattern=details.get("name_pattern"))
        self._save_links(store, collected)

    def _candidates(self, thread_id, operation_id):
        thread = with_backoff(self.gmail.threads().get(userId="me", id=thread_id, format="minimal"))
        return [item["id"] for item in thread["messages"]
                if parse(decode(self._get(item["id"])))[OPERATION_HEADER] == operation_id]

    def _insert(self, details, intended):
        body = {"raw": urlsafe_b64encode(intended).decode("ascii")}
        if details.get("thread_id"):
            body["threadId"] = details["thread_id"]
        if details.get("insert_labels"):
            body["labelIds"] = details["insert_labels"]
        # Deliberately not with_backoff: a lost insert response must be reconciled, never blindly repeated.
        return self.messages.insert(userId="me", internalDateSource="dateHeader", body=body).execute(num_retries=0)

    def _expected_copy(self, operation):
        details = operation["details"]
        raw, _ = self.archive.read(details["original_id"])
        if operation["kind"] == "optimize":
            selected = details["selected"]
            raw = strip_attachments(raw, None if selected is None else {tuple(path) for path in selected},
                                    min_bytes=details.get("min_bytes", 0), note=details.get("note", False),
                                    kinds=details.get("kinds"), name_pattern=details.get("name_pattern"),
                                    links=self._open_store(details["link_store"]).url if details.get("link_store") else None)
        outgoing = parse(raw)
        del outgoing[OPERATION_HEADER]
        outgoing[OPERATION_HEADER] = operation["id"]
        return outgoing.as_bytes()

    def undo(self, operation_id, *, apply=False):
        """Recover the previous Gmail copy, then retire only this operation's replacement."""
        self._verify_account()
        operation = self.journal.get(operation_id, self.archive.account)
        state = operation["state"]
        if state == "undone":
            return operation
        if state not in {"complete", "undoing", "undo_verified"}:
            raise ValueError("Only a verified replacement can be undone.")
        details = operation["details"]
        source_id = operation["message_id"]
        candidate_id = details["candidate_id"]
        if operation["kind"] == "reinsert":
            return self._undo_reinsert(operation, apply)
        if operation["kind"] == "relink":
            return self._undo_relink(operation, apply)
        if self.journal.has_followup(self.archive.account, candidate_id):
            raise ValueError("Undo the later mailbox operation first.")
        label_id = details.get("label_id")
        extra = {label_id} if label_id else set()  # MailVault's own label never moves back onto the original
        drive_label = self._existing_label_id(DRIVE_LABEL)
        if drive_label:
            extra.add(drive_label)
        original_raw, _ = self.archive.read(source_id)
        source = self._get(source_id)
        candidate = self._get(candidate_id)
        candidate_raw = decode(candidate)
        if (checksum(original_raw) != details["source_sha256"]
                or checksum(decode(source)) != details["source_sha256"]
                or source["threadId"] != details["thread_id"]
                or candidate["threadId"] != details["thread_id"]
                or parse(candidate_raw)[OPERATION_HEADER] != operation_id
                or fingerprint(candidate_raw) != fingerprint(self._expected_copy(operation))):
            raise ValueError("The archived source or replacement failed undo verification.")
        candidate_labels = set(candidate.get("labelIds", []))
        source_labels = set(source.get("labelIds", []))
        if state == "complete":
            if "TRASH" not in source_labels or candidate_labels & {"SPAM", "TRASH", "DRAFT"}:
                raise ValueError("The expected prior copy must be in Trash and its replacement active.")
            if not apply:
                return {"source_id": source_id, "candidate_id": candidate_id, "can_undo": True}
            details["undo_labels"] = sorted(candidate_labels - extra)
            self.journal.advance(operation_id, state, "undoing", details)
            state = "undoing"
        elif not apply:
            return operation
        expected_labels = set(details["undo_labels"])
        if state == "undoing":
            if candidate_labels - extra != expected_labels:
                raise ValueError("The replacement labels changed before undo.")
            if "TRASH" in source_labels:
                with_backoff(self.messages.untrash(userId="me", id=source_id))
            source_labels = set(self._get(source_id).get("labelIds", []))
            if "TRASH" in source_labels:
                raise ValueError("Gmail did not confirm the prior copy was recovered.")
            if source_labels != expected_labels:
                with_backoff(self.messages.modify(
                    userId="me", id=source_id,
                    body={"addLabelIds": sorted(expected_labels - source_labels),
                          "removeLabelIds": sorted(source_labels - expected_labels)}))
            self.journal.advance(operation_id, state, "undo_verified", details)
            state = "undo_verified"
        source = self._get(source_id)
        candidate = self._get(candidate_id)
        candidate_labels = set(candidate.get("labelIds", []))
        if (checksum(decode(source)) != details["source_sha256"]
                or set(source.get("labelIds", [])) != expected_labels
                or candidate_labels - {"TRASH"} - extra != expected_labels):
            raise ValueError("The recovered original or replacement changed before cleanup.")
        if "TRASH" not in candidate_labels:
            with_backoff(self.messages.trash(userId="me", id=candidate_id))
        if "TRASH" not in self._get(candidate_id).get("labelIds", []):
            raise ValueError("Gmail did not confirm the replacement was moved to Trash.")
        self.journal.advance(operation_id, state, "undone", details)
        return self.journal.get(operation_id, self.archive.account)

    # Relink: new Drive links from files the person downloaded from Drive (the PC backup is not used)

    def _live_link_copies(self):
        """(operation, copy id) for every current MailVault copy whose links point to Google Drive."""
        out = []
        for item in self.journal.history(self.archive.account):
            store = item["details"].get("link_store")
            copy_id = item["details"].get("candidate_id")
            if (item["state"] == "complete" and item["kind"] in {"optimize", "relink"}
                    and isinstance(store, dict) and store.get("kind") == "drive" and copy_id
                    and not self.journal.has_followup(self.archive.account, copy_id)):
                out.append((item, copy_id))
        return out

    def _link_plan(self, store, raw, files):  # noqa: D401 - see relink()
        from mailvault.gmail.relink import match, read_links
        plan = []
        for link in read_links(raw):
            status = store.file_status(link.file_id)
            picked, reason = (None, "")
            if status == "gone" and files is not None:
                picked, reason = match(link, files)
            plan.append((link, status, picked, reason))
        return plan

    @staticmethod
    def _plan_rows(plan):
        return [{"name": link.name or (picked.base if picked else "attachment"), "size": link.size_text,
                 "status": status, "exact": bool(link.sha256), "url": link.url,
                 "match": picked.name if picked else None, "reason": reason}
                for link, status, picked, reason in plan]

    MAX_GMAIL_SWEEP = 5000  # newest active messages checked; Gmail's own text search does not index these links
    MAILVAULT_HEADERS = ("X-MailVault-Operation", "X-MailVault-Link")

    def _gmail_link_candidates(self, progress=None, should_stop=None):
        """Ids of active messages carrying MailVault's invisible headers (mail MailVault made, journaled or not).

        Reads only the headers of each message (cheap), newest first. Gmail search cannot find them: it does not
        index the Drive links in these emails reliably."""
        ids, token = [], None
        while len(ids) < self.MAX_GMAIL_SWEEP:
            listing = with_backoff(self.messages.list(userId="me", pageToken=token, maxResults=500))
            ids += [item["id"] for item in listing.get("messages", [])]
            token = listing.get("nextPageToken")
            if not token:
                break
        found = []
        ids = ids[:self.MAX_GMAIL_SWEEP]
        for number, message_id in enumerate(ids):
            if progress:
                progress(number, len(ids), "Looking for MailVault emails")
            if should_stop and should_stop():
                break
            try:
                meta = with_backoff(self.messages.get(userId="me", id=message_id, format="metadata",
                                                      metadataHeaders=list(self.MAILVAULT_HEADERS)))
            except HttpError as error:
                if error.resp.status == 404:
                    continue
                raise
            if "payload" in meta:
                names = {h["name"].casefold() for h in meta["payload"].get("headers", [])}
            else:
                names = {name.casefold() for name in parse(decode(meta)).keys()}
            if any(h.casefold() in names for h in self.MAILVAULT_HEADERS):
                found.append(message_id)
        return found

    @staticmethod
    def _is_mailvault_copy(raw):
        """True for mail MailVault itself made: it carries MailVault's own invisible headers."""
        headers = parse(raw)
        return headers[OPERATION_HEADER] is not None or headers["X-MailVault-Link"] is not None

    def _unjournaled_found(self, copy_id, raw):
        """A stand-in journal entry for a MailVault copy this journal does not know (e.g. after reconnecting)."""
        from mailvault.gmail.relink import read_links
        if not self._is_mailvault_copy(raw) or not read_links(raw):
            return None
        return {"id": copy_id, "message_id": copy_id, "kind": "unjournaled", "state": "complete",
                "details": {"link_store": {"kind": "drive", "folder_id": None}, "candidate_id": copy_id,
                            "original_id": copy_id, "root_operation": copy_id}}

    def _link_emails(self, copy_id, operation, raw, copy):
        headers = parse(raw)
        plan = self._link_plan(self._open_store(operation["details"]["link_store"]), raw, None)
        if not plan:
            return None
        return {"copy_id": copy_id, "subject": str(headers.get("Subject", "") or ""),
                "sender": str(headers.get("From", "") or ""), "date": str(headers.get("Date", "") or ""),
                "links": self._plan_rows(plan)}

    def relink_scan(self, progress=None, should_stop=None, copy_ids=None, full=False):
        """Read-only: every MailVault email with Drive links (from the journal AND found in Gmail itself, so a
        reconnected or new journal still finds them) and whether each of its Drive files is still there."""
        self._verify_account()
        emails, seen, untagged = [], set(), []
        drive_label = self._existing_label_id(DRIVE_LABEL)
        sources = [(operation, copy_id) for operation, copy_id in self._live_link_copies()]
        if copy_ids is not None:  # re-check just these emails; no search through the mailbox
            wanted = set(copy_ids)
            sources = [(operation, copy_id) for operation, copy_id in sources if copy_id in wanted]
            sources += [(None, copy_id) for copy_id in copy_ids if copy_id not in {c for _, c in sources}]
        else:
            journaled = {copy_id for _, copy_id in sources}
            # Normally Gmail lists the labelled copies at once; the slow header search over every message runs the
            # first time (it also labels what it finds) or when asked for.
            sweep = full or not self._indexed()
            found = self._gmail_link_candidates(progress, should_stop) if sweep else self._labeled_candidates(drive_label)
            for copy_id in found:
                if copy_id not in journaled:
                    sources.append((None, copy_id))
        for number, (operation, copy_id) in enumerate(sources):
            if progress:
                progress(number, len(sources), "Checking Google Drive links")
            if should_stop and should_stop():
                break
            if copy_id in seen:
                continue
            seen.add(copy_id)
            try:
                copy = self._get(copy_id)
            except HttpError as error:
                if error.resp.status == 404:
                    continue
                raise
            if set(copy.get("labelIds", [])) & self.UNINSERTABLE:
                continue
            raw = decode(copy)
            operation = operation or self._unjournaled_found(copy_id, raw)
            if operation is None:
                continue
            email = self._link_emails(copy_id, operation, raw, copy)
            if email:
                emails.append(email)
                if not drive_label or drive_label not in copy.get("labelIds", []):
                    untagged.append(copy_id)
        if copy_ids is None:
            if untagged:
                self._tag_drive_copies(untagged)
            if sweep and not (should_stop and should_stop()):
                self._mark_indexed()
        return emails

    def relink(self, copy_id, files, *, apply=False):
        """Fix one copy's Drive links: restore files from Drive's Trash, upload picked files for deleted ones, then
        put in a new copy with the new links (same conversation, date and labels) and move the old copy to Trash."""
        self._verify_account()
        found = next((item for item, live in self._live_link_copies() if live == copy_id), None)
        try:
            copy = self._get(copy_id)
        except HttpError as error:
            if error.resp.status == 404:
                raise Refused("This email is no longer in Gmail.") from None
            raise
        labels = set(copy.get("labelIds", []))
        if labels & self.UNINSERTABLE:
            raise Refused("This email is in Trash or Spam. Move it back first.")
        raw = decode(copy)
        if found is None:
            found = self._unjournaled_found(copy_id, raw)
        if found is None or self.journal.has_followup(self.archive.account, copy_id) and found["kind"] == "unjournaled":
            raise Refused("This email is not a current MailVault copy with Google Drive links.")
        store = self._open_store(found["details"]["link_store"])
        plan = self._link_plan(store, raw, files)
        rows = self._plan_rows(plan)
        from mailvault.gmail.relink import file_id as relink_id
        uploads = [(link, picked) for link, status, picked, _ in plan if status == "gone" and picked]
        if not apply:
            return {"copy_id": copy_id, "links": rows}
        for link, status, _, _ in plan:
            if status == "trashed":
                store.untrash(link.file_id)  # the old link works again; no new email needed for it
        summary = {"copy_id": copy_id, "links": rows,
                   "restored_from_drive_trash": sum(status == "trashed" for _, status, _, _ in plan),
                   "missing": sum(status == "gone" and not picked for _, status, picked, _ in plan)}
        if not uploads:
            return {**summary, "relinked": 0, "operation": None}
        store.ensure_folder()
        replacements = {}
        for start in range(0, len(uploads), 8):  # a few at a time, but never all the file bytes in memory at once
            batch = [(link, picked, picked.read()) for link, picked in uploads[start:start + 8]]
            for _, picked, _ in batch:
                store.forget(picked.sha256)
            if hasattr(store, "put_many"):
                store.put_many([(link.name or picked.base, data, picked.sha256) for link, picked, data in batch])
            for link, picked, data in batch:
                new_url = store.put(link.name or picked.base, data, picked.sha256)
                if new_url == link.url or store.file_status(relink_id(new_url)) != "ok":
                    raise ValueError("Google Drive did not give a working new link.")
                replacements[link.url] = [new_url, picked.sha256, len(data)]
        root = found["details"].get("root_operation", found["id"])
        details = {"original_id": found["details"].get("original_id", found["message_id"]), "root_operation": root,
                   "unjournaled_source": found["kind"] == "unjournaled",
                   "thread_id": copy["threadId"], "source_sha256": checksum(raw), "labels": sorted(labels),
                   "insert_labels": sorted(labels - {"SENT"}), "internal_date": copy["internalDate"],
                   "link_store": store.spec(), "replacements": replacements}
        operation_id = self.journal.start(self.archive.account, copy_id, "relink", details)
        done = self.run(operation_id)
        if done["state"] == "complete" and done["details"].get("candidate_id"):
            self._tag_drive_copies([done["details"]["candidate_id"]])
        return {**summary, "relinked": len(uploads), "operation": done}

    def _relink_copy(self, operation):
        from mailvault.gmail.relink import rewrite
        details = operation["details"]
        old = self._get(operation["message_id"])
        raw = decode(old)
        if checksum(raw) != details["source_sha256"]:
            raise ValueError("The email with the old links changed; nothing more was done.")
        return old, rewrite(raw, {url: tuple(value) for url, value in details["replacements"].items()},
                            OPERATION_HEADER, operation["id"])

    def _run_relink(self, operation, retry_insert=False):
        operation_id, details, state = operation["id"], operation["details"], operation["state"]
        old, intended = self._relink_copy(operation)

        def advance(next_state):
            nonlocal state
            self.journal.advance(operation_id, state, next_state, details)
            state = next_state

        if state == "prepared":
            if set(old.get("labelIds", [])) & self.UNINSERTABLE:
                raise Refused("The email with the old links was moved to Trash or Spam; nothing was changed.")
            advance("inserting")
            details["candidate_id"] = self._insert(details, intended)["id"]
            advance("inserted")
        elif state == "inserting":
            candidates = self._candidates(details["thread_id"], operation_id)
            if len(candidates) > 1:
                return operation
            if not candidates and retry_insert:
                details["candidate_id"] = self._insert(details, intended)["id"]
            elif not candidates:
                return operation
            else:
                details["candidate_id"] = candidates[0]
            advance("inserted")
        candidate_id = details["candidate_id"]
        candidate = self._get(candidate_id)
        candidate_raw = decode(candidate)
        if (candidate_id == operation["message_id"] or candidate["threadId"] != details["thread_id"]
                or parse(candidate_raw)[OPERATION_HEADER] != operation_id
                or fingerprint(candidate_raw) != fingerprint(intended)):
            raise ValueError("The new email failed content or conversation verification.")
        expected = set(details["labels"])
        if state == "inserted":
            have = set(candidate.get("labelIds", []))
            if have != expected:
                with_backoff(self.messages.modify(userId="me", id=candidate_id, body={
                    "addLabelIds": sorted(expected - have), "removeLabelIds": sorted(have - expected)}))
            if set(self._get(candidate_id).get("labelIds", [])) != expected:
                raise ValueError("The new email failed label verification.")
            advance("verified")
        if state == "verified":
            advance("trashing")
        if "TRASH" not in old.get("labelIds", []):
            with_backoff(self.messages.trash(userId="me", id=old["id"]))
        if "TRASH" not in self._get(old["id"]).get("labelIds", []):
            raise ValueError("Gmail did not confirm the email with the old links was moved to Trash.")
        advance("complete")
        return self.journal.get(operation_id, self.archive.account)

    def _undo_relink(self, operation, apply):
        """Bring back the email with the old links and move the new one to Trash (uploaded files stay in Drive)."""
        operation_id, details, state = operation["id"], operation["details"], operation["state"]
        candidate_id = details["candidate_id"]
        if self.journal.has_followup(self.archive.account, candidate_id):
            raise ValueError("Undo the later mailbox operation first.")
        old, intended = self._relink_copy(operation)
        candidate = self._get(candidate_id)
        if (parse(decode(candidate))[OPERATION_HEADER] != operation_id
                or fingerprint(decode(candidate)) != fingerprint(intended)):
            raise ValueError("The new email failed undo verification.")
        if state == "complete":
            if not apply:
                return {"source_id": old["id"], "candidate_id": candidate_id, "can_undo": True}
            details["undo_labels"] = sorted(set(candidate.get("labelIds", [])) - {"TRASH"})
            self.journal.advance(operation_id, state, "undoing", details)
            state = "undoing"
        elif not apply:
            return operation
        expected = set(details["undo_labels"])
        if state == "undoing":
            if "TRASH" in old.get("labelIds", []):
                with_backoff(self.messages.untrash(userId="me", id=old["id"]))
            have = set(self._get(old["id"]).get("labelIds", []))
            if "TRASH" in have:
                raise ValueError("Gmail did not confirm the email with the old links was recovered.")
            if have != expected:
                with_backoff(self.messages.modify(userId="me", id=old["id"], body={
                    "addLabelIds": sorted(expected - have), "removeLabelIds": sorted(have - expected)}))
            self.journal.advance(operation_id, state, "undo_verified", details)
            state = "undo_verified"
        if "TRASH" not in self._get(candidate_id).get("labelIds", []):
            with_backoff(self.messages.trash(userId="me", id=candidate_id))
        if "TRASH" not in self._get(candidate_id).get("labelIds", []):
            raise ValueError("Gmail did not confirm the new email was moved to Trash.")
        self.journal.advance(operation_id, state, "undone", details)
        return self.journal.get(operation_id, self.archive.account)

    # Reinsert: put the archived original back as a new message when Gmail no longer has it

    UNINSERTABLE = {"TRASH", "SPAM", "DRAFT"}

    def reinsert(self, original_id, *, apply=False):
        """Insert the hash-verified archived original as a new message (original date and labels).

        Only when the original is gone from Gmail (for example Trash was emptied). Idempotent: a
        completed, still-present reinsertion is returned instead of inserting again.
        """
        self._verify_account()
        raw, manifest = self.archive.read(original_id)  # verifies the stored SHA-256
        for item in self.journal.history(self.archive.account):
            if item["kind"] != "reinsert" or item["message_id"] != original_id:
                continue
            if item["state"] not in {"complete", "cancelled", "undone"}:
                return self.run(item["id"]) if apply else item
            if item["state"] == "complete":
                try:
                    live = self._get(item["details"]["candidate_id"])
                except HttpError as error:
                    if error.resp.status != 404:
                        raise
                    continue
                if "TRASH" not in live.get("labelIds", []):
                    return item
        try:
            self._get(original_id)
        except HttpError as error:
            if error.resp.status != 404:
                raise
        else:
            raise ValueError("The original is still in Gmail; use restore or undo instead.")
        for item in self.journal.history(self.archive.account):  # the shortened copy is still live: Restore, not a duplicate
            if item["kind"] == "optimize" and item["state"] == "complete" and item["message_id"] == original_id:
                try:
                    live = self._get(item["details"]["candidate_id"])
                except HttpError as error:
                    if error.resp.status != 404:
                        raise
                    continue
                if not set(live.get("labelIds", [])) & self.UNINSERTABLE:
                    raise ValueError("The shortened email is still in Gmail; use Restore instead of Re-insert.")
        meta = manifest["gmail"]
        wanted = [label for label in meta.get("labelIds", []) if label not in self.UNINSERTABLE]
        existing = {item["id"] for item in with_backoff(self.gmail.labels().list(userId="me")).get("labels", [])}
        labels = [label for label in wanted if not label.startswith("Label_") or label in existing]
        if not apply:
            return {"message_id": original_id, "original_eml_bytes": len(raw), "can_reinsert": True,
                    "labels": labels, "dropped_labels": sorted(set(wanted) - set(labels)),
                    "internal_date": meta.get("internalDate")}
        details = {"original_id": original_id, "thread_id": self._live_thread(meta.get("threadId")),
                   "source_sha256": checksum(raw), "labels": labels, "insert_labels": labels,
                   "internal_date": meta.get("internalDate"), "selected": None}
        operation_id = self.journal.start(self.archive.account, original_id, "reinsert", details)
        return self.run(operation_id)

    def _live_thread(self, thread_id):
        if not thread_id:
            return None
        try:
            with_backoff(self.gmail.threads().get(userId="me", id=thread_id, format="minimal"))
        except HttpError as error:
            if error.resp.status in {400, 404}:
                return None
            raise
        return thread_id

    def _reinsert_copy(self, operation):
        raw, _ = self.archive.read(operation["details"]["original_id"])
        outgoing = parse(raw)
        del outgoing[OPERATION_HEADER]
        outgoing[OPERATION_HEADER] = operation["id"]
        return outgoing.as_bytes()

    def _reinsert_candidates(self, operation, intended):
        details = operation["details"]
        ids = []
        message_id = str(parse(intended)["Message-ID"] or "").strip()
        if message_id:
            query = "rfc822msgid:" + message_id.strip("<>")
            listing = with_backoff(self.messages.list(userId="me", q=query, includeSpamTrash=True))
            ids = [item["id"] for item in listing.get("messages", [])]
        elif details.get("thread_id"):
            ids = [item["id"] for item in with_backoff(self.gmail.threads().get(
                userId="me", id=details["thread_id"], format="minimal"))["messages"]]
        return [item for item in ids if parse(decode(self._get(item)))[OPERATION_HEADER] == operation["id"]]

    def _run_reinsert(self, operation, retry_insert=False):
        operation_id, details, state = operation["id"], operation["details"], operation["state"]
        intended = self._reinsert_copy(operation)

        def advance(next_state):
            nonlocal state
            self.journal.advance(operation_id, state, next_state, details)
            state = next_state

        if state == "prepared":
            try:
                self._get(details["original_id"])
            except HttpError as error:
                if error.resp.status != 404:
                    raise
            else:
                raise ValueError("The original is back in Gmail; nothing to reinsert.")
            advance("inserting")
            details["candidate_id"] = self._insert(details, intended)["id"]
            advance("inserted")
        elif state == "inserting":
            candidates = self._reinsert_candidates(operation, intended)
            if len(candidates) > 1:
                return operation
            if not candidates and retry_insert:
                details["candidate_id"] = self._insert(details, intended)["id"]
            elif not candidates:
                return operation
            else:
                details["candidate_id"] = candidates[0]
            advance("inserted")
        candidate = self._get(details["candidate_id"])
        candidate_raw = decode(candidate)
        if (parse(candidate_raw)[OPERATION_HEADER] != operation_id
                or fingerprint(candidate_raw) != fingerprint(intended)
                or checksum(self.archive.read(details["original_id"])[0]) != details["source_sha256"]):
            raise ValueError("The inserted message failed content verification.")
        wanted = set(details["labels"]) - {"SENT"}
        have = set(candidate.get("labelIds", []))
        if wanted - have:
            with_backoff(self.messages.modify(userId="me", id=details["candidate_id"],
                                              body={"addLabelIds": sorted(wanted - have), "removeLabelIds": []}))
            if not wanted <= set(self._get(details["candidate_id"]).get("labelIds", [])):
                raise ValueError("The inserted message failed label verification.")
        if candidate["internalDate"] != details.get("internal_date"):
            details["observed_internal_date"] = candidate["internalDate"]
        advance("complete")
        return self.journal.get(operation_id, self.archive.account)

    def _undo_reinsert(self, operation, apply):
        operation_id, details, state = operation["id"], operation["details"], operation["state"]
        candidate_id = details["candidate_id"]
        candidate = self._get(candidate_id)
        if (parse(decode(candidate))[OPERATION_HEADER] != operation_id
                or fingerprint(decode(candidate)) != fingerprint(self._reinsert_copy(operation))):
            raise ValueError("The reinserted message failed undo verification.")
        if not apply and state == "complete":
            return {"source_id": details["original_id"], "candidate_id": candidate_id, "can_undo": True}
        if state == "complete":
            self.journal.advance(operation_id, state, "undoing", details)
        if "TRASH" not in candidate.get("labelIds", []):
            with_backoff(self.messages.trash(userId="me", id=candidate_id))
        if "TRASH" not in self._get(candidate_id).get("labelIds", []):
            raise ValueError("Gmail did not confirm the reinserted message was moved to Trash.")
        self.journal.advance(operation_id, "undoing", "undone", details)
        return self.journal.get(operation_id, self.archive.account)
