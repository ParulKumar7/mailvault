"""Batch, audit, duplicate, bundle and scheduling helpers for MailVault."""

import hashlib
import json
from collections import defaultdict
from pathlib import Path

from googleapiclient.errors import HttpError

from mailvault.gmail.operations import parse, with_backoff
from mailvault.gmail.rules import ProtectedMessage
from mailvault.storage.archive import checksum, write_durable
from mailvault.storage.index import attachment_bytes, attachment_parts


def verify_all(archive):
    """Re-hash every archived EML against its manifest."""
    report = {"checked": 0, "ok": 0, "failed": []}
    for path in sorted(archive.directory.glob("*/manifest.json")):
        if path.parent.name.startswith("."):
            continue
        report["checked"] += 1
        try:
            archive.read(path.parent.name)
            report["ok"] += 1
        except (ValueError, OSError, KeyError) as error:
            report["failed"].append({"id": path.parent.name, "error": (
                str(error) if isinstance(error, ValueError) else "The backup could not be read.")})
    return report


def find_duplicates(archive, min_bytes=1):
    """Group identical attachments (by SHA-256) across archived messages."""
    groups = defaultdict(list)
    for path in sorted(archive.directory.glob("*/manifest.json")):
        if path.parent.name.startswith("."):
            continue
        try:
            raw, _ = archive.read(path.parent.name)
            parts = [(part_path, part, attachment_bytes(part))
                     for part_path, part in attachment_parts(parse(raw))]
        except (ValueError, OSError, KeyError):
            continue  # a damaged backup is reported by verify-all; it must not hide the others
        for part_path, part, data in parts:
            if len(data) >= min_bytes:
                groups[hashlib.sha256(data).hexdigest()].append(
                    {"message": path.parent.name, "part": ".".join(map(str, part_path)),
                     "filename": part.get_filename() or "", "bytes": len(data)})
    result = [{"sha256": digest, "copies": len(items), "bytes_each": items[0]["bytes"],
               "wasted_bytes": items[0]["bytes"] * (len(items) - 1), "items": items}
              for digest, items in groups.items() if len(items) > 1]
    return sorted(result, key=lambda group: -group["wasted_bytes"])


def _extra(links=False, name_pattern=None, label=False):
    """Optional optimize() arguments, passed only when set."""
    extra = {"links": links} if links else {}
    if name_pattern:
        extra["name_pattern"] = name_pattern
    if label:
        extra["label"] = True
    return extra


def batch_plan(operations, query, limit, min_bytes=0, note=False, kinds=None, links=False,
               name_pattern=None, label=False, older_than_days=0, progress=None, should_stop=None):
    """Dry-run every message matching a Gmail query; report skips and the total saving."""
    days = int(older_than_days or 0)
    if days < 0:
        raise ValueError("older_than_days cannot be negative.")
    if days:
        query = (query + f" older_than:{days}d").strip()
    ids, token = [], None
    while len(ids) < limit:
        listing = with_backoff(operations.messages.list(
            userId="me", q=query, maxResults=min(100, limit - len(ids)),
            **({"pageToken": token} if token else {})))
        ids += [item["id"] for item in listing.get("messages", [])]
        token = listing.get("nextPageToken")
        if not token:
            break
    plan = batch_plan_ids(operations, ids[:limit], min_bytes, note, kinds, links, name_pattern, label,
                          progress=progress, should_stop=should_stop)
    plan["more_available"] = bool(token) or len(ids) > limit
    return plan


def batch_plan_ids(operations, ids, min_bytes=0, note=False, kinds=None, links=False,
                   name_pattern=None, label=False, progress=None, should_stop=None):
    """Dry-run each id. `progress(done, total)` follows the work; when `should_stop()` turns true the plan ends
    cleanly with what was checked so far (plan["cancelled"] is True, plan["checked"] counts the emails)."""
    extra = _extra(links, name_pattern, label)
    note = bool(note or links)  # a link list is always visible in the mail
    plan = {"candidates": [], "skipped": [], "estimated_bytes_saved": 0, "nothing_to_remove": 0, "by_type": {}}
    for position, message_id in enumerate(ids):
        if should_stop is not None and should_stop():
            plan["cancelled"], plan["checked"], plan["total"] = True, position, len(ids)
            break
        if progress is not None:
            progress(position, len(ids))
        effective = note
        try:
            try:
                preview = operations.optimize(message_id, min_bytes=min_bytes, note=note, kinds=kinds, **extra)
            except ValueError as error:
                if links or not (note and "plain-text body" in str(error)):
                    raise
                effective = False  # an HTML-only mail cannot carry the note; remove attachments without it
                preview = operations.optimize(message_id, min_bytes=min_bytes, note=False, kinds=kinds, **extra)
        except (ProtectedMessage, ValueError) as error:
            if "No eligible attachments" in str(error):
                plan["nothing_to_remove"] += 1  # already clean or only inline/protected parts: not worth listing
            else:
                plan["skipped"].append({"id": message_id, "reason": str(error)})
            continue
        preview["note"] = effective
        plan["candidates"].append(preview)
        plan["estimated_bytes_saved"] += preview["estimated_bytes_saved"]
        for category, size in preview.get("by_type", {}).items():
            plan["by_type"][category] = plan["by_type"].get(category, 0) + size
    if progress is not None and not plan.get("cancelled"):
        progress(len(ids), len(ids))
    return plan


