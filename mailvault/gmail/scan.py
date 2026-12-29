"""Estimate Gmail storage from message metadata and MIME part sizes."""

import re
from base64 import urlsafe_b64decode
from collections import Counter
from datetime import datetime, timezone
from email.utils import parseaddr
from pathlib import Path
from shutil import disk_usage
from urllib.parse import unquote

from mailvault.gmail.mime import attachment_like
from mailvault.gmail.operations import with_backoff


def header(part, name):
    return next((item["value"] for item in part.get("headers", [])
                 if item["name"].casefold() == name.casefold()), "")


def referenced_cids(part):
    """cid: links found in the text bodies Gmail returned with the message."""
    found = set()
    if part.get("mimeType", "").startswith("text/"):
        data = part.get("body", {}).get("data")
        if data:
            text = urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
            found.update(unquote(match).strip().strip("<>").casefold()
                         for match in re.findall(r"cid:([^\"'\s<>)]+)", text, re.IGNORECASE))
    for child in part.get("parts", []):
        found |= referenced_cids(child)
    return found


def attachment_rows(part, path=(), protected=False, cids=None):
    mime = part.get("mimeType", "")
    protected = protected or mime in {
        "multipart/related", "multipart/signed", "multipart/encrypted",
        "application/pkcs7-mime", "application/x-pkcs7-mime",
    }
    cids = referenced_cids(part) if cids is None else cids
    disposition = header(part, "Content-Disposition").partition(";")[0].strip().casefold()
    if part.get("filename") or disposition == "attachment":
        yield {"path": ".".join(map(str, path)), "name": part.get("filename") or "",
               "type": mime or "application/octet-stream", "bytes": int(part.get("body", {}).get("size") or 0),
               "eligible": (bool(path) and attachment_like(disposition, part.get("filename"), mime) and not protected
                            and header(part, "Content-ID").strip().strip("<>").casefold() not in cids)}
    elif mime.startswith("multipart/"):
        for index, child in enumerate(part.get("parts", [])):
            yield from attachment_rows(child, (*path, index), protected, cids)


def scan_mailbox(messages, *, query="", limit=100, archive_path: Path):
    if limit < 1:
        raise ValueError("The scan limit must be positive.")
    items = []
    senders, years, types = Counter(), Counter(), Counter()
    message_bytes = trash_bytes = attachment_bytes = eligible_bytes = 0
    page_token = None
    seen = set()
    while len(items) < limit:
        page = with_backoff(messages.list(
            userId="me", q=query, includeSpamTrash=True, pageToken=page_token,
            maxResults=min(500, limit - len(items)),
        ))
        for reference in page.get("messages", []):
            message_id = reference["id"]
            if message_id in seen:
                continue
            seen.add(message_id)
            message = with_backoff(messages.get(userId="me", id=message_id, format="full"))
            mime = message.get("payload", {})
            labels = set(message.get("labelIds", []))
            sender = header(mime, "From")
            by_address = parseaddr(sender)[1].casefold() or sender or "Unknown"
            timestamp = message.get("internalDate")
            date = (datetime.fromtimestamp(int(timestamp) / 1000, timezone.utc).date().isoformat()
                    if timestamp is not None else "")
            size = message.get("sizeEstimate", 0)
            rows = list(attachment_rows(mime))
            if labels & {"TRASH", "SPAM", "DRAFT"}:
                for row in rows:
                    row["eligible"] = False
            decoded_size = sum(row["bytes"] for row in rows)
            eligible = sum(row["bytes"] for row in rows if row["eligible"])
            for row in rows:
                types[row["type"]] += row["bytes"]
            message_bytes += size
            attachment_bytes += decoded_size
            eligible_bytes += eligible
            if "TRASH" in labels:
                trash_bytes += size
            senders[by_address] += size
            years[date[:4] or "Unknown"] += size
            items.append({"id": message_id, "subject": header(mime, "Subject"), "sender": sender,
                          "date": date, "labels": sorted(labels), "estimated_bytes": size,
                          "attachment_bytes": decoded_size, "eligible_attachment_bytes": eligible,
                          "attachments": rows})
        page_token = page.get("nextPageToken")
        if not page_token:
            break
    existing = next((path for path in (archive_path, *archive_path.parents) if path.exists()), None)
    largest_attachments = [
        row | {"message_id": item["id"], "subject": item["subject"]}
        for item in items for row in item["attachments"]
    ]
    return {"query": query, "messages_scanned": len(items), "has_more": bool(page_token),
            "estimated_message_bytes": message_bytes, "estimated_trash_bytes": trash_bytes,
            "decoded_attachment_bytes": attachment_bytes, "eligible_attachment_bytes": eligible_bytes,
            "local_free_bytes": disk_usage(existing).free if existing else 0,
            "message_bytes_by_sender": dict(senders.most_common()),
            "message_bytes_by_year": dict(sorted(years.items())),
            "attachment_bytes_by_type": dict(types.most_common()),
            "messages": sorted(items, key=lambda item: (-item["estimated_bytes"], item["id"])),
            "largest_attachments": sorted(largest_attachments, key=lambda row: -row["bytes"])[:25]}
