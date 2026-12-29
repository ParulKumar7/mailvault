"""Attachment browser backend: flat attachment listing, thumbnails, selective removal, presets, CSV report."""

import base64
import binascii
import csv
import hashlib
import io
import json
import os
import re
import tempfile
import zipfile
from datetime import datetime, timezone

from email.utils import parseaddr

from googleapiclient.errors import HttpError

from mailvault.gmail.mime import attachment_like, categorize, clean_name_pattern, name_matches, strip_attachments
from mailvault.gmail.operations import with_backoff
from mailvault.gmail.rules import ProtectedMessage, protection_reason
from mailvault.gmail.scan import attachment_rows, header, referenced_cids
from mailvault.storage.store import NAME_LIMIT, sanitize_name

ID_PATTERN = r"^[a-zA-Z0-9_-]{1,128}$"
PART_PATTERN = r"^(?:[0-9]{1,4}(?:\.[0-9]{1,4}){0,15})?$"
PAGE_TOKEN = re.compile(r"^[A-Za-z0-9_\-=+]{1,2048}$")
SORTS = ("size", "date", "name", "type", "sender")
MAX_MESSAGES_PER_REQUEST = 100
THUMB_SOURCE_LIMIT = 8 * 1024 * 1024
THUMB_SIZE = 160
THUMB_ORIGINAL_CAP = 256 * 1024
PROTECTED_CONTAINERS = {"multipart/related", "multipart/signed", "multipart/encrypted",
                        "application/pkcs7-mime", "application/x-pkcs7-mime"}
SENSITIVE_LABELS = {"TRASH", "SPAM", "DRAFT"}
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
MAX_PRESETS = 50
MAX_PIXELS = 25_000_000


def part_key(path) -> str:
    return ".".join(map(str, path))


def parse_part(text: str) -> tuple[int, ...]:
    if not re.fullmatch(PART_PATTERN, text):
        raise ValueError("Invalid attachment part path.")
    return tuple(int(item) for item in text.split(".")) if text else ()


def locate(payload, path):
    """(part, ancestor mime types) for a path of indexes through Gmail's payload tree, or (None, [])."""
    part, ancestors = payload, []
    for index in path:
        children = part.get("parts", [])
        if index >= len(children):
            return None, []
        ancestors.append(part.get("mimeType", ""))
        part = children[index]
    return part, ancestors


def sender_label_terms(sender="", label=""):
    """Gmail terms for sender/label; text is quoted and stripped of quotes and control characters."""
    def quoted(value):
        return '"' + re.sub(r'[\x00-\x1f\x7f"\\]', " ", value).strip() + '"'

    terms = []
    if sender.strip():
        terms.append("from:" + quoted(sender))
    if label.strip():
        terms.append("label:" + quoted(label))
    return terms


def gmail_query(q="", sender="", label="", older_than_days=0, min_bytes=0):
    q = re.sub(r"[\x00-\x1f\x7f]", " ", q).strip()
    terms = [q] if q else []
    terms.append("has:attachment")
    terms += sender_label_terms(sender, label)
    if older_than_days:
        terms.append(f"older_than:{int(older_than_days)}d")
    if min_bytes:
        terms.append(f"larger:{int(min_bytes)}")
    return " ".join(terms)


def encode_cursor(token, index) -> str:
    return base64.urlsafe_b64encode(json.dumps({"t": token, "i": index}).encode()).decode().rstrip("=")


def decode_cursor(cursor):
    if not cursor:
        return None, 0
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        token, index = data["t"], data["i"]
        if (token is not None and not (isinstance(token, str) and PAGE_TOKEN.match(token))) \
                or not (isinstance(index, int) and not isinstance(index, bool) and 0 <= index <= 1000):
            raise ValueError
    except (ValueError, KeyError, TypeError, binascii.Error, UnicodeError):
        raise ValueError("Invalid page cursor.") from None
    return token, index


def _reason(row, part, ancestors, payload, cids, labels, protected):
    if labels & SENSITIVE_LABELS:
        return "In Trash, Spam or Drafts."
    if protected:
        return protected
    if row["eligible"]:
        return ""
    if not row["path"]:
        return "The message itself is the attachment."
    if any(mime in PROTECTED_CONTAINERS for mime in ancestors) or part.get("mimeType") in PROTECTED_CONTAINERS:
        return "Inside a signed, encrypted or inline-image container."
    if not attachment_like(header(part, "Content-Disposition").partition(";")[0], part.get("filename"), part.get("mimeType")):
        return "Inline content, not a separate attachment."
    return "Shown inside the message body."