CLEANUP_QUERY = "has:attachment -in:trash -in:spam -in:drafts"


def cleanup_plan(operations, limit=200, min_bytes=0, note=True, kinds=None, older_than_days=0, links=False,
                 extra_query="", name_pattern=None, label=False, progress=None, should_stop=None):
    """One-click plan: every active mail with removable attachments (protected mail is skipped)."""
    days = int(older_than_days)
    if days < 0:
        raise ValueError("older_than_days cannot be negative.")
    query = CLEANUP_QUERY + (f" older_than:{days}d" if days else "")
    extra_query = "".join(" " if ord(c) < 32 or ord(c) == 127 else c for c in extra_query).strip()
    if extra_query:
        query += " " + extra_query
    return batch_plan(operations, query, limit, min_bytes, note, kinds, links, name_pattern, label,
                      progress=progress, should_stop=should_stop)


GENERIC_FAILURE = "The Gmail or local operation failed. Check pending operations."


def plain_error(error):
    """Plain-language text for a failure that stopped a run."""
    from google.auth.exceptions import GoogleAuthError
    from mailvault.storage.drive import DriveError
    from mailvault.gmail.operations import network_errors
    if isinstance(error, GoogleAuthError) or (isinstance(error, HttpError) and error.resp.status == 401):
        return "Your Google sign-in expired or was revoked. Reconnect Gmail in Settings. The run stopped safely."
    if isinstance(error, network_errors()):
        return "MailVault could not reach Google (offline or timed out). The run stopped safely; try again."
    if isinstance(error, (ValueError, DriveError)):
        return str(error)
    if isinstance(error, OSError):
        return ("A local file or the backup folder could not be used (full, moved, or unplugged). "
                "The run stopped before changing this email.")
    return GENERIC_FAILURE


def batch_apply(operations, ids, min_bytes=0, note=False, notes=None, kinds=None, limits=None, links=False,
                name_pattern=None, label=False, should_stop=None):
    """Optimize each id through the journal. A failure stops the batch so nothing is retried blindly.

    `notes` optionally overrides the note flag per message id. `limits` maps message id to the
    planned byte saving; a message whose current filters would remove more than planned is refused.
    `should_stop` (a callable) is checked before each message; when true the rest is reported as cancelled.
    """
    results = []
    for position, message_id in enumerate(ids):
        if should_stop is not None and should_stop():
            results.extend({"id": later, "state": "cancelled"} for later in ids[position:])
            break
        try:
            use_note = bool((notes or {}).get(message_id, note) or links)
            extra = _extra(links, name_pattern, label)
            if limits and message_id in limits:
                preview = operations.optimize(message_id, min_bytes=min_bytes, note=use_note, kinds=kinds, **extra)
                if preview["estimated_bytes_saved"] > limits[message_id]:
                    raise ValueError("This run would remove more than the plan showed; plan again.")
            outcome = operations.optimize(message_id, apply=True, min_bytes=min_bytes,
                                          note=use_note, kinds=kinds, **extra)
        except Exception as error:  # record, then stop: leave the rest untouched
            results.append({"id": message_id, "error": plain_error(error)})
            results.extend({"id": later, "state": "not attempted"} for later in ids[position + 1:])
            break
        results.append({"id": message_id, "operation": outcome["id"], "state": outcome["state"]})
    return results


def audit(journal, account):
    """Everything the tool ever moved to Trash, with its current state."""
    rows = []
    for item in journal.history(account):
        if item["state"] in {"trashing", "complete", "undoing", "undo_verified", "undone"}:
            rows.append({"operation": item["id"], "kind": item["kind"], "state": item["state"],
                         "trashed_message": item["message_id"],
                         "replacement": item["details"].get("candidate_id")})
    return rows


def _gone(operations, message_id):
    try:
        with_backoff(operations.messages.get(userId="me", id=message_id, format="minimal"))
    except HttpError as error:
        return error.resp.status == 404
    return False


def undo_all(operations, journal, account, *, apply=False):
    """Undo every completed operation, latest first."""
    done = [item for item in journal.history(account) if item["state"] == "complete"]
    results = []
    for position, item in enumerate(done):  # history is newest first
        try:
            outcome = operations.undo(item["id"], apply=apply)
        except HttpError as error:
            if error.resp.status == 404 and item["kind"] != "reinsert" and _gone(operations, item["message_id"]):
                # The mail this operation would bring back no longer exists in Gmail: note it, carry on.
                results.append({"operation": item["id"], "result": "source missing"})
                continue
            results.append({"operation": item["id"], "error": plain_error(error)})
            results.extend({"operation": later["id"], "result": "not attempted"}
                           for later in done[position + 1:])
            break
        except Exception as error:  # record, then stop: later undos depend on earlier ones
            results.append({"operation": item["id"], "error": plain_error(error)})
            results.extend({"operation": later["id"], "result": "not attempted"}
                           for later in done[position + 1:])
            break
        results.append({"operation": item["id"], "result": outcome.get("state", outcome)})
    return results


def safe_bundle_name(relative) -> bool:
    """A bundle entry must be a plain relative path: no drive, stream (:), '..', reserved or trailing dot/space names."""
    from mailvault.storage.store import RESERVED
    if not isinstance(relative, str) or not relative or relative.startswith(("/", "\\")) or ":" in relative:
        return False
    if any(ord(char) < 32 for char in relative):
        return False
    parts = relative.replace("\\", "/").split("/")
    return not any(part in {"", ".", ".."} or part != part.rstrip(" .")
                   or part.partition(".")[0].strip().casefold() in RESERVED for part in parts)


def export_bundle(archive, state, destination, *, encrypt=False):
    """Copy the archive and offline index to a drive with a SHA-256 checksum list.

    With encrypt=True each file is sealed with Windows DPAPI: it can only be opened by
    this Windows user, so it is for safekeeping on a drive, not for moving machines.
    """
    destination = Path(destination)
    if destination.exists() and any(destination.iterdir()):
        raise ValueError("Choose an empty destination folder.")
    here, source = destination.resolve(), archive.directory.resolve()
    if here == source or source in here.parents or here in source.parents:
        raise ValueError("The bundle folder cannot be inside (or contain) the archive folder.")
    destination.mkdir(parents=True, exist_ok=True)
    files = [path for path in archive.directory.rglob("*") if path.is_file() and not path.is_symlink()
             and not any(part.startswith(".") for part in path.relative_to(archive.directory).parts)]
    index = state / "archive-index.sqlite3"
    sums = {}
    for source in files:
        relative = Path("archive") / source.relative_to(archive.directory)
        data = source.read_bytes()
        _write(destination / relative, data, encrypt)
        sums[relative.as_posix()] = checksum(data)
    if index.is_file():
        data = index.read_bytes()
        _write(destination / "archive-index.sqlite3", data, encrypt)
        sums["archive-index.sqlite3"] = checksum(data)
    manifest = {"account": archive.account, "encrypted": encrypt, "files": sums}
    write_durable(destination / "bundle-manifest.json",
                  json.dumps(manifest, indent=2).encode("utf-8"))
    return {"destination": str(destination), "files": len(sums), "encrypted": encrypt}


def _write(path, data, encrypt):
    path.parent.mkdir(parents=True, exist_ok=True)
    if encrypt:
        from mailvault.auth import protect_token
        data = protect_token(data)
    write_durable(path, data)


def verify_bundle(directory):
    directory = Path(directory)
    manifest = json.loads((directory / "bundle-manifest.json").read_text(encoding="utf-8"))
    failed = []
    root = directory.resolve()
    for relative, digest in manifest["files"].items():
        if not safe_bundle_name(relative):
            failed.append(str(relative)[:200])
            continue
        path = (root / relative).resolve()
        if root not in path.parents:
            failed.append(relative)
            continue
        try:
            data = path.read_bytes()
            if manifest["encrypted"]:
                from mailvault.auth import protect_token
                data = protect_token(data, decrypt=True)
        except OSError:
            failed.append(relative)
            continue
        if checksum(data) != digest:
            failed.append(relative)
    return {"files": len(manifest["files"]), "failed": failed, "ok": not failed}