def message_rows(message, rules):
    mime = message.get("payload", {})
    labels = set(message.get("labelIds", []))
    timestamp = message.get("internalDate")
    date = (datetime.fromtimestamp(int(timestamp) / 1000, timezone.utc).date().isoformat()
            if timestamp is not None else "")
    sender, subject = header(mime, "From"), header(mime, "Subject")
    raw_rows = list(attachment_rows(mime))
    protected = protection_reason([sender, header(mime, "Sender")], subject, [row["name"] for row in raw_rows],
                                  labels, rules) if raw_rows else None
    cids = referenced_cids(mime)
    out = []
    for row in raw_rows:
        part, ancestors = locate(mime, parse_part(row["path"]))
        reason = _reason(row, part or {}, ancestors, mime, cids, labels, protected)
        eligible = bool(row["eligible"]) and not reason
        body = (part or {}).get("body", {})
        out.append({
            "id": f"{message['id']}:{row['path']}", "message_id": message["id"], "part": row["path"],
            "name": row["name"] or "", "type": row["type"], "category": categorize(row["type"], row["name"]),
            "bytes": row["bytes"], "eligible": eligible, "protected_reason": "" if eligible else reason,
            "sender": sender, "subject": subject, "date": date, "labels": sorted(labels),
            "thread_id": message.get("threadId", ""), "_ts": int(timestamp or 0),
            "thumb": (row["type"].casefold() in IMAGE_TYPES and 0 < row["bytes"] <= THUMB_SOURCE_LIMIT
                      and bool(body.get("attachmentId") or body.get("data"))),
        })
    return out


def list_attachments(messages, rules, *, q="", types=None, min_bytes=0, older_than_days=0, sender="", label="",
                     sort="size", direction="desc", limit=100, cursor=None, include_trash=False,
                     name_pattern=None, progress=None, should_stop=None):
    """One page of flat attachment rows. Sorting applies within the returned page (Gmail cannot sort by size).

    `progress(done, estimate)` is called as emails are checked (estimate 0 = unknown). `should_stop()` is checked
    before each email; when true the page ends there with the rows found so far and a cursor to continue.
    """
    if sort not in SORTS or direction not in {"asc", "desc"}:
        raise ValueError("Unknown sort.")
    token, start = decode_cursor(cursor)
    wanted = set(types) if types else None
    name_pattern = clean_name_pattern(name_pattern)
    query = gmail_query(q, sender, label, older_than_days, min_bytes)
    cache, rows, fetched, resume, stopped, estimate = {}, [], 0, None, False, 0
    while True:
        page = with_backoff(messages.list(userId="me", q=query, includeSpamTrash=include_trash, maxResults=100,
                                          **({"pageToken": token} if token else {})))
        references = page.get("messages", [])
        if not estimate and isinstance(page.get("resultSizeEstimate"), int):
            estimate = page["resultSizeEstimate"]
        for index in range(start, len(references)):
            if should_stop is not None and should_stop():
                resume, stopped = (token, index), True
                break
            if fetched >= MAX_MESSAGES_PER_REQUEST or (rows and len(rows) >= limit):
                resume = (token, index)
                break
            message_id = references[index]["id"]
            if message_id not in cache:
                fetched += 1
                try:
                    cache[message_id] = with_backoff(messages.get(userId="me", id=message_id, format="full"))
                except HttpError as error:
                    if error.resp.status != 404:
                        raise
                    cache[message_id] = {}  # deleted while listing: skip it
                if progress is not None:
                    progress(fetched, max(estimate, fetched) if estimate else 0)
            if not cache[message_id]:
                continue
            found = [row for row in message_rows(cache[message_id], rules)
                     if row["bytes"] >= min_bytes and (wanted is None or row["category"] in wanted)
                     and name_matches(name_pattern, row["name"])]
            if rows and len(rows) + len(found) > limit:
                resume = (token, index)
                break
            rows += found
        if resume:
            break
        token, start = page.get("nextPageToken"), 0
        if not token:
            break
    key = {"size": lambda r: r["bytes"], "date": lambda r: (r["_ts"], r["date"]),
           "name": lambda r: r["name"].casefold(), "type": lambda r: (r["type"], r["name"].casefold()),
           "sender": lambda r: r["sender"].casefold()}[sort]
    rows.sort(key=lambda r: r["id"])
    rows.sort(key=key, reverse=direction == "desc")
    totals = {}
    for row in rows:
        entry = totals.setdefault(row["category"], {"count": 0, "bytes": 0, "eligible_bytes": 0})
        entry["count"] += 1
        entry["bytes"] += row["bytes"]
        entry["eligible_bytes"] += row["bytes"] if row["eligible"] else 0
        row.pop("_ts", None)
    return {"query": query, "attachments": rows, "count": len(rows), "sort": sort, "direction": direction,
            "sorted_scope": "page", "totals": totals,
            "total_bytes": sum(item["bytes"] for item in totals.values()),
            "eligible_bytes": sum(item["eligible_bytes"] for item in totals.values()),
            "next_cursor": encode_cursor(*resume) if resume else None,
            "messages_fetched": fetched, "cancelled": stopped}