def restore_bundle(directory, archive_root, state):
    """Copy a verified, unencrypted bundle into a new archive root and state folder."""
    directory = Path(directory)
    result = verify_bundle(directory)
    manifest = json.loads((directory / "bundle-manifest.json").read_text(encoding="utf-8"))
    if not result["ok"] or manifest["encrypted"]:
        raise ValueError("Only a verified, unencrypted bundle can be imported on a new machine.")
    from mailvault.storage.archive import Archive
    target = Archive(Path(archive_root), manifest["account"]).directory
    root = directory.resolve()
    copied = skipped = 0
    for relative in manifest["files"]:
        source = root / relative
        if relative == "archive-index.sqlite3":
            destination = Path(state) / relative
        elif relative.startswith("archive/"):
            destination = target / relative.removeprefix("archive/")
        else:
            continue
        base = Path(state).resolve() if relative == "archive-index.sqlite3" else target.resolve()
        if base not in destination.resolve().parents:
            raise ValueError(f"Bundle entry escapes the destination folder: {relative}")
        data = source.read_bytes()
        if destination.exists():
            # Never replace an existing local file; an identical one is fine, a different one is a conflict.
            if destination.read_bytes() != data:
                raise ValueError(f"Refusing to overwrite a different local file: {destination}")
            skipped += 1
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        write_durable(destination, data)
        copied += 1
    return {"archive": str(target), "copied": copied, "already_present": skipped}


def schedule_command(python, account, output_dir, state, archive=None):
    """Return a schtasks command for a weekly read-only scan report. It is not installed."""
    script = Path(__file__).resolve().parent  # python runs the folder's __main__.py

    def quote(value):
        text = str(value).rstrip("\\") if str(value).endswith("\\") else str(value)
        return '\\"' + text.replace('"', "") + '\\"'

    parts = [quote(python), quote(script), "--account", quote(account), "--state", quote(state)]
    if archive:
        parts += ["--archive", quote(archive)]
    parts += ["scan", "--report-dir", quote(output_dir)]
    return ('schtasks /Create /SC WEEKLY /D SUN /ST 09:00 /TN "MailVault weekly scan" /TR "'
            + " ".join(parts) + '"')


def thread_message_ids(operations, thread_id):
    thread = with_backoff(operations.gmail.threads().get(userId="me", id=thread_id, format="minimal"))
    return [item["id"] for item in thread["messages"]]


def trash_report(operations, journal, account):
    """Size of the previous copies MailVault moved to Trash (they still count toward quota)."""
    total, items = 0, []
    for item in journal.history(account):
        if item["state"] != "complete":
            continue
        try:
            message = with_backoff(operations.messages.get(userId="me", id=item["message_id"], format="minimal"))
        except HttpError as error:
            if error.resp.status == 404:  # Trash was emptied: nothing left to count
                continue
            raise
        if "TRASH" in message.get("labelIds", []):
            total += message.get("sizeEstimate", 0)
            items.append({"id": item["message_id"], "bytes": message.get("sizeEstimate", 0)})
    profile = with_backoff(operations.gmail.getProfile(userId="me"))
    return {"trashed_by_mailvault_bytes": total, "messages": items,
            "mailbox_messages_total": profile["messagesTotal"],
            "note": "Gmail frees quota only after Trash is emptied (manually, or automatically after 30 days). "
                    "MailVault holds modify scope and cannot permanently delete."}


EXPLAIN_TRASH = "Space is freed only after you empty Gmail Trash."


def storage_report(operations, journal, account):
    """Estimated bytes still held in Trash by MailVault's replaced copies, and why that matters."""
    report = trash_report(operations, journal, account)
    return {"estimated_trash_bytes": report["trashed_by_mailvault_bytes"],
            "trash_messages": len(report["messages"]),
            "mailbox_messages_total": report["mailbox_messages_total"],
            "explain": EXPLAIN_TRASH
            + " MailVault cannot delete anything permanently; Gmail also empties Trash itself after 30 days."}


def _exists(operations, message_id, *, active=False):
    try:
        message = with_backoff(operations.messages.get(userId="me", id=message_id, format="minimal"))
    except HttpError as error:
        if error.resp.status == 404:
            return False
        raise
    return not (active and "TRASH" in message.get("labelIds", []))


def restore_status(operations, journal, account, message_ids):
    """Per archived message: restorable (stripped copy still in Gmail), needs_reinsert (nothing left in
    Gmail, but the archive can insert it as a new message) or in_gmail (the original is still there)."""
    copies = {}
    for item in reversed(journal.history(account)):  # oldest first, so the newest replacement wins
        if item["kind"] == "optimize" and item["state"] == "complete":
            copies[item["message_id"]] = item["details"].get("candidate_id")
        elif item["kind"] == "relink" and item["state"] == "complete":  # the copy with rebuilt Drive links
            copies[item["details"]["original_id"]] = item["details"].get("candidate_id")
    out = {}
    for message_id in message_ids:
        replacement = copies.get(message_id)
        if replacement and _exists(operations, replacement, active=True):
            out[message_id] = {"status": "restorable", "replacement_id": replacement}
        elif _exists(operations, message_id):
            out[message_id] = {"status": "in_gmail", "replacement_id": replacement}
        else:
            out[message_id] = {"status": "needs_reinsert", "replacement_id": replacement}
    return out