# Thumbnails

def sniff_image(data: bytes):
    """Content type from magic bytes only; the declared type and file name are never trusted."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in {b"GIF87a", b"GIF89a"}:
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def downscale(data: bytes, content_type: str):
    """(bytes, content type) shrunk to THUMB_SIZE with Pillow if installed, else a size-capped original; None if unusable."""
    try:
        from PIL import Image
    except ImportError:
        Image = None
    if Image is None:
        return (data, content_type) if len(data) <= THUMB_ORIGINAL_CAP else None
    try:
        Image.MAX_IMAGE_PIXELS = MAX_PIXELS
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size  # known from the header, before any pixel is decoded
            if width * height > MAX_PIXELS:  # Pillow itself only warns below twice its own limit
                return None
            image.load()
            image.thumbnail((THUMB_SIZE, THUMB_SIZE))
            out = io.BytesIO()
            if content_type == "image/jpeg":
                image.convert("RGB").save(out, "JPEG", quality=80)
                return out.getvalue(), "image/jpeg"
            image.convert("RGBA").save(out, "PNG")
            return out.getvalue(), "image/png"
    except Exception:  # corrupt, truncated or decompression-bomb images have no thumbnail
        return None


def thumbnail(gmail, messages, message_id: str, part: str):
    """(bytes, content type) for an image attachment, or None when there is no thumbnail."""
    path = parse_part(part)
    try:
        message = with_backoff(messages.get(userId="me", id=message_id, format="full"))
        found, _ = locate(message.get("payload", {}), path)
    except HttpError as error:
        if error.resp.status == 404:
            return None
        raise
    if not found or not path or found.get("mimeType", "").casefold() not in IMAGE_TYPES:
        return None
    body = found.get("body", {})
    if not 0 < body.get("size", 0) <= THUMB_SOURCE_LIMIT:
        return None
    try:
        if body.get("attachmentId"):
            reply = with_backoff(gmail.messages().attachments().get(
                userId="me", messageId=message_id, id=body["attachmentId"]))
            encoded = reply.get("data", "")
        else:
            encoded = body.get("data", "")
        data = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    except (binascii.Error, ValueError):
        return None
    except HttpError as error:
        if error.resp.status == 404:
            return None
        raise
    content_type = sniff_image(data) if len(data) <= THUMB_SOURCE_LIMIT else None
    return downscale(data, content_type) if content_type else None


# Selective removal

def _clean_error(error):
    from mailvault.tools import plain_error
    return plain_error(error)


def remove_attachments(operations, items, *, links=False, note=False, apply=False, name_pattern=None,
                       label=False):
    """Preview (apply=False) or run per-message selective removal through the journaled optimize().

    items: [{"message_id", "parts": [[int, ...]], "planned_bytes": int | None}]. A preview records
    per-message errors and continues; a run refuses a message that would now remove more than planned
    and stops at the first failure, leaving later messages untouched.
    """
    use_note = bool(note or links)
    extra = {"links": links} if links else {}
    if clean_name_pattern(name_pattern):  # selected parts whose file name does not match are refused
        extra["name_pattern"] = clean_name_pattern(name_pattern)
    if label:
        extra["label"] = True
    results, total = [], 0
    for position, item in enumerate(items):
        selected = {tuple(path) for path in item["parts"]}
        try:
            preview = operations.optimize(item["message_id"], selected, min_bytes=0, note=use_note, **extra)
            planned = item.get("planned_bytes")
            if apply:
                if planned is not None and preview["estimated_bytes_saved"] > planned:
                    raise ValueError("This run would remove more than the plan showed; plan again.")
                outcome = operations.optimize(item["message_id"], selected, apply=True, min_bytes=0,
                                              note=use_note, **extra)
                results.append({"message_id": item["message_id"], "operation": outcome["id"],
                                "state": outcome["state"],
                                "estimated_bytes_saved": preview["estimated_bytes_saved"]})
            else:
                results.append({"message_id": item["message_id"], "files": len(selected),
                                "estimated_bytes_saved": preview["estimated_bytes_saved"],
                                "by_type": preview.get("by_type", {})})
            total += preview["estimated_bytes_saved"]
        except Exception as error:  # ProtectedMessage is a ValueError; anything else gets a generic message
            results.append({"message_id": item["message_id"], "error": _clean_error(error)})
            if apply:
                results.extend({"message_id": later["message_id"], "state": "not attempted"}
                               for later in items[position + 1:])
                break
    return {"results": results, "estimated_bytes_saved": total, "applied": apply,
            "failed": any("error" in row for row in results)}


# Download only (read-only ZIP)

MAX_DOWNLOAD_MESSAGES = 25
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
FOLDER_LIMIT = 80


class DownloadError(Exception):
    """A download that cannot be built; `status` is the HTTP status the dashboard answers with."""

    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


class DownloadCancelled(DownloadError):
    def __init__(self):
        super().__init__("Download cancelled. Nothing was changed in Gmail.", 409)


def unique_name(name: str, taken: set) -> str:
    """`name`, or `stem (2).ext`, `stem (3).ext`... when taken. Compared case-insensitively, as on Windows."""
    stem, extension = name, ""
    head, dot, tail = name.rpartition(".")
    if dot and head and len(tail) <= 16:
        stem, extension = head, "." + tail
    candidate, number = name, 1
    while candidate.casefold() in taken:
        number += 1
        suffix = f" ({number})"
        candidate = stem[:max(1, NAME_LIMIT - len(extension) - len(suffix))].rstrip(" .") + suffix + extension
    taken.add(candidate.casefold())
    return candidate


def folder_name(message) -> str:
    """`YYYY-MM-DD sender - subject`, sanitized for Windows and capped; never contains a path separator."""
    mime = message.get("payload", {})
    try:
        date = datetime.fromtimestamp(int(message["internalDate"]) / 1000, timezone.utc).date().isoformat()
    except (KeyError, ValueError, TypeError, OverflowError, OSError):
        date = "unknown-date"
    name, address = parseaddr(header(mime, "From"))
    who = (name or address or "unknown sender").strip()
    text = sanitize_name(f"{date} {who} - {header(mime, 'Subject').strip() or '(no subject)'}")
    return text[:FOLDER_LIMIT].rstrip(" .") or "message"


def _decode(encoded: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    except (binascii.Error, ValueError):
        raise DownloadError("Gmail returned damaged attachment data. Nothing was changed.", 502) from None


def _fetch_part(gmail, message_id, body) -> bytes:
    try:
        if body.get("attachmentId"):
            reply = with_backoff(gmail.messages().attachments().get(
                userId="me", messageId=message_id, id=body["attachmentId"]))
            return _decode(reply.get("data", ""))
        return _decode(body.get("data", ""))
    except HttpError as error:
        if error.resp.status == 404:
            raise DownloadError("An attachment is no longer in Gmail.", 404) from None
        raise


def build_download_zip(gmail, messages, items, spool_dir, *, should_stop=None, progress=None,
                       max_bytes=MAX_DOWNLOAD_BYTES):
    """Fetch the selected attachments through Gmail and write them to a ZIP spooled in `spool_dir`.

    items: [{"message_id", "parts": [[int, ...]]}] (a part may also be a string like "1.2"). Read-only: nothing
    is changed in Gmail and protected mail is allowed. Returns (path, file count, bytes). Raises DownloadError;
    the spool file is deleted on any failure. Every entry name is one sanitize_name() folder plus one
    sanitize_name() file name, so no entry can contain a separator, a drive letter or "..": zip-slip is
    impossible by construction.
    """
    if not items:
        raise DownloadError("Choose at least one attachment.")
    if len(items) > MAX_DOWNLOAD_MESSAGES:
        raise DownloadError(f"Download at most {MAX_DOWNLOAD_MESSAGES} emails at a time.")
    if len({item["message_id"] for item in items}) != len(items):
        raise DownloadError("List each message once.")
    stop = should_stop or (lambda: False)
    limit_text = f"The selection is larger than {max_bytes // 1024 // 1024} MiB. Choose fewer attachments."
    plan, declared = [], 0
    for item in items:  # phase 1: read every message, check the selection and the declared size
        if stop():
            raise DownloadCancelled()
        try:
            message = with_backoff(messages.get(userId="me", id=item["message_id"], format="full"))
        except HttpError as error:
            if error.resp.status == 404:
                raise DownloadError("An email in the selection is no longer in Gmail.", 404) from None
            raise
        payload = message.get("payload", {})
        by_path = {row["path"]: row for row in attachment_rows(payload)}
        chosen = []
        for path in item["parts"]:
            key = path if isinstance(path, str) else part_key(path)
            if key not in by_path or not key:
                raise DownloadError("An attachment in the selection is not in that email.", 404)
            part, _ = locate(payload, parse_part(key))
            body = (part or {}).get("body", {})
            if not (body.get("attachmentId") or "data" in body):
                raise DownloadError("An attachment in the selection has no downloadable content.", 404)
            chosen.append((by_path[key]["name"] or "attachment", body))
            declared += int(body.get("size") or 0)
        if declared > max_bytes:
            raise DownloadError(limit_text, 413)
        plan.append((item["message_id"], folder_name(message), chosen))
    handle, name = tempfile.mkstemp(prefix="download-", suffix=".zip", dir=spool_dir)
    os.close(handle)
    try:
        total, count, folders, manifest = 0, 0, set(), []
        with zipfile.ZipFile(name, "w", zipfile.ZIP_DEFLATED) as archive:
            for position, (message_id, folder, chosen) in enumerate(plan):
                folder = unique_name(folder, folders)
                names = set()
                for original, body in chosen:
                    if stop():
                        raise DownloadCancelled()
                    data = _fetch_part(gmail, message_id, body)
                    total += len(data)
                    if total > max_bytes:
                        raise DownloadError(limit_text, 413)
                    saved = unique_name(sanitize_name(original), names)
                    archive.writestr(f"{folder}/{saved}", data)
                    manifest.append([message_id, f"{folder}/{saved}", original, len(data),
                                     hashlib.sha256(data).hexdigest()])
                    count += 1
                if progress is not None:
                    progress(position + 1, len(plan))
            out = io.StringIO()
            writer = csv.writer(out, lineterminator="\r\n")
            writer.writerow(["message_id", "saved_as", "original_name", "size", "sha256"])
            for row in manifest:
                writer.writerow([safe_cell(value) for value in row])
            archive.writestr("manifest.csv", out.getvalue().encode("utf-8-sig"))
        return name, count, total
    except BaseException:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


# Presets

def preset_query(preset):
    return " ".join(sender_label_terms(preset.get("sender", ""), preset.get("label", "")))


# CSV report

def safe_cell(value):
    """Neutralize spreadsheet formulas: a leading = + - @ (or tab/CR) gets a quote prefix."""
    if isinstance(value, str) and value[:1] in {"=", "+", "-", "@", "\t", "\r", "\n"}:
        return "'" + value
    return value


def _removed(archive, details):
    """(files, bytes, subject, sender) of an operation, recomputed from its archived original."""
    from mailvault.gmail.operations import parse
    try:
        raw, _ = archive.read(details["original_id"])
        report = []
        selected = details.get("selected")
        link = details.get("link_store")
        strip_attachments(raw, None if selected is None else {tuple(path) for path in selected},
                          min_bytes=details.get("min_bytes", 0), note=bool(details.get("note")),
                          kinds=details.get("kinds"), report=report, name_pattern=details.get("name_pattern"),
                          links=(lambda name, digest: "https://example.invalid/") if link else None)
        message = parse(raw)
        return len(report), sum(size for _, size in report), str(message["Subject"] or ""), str(message["From"] or "")
    except Exception:  # a damaged or missing archive row must not hide the others
        return "", "", "", ""


def report_csv(journal, archive, account) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(["operation_id", "message_id", "replacement_id", "date", "sender", "subject",
                     "files_removed", "bytes_removed", "store", "store_location", "state"])
    for item in reversed(journal.history(account)):
        if item["kind"] != "optimize" or item["state"] != "complete":
            continue
        details = item["details"]
        files, size, subject, sender = _removed(archive, details)
        spec = details.get("link_store")
        store = "none" if not spec else ("drive" if isinstance(spec, dict) else "local")
        location = "" if not spec else (spec.get("folder_id") or "" if isinstance(spec, dict) else spec)
        try:
            date = datetime.fromtimestamp(int(details["internal_date"]) / 1000, timezone.utc).date().isoformat()
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            date = ""
        writer.writerow([safe_cell(value) for value in (
            item["id"], item["message_id"], details.get("candidate_id", ""), date, sender, subject,
            files, size, store, location, item["state"])])
    return out.getvalue()
