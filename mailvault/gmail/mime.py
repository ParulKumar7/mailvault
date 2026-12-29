"""Remove attachments from MIME messages without touching the rest."""

import re
from html import escape
from email import policy
from urllib.parse import unquote
from email.parser import BytesParser


LINK_HEADER = "X-MailVault-Link"  # sha256=<hex>; size=<bytes>; url=<link>
CID_REFERENCE = re.compile(r"cid:([^\"'\s<>)]+)", re.IGNORECASE)


def normalize_cid(value) -> str:
    return unquote(str(value or "")).strip().strip("<>").strip().casefold()


def referenced_cids(message) -> set[str]:
    """Content-IDs that the message body actually points at (cid: links). Only those are inline."""
    found = set()

    def visit(part):
        # Text inside an attachment is not part of this mail's body.
        if part.get_content_type() == "message/rfc822" or (part is not message and attachment_like(
                part.get_content_disposition(), part.get_filename(), part.get_content_type())):
            return
        if part.is_multipart():
            for child in part.get_payload():
                visit(child)
        elif part.get_content_maintype() == "text":
            try:
                text = (part.get_payload(decode=True) or b"").decode(part.get_content_charset() or "utf-8", "replace")
            except LookupError:
                text = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
            found.update(normalize_cid(match) for match in CID_REFERENCE.findall(text))

    visit(message)
    return found


def attachment_like(disposition, filename, content_type) -> bool:
    """An explicit attachment, or a named non-text file sent with no Content-Disposition at all (Outlook, older
    and mobile mailers do this). Named inline files and text parts stay protected."""
    disposition = (disposition or "").strip().casefold()
    if disposition == "attachment":
        return True
    content_type = (content_type or "").casefold()
    return (not disposition and bool(filename) and not content_type.startswith(("text/", "multipart/")))


def body_text(part) -> str:
    """The part's text decoded strictly with its declared charset. A mislabelled or unknown charset is refused
    instead of silently turning bytes into U+FFFD (the edited copy is what stays in Gmail)."""
    data = part.get_payload(decode=True) or b""
    try:
        return data.decode(part.get_content_charset() or "utf-8")
    except (UnicodeError, LookupError):
        raise ValueError("The mail body uses an unknown or mislabelled text encoding, so a note or link list "
                         "cannot be added safely. Use no note for this message.") from None


def attachment_data(child) -> bytes | None:
    """The attachment's real bytes; None when they cannot be known exactly (a forwarded mail with its own transfer encoding)."""
    if child.is_multipart():  # message/rfc822: keep its real bytes
        if str(child.get("Content-Transfer-Encoding", "")).strip().casefold() not in ("", "7bit", "8bit", "binary"):
            return None
        return b"".join(inner.as_bytes() for inner in child.get_payload())
    return child.get_payload(decode=True) or b""


CATEGORIES = {
    "images": ("image/", {"jpg", "jpeg", "png", "gif", "webp", "bmp", "tif", "tiff", "heic", "heif", "raw", "svg"}),
    "documents": ("", {"pdf", "doc", "docx", "odt", "rtf", "txt", "ppt", "pptx", "odp", "key", "pages", "md"}),
    "spreadsheets": ("", {"xls", "xlsx", "xlsm", "csv", "ods", "numbers"}),
    "archives": ("", {"zip", "rar", "7z", "tar", "gz", "tgz", "bz2"}),
    "video": ("video/", {"mp4", "mov", "avi", "mkv", "wmv", "webm", "m4v"}),
    "audio": ("audio/", {"mp3", "wav", "m4a", "aac", "flac", "ogg", "wma"}),
}
MIME_CATEGORY = {"application/pdf": "documents", "application/zip": "archives",
                 "application/x-zip-compressed": "archives", "application/gzip": "archives",
                 "application/x-7z-compressed": "archives", "application/vnd.rar": "archives"}


def categorize(content_type: str, filename: str | None) -> str:
    """Coarse attachment category from the MIME type and file extension."""
    content_type = (content_type or "").casefold()
    name = (filename or "").strip()
    extension = name.rpartition(".")[2].casefold() if "." in name else ""
    for name, (prefix, extensions) in CATEGORIES.items():
        if (prefix and content_type.startswith(prefix)) or extension in extensions:
            return name
    return MIME_CATEGORY.get(content_type.casefold(), "other")


MAX_NAME_PATTERN = 100


def clean_name_pattern(value):
    """None for blank; else a validated filename filter (glob such as *.mov, or a plain substring)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("The filename filter must be text.")
    value = value.strip()
    if not value:
        return None
    if len(value) > MAX_NAME_PATTERN or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"The filename filter must be at most {MAX_NAME_PATTERN} characters without control characters.")
    return value


def name_matches(pattern, filename) -> bool:
    """Case-insensitive: a glob when the pattern has * ? [ ], otherwise a substring of the file name."""
    if pattern is None:
        return True
    from fnmatch import fnmatchcase
    from unicodedata import normalize
    pattern, name = (normalize("NFC", pattern).casefold(), normalize("NFC", filename or "").casefold())
    if any(char in pattern for char in "*?["):
        # Match brackets literally too: "[draft] plan.pdf".
        return fnmatchcase(name, pattern) or pattern in name
    return pattern in name


def _size_text(size: int) -> str:
    for unit, step in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if size >= step:
            return f"{size / step:.1f} {unit}"
    return f"{size} B"


def _append_html(part, block: str) -> None:
    html = body_text(part)
    closing = list(re.finditer(r"</body\s*>", html, re.IGNORECASE))  # positions in the original text
    html = html + block if not closing else html[:closing[-1].start()] + block + html[closing[-1].start():]
    part.set_content(html, subtype="html", charset="utf-8")


def strip_attachments(raw: bytes, selected: set[tuple[int, ...]] | None = None, *,
                      min_bytes: int = 0, note: bool = False, kinds=None, report=None,
                      links=None, collected=None, name_pattern=None,
                      html_note: bool = False) -> bytes:
    """Remove explicit file attachments, keeping related and inline content intact.

    Attachment paths are zero-based indexes through the MIME containers.
    Pass None to remove every eligible attachment. Attachments smaller than
    min_bytes (decoded) are kept. With note=True a visible text footer lists
    each removed file with its size and SHA-256. kinds (category names) limits
    removal to those categories; report, if a list, receives (category, bytes).
    name_pattern (see name_matches) also limits removal to matching file names; for explicitly
    selected parts a non-matching name makes the call fail rather than remove it.
    links (a dict sha256 -> url, or a callable (name, sha256) -> url) switches on link mode:
    the visible list (plain text and/or HTML body) also gives each file's link, and a mail
    with no text body is refused. collected, if a list, receives (name, data, sha256).
    """
    from hashlib import sha256
    if kinds is not None:
        if isinstance(kinds, str) or not set(kinds) <= set(CATEGORIES) | {"other"}:
            raise ValueError("kinds must be a list of known attachment categories.")
        kinds = set(kinds)
    name_pattern = clean_name_pattern(name_pattern)
    message = BytesParser(policy=policy.SMTPUTF8).parsebytes(raw)
    removed: set[tuple[int, ...]] = set()
    notes: list[str] = []
    removed_files: list[tuple[str, int]] = []
    items: list[tuple[str, int, str, str | None]] = []
    collected_removed: list[bytes] = []
    cids = referenced_cids(message)

    def rewrite(part, path):
        content_type = part.get_content_type()
        if part.defects:
            raise ValueError("MailVault cannot safely edit malformed MIME.")
        if content_type in {"multipart/signed", "multipart/encrypted",
                            "application/pkcs7-mime", "application/x-pkcs7-mime"}:
            raise ValueError("MailVault cannot safely edit signed or encrypted MIME.")
        if part.get_content_maintype() == "text" and not part.is_multipart():
            text = part.get_payload(decode=True) or b""
            if b"-----BEGIN PGP SIGNED MESSAGE-----" in text or b"-----BEGIN PGP MESSAGE-----" in text:
                raise ValueError("MailVault cannot safely edit inline OpenPGP mail.")
        if not part.is_multipart() or part.get_content_maintype() != "multipart":
            return

        retained = []
        for index, child in enumerate(part.get_payload()):
            child_path = (*path, index)
            eligible = (
                content_type != "multipart/related"
                and attachment_like(child.get_content_disposition(), child.get_filename(), child.get_content_type())
                # Gmail adds a Content-ID to ordinary attachments, so check that the body uses it.
                and not (child.get("Content-ID") and normalize_cid(child.get("Content-ID")) in cids)
            )
            size_data = attachment_data(child) if eligible else b""
            if size_data is None:
                eligible = False  # exact bytes unknown, so keep it
            if eligible and selected is None and min_bytes:
                eligible = len(size_data) >= min_bytes
            category = categorize(child.get_content_type(), child.get_filename())
            if eligible and selected is None and kinds is not None:
                eligible = category in kinds
            if eligible and not name_matches(name_pattern, child.get_filename()):
                eligible = False
            if eligible and (selected is None or child_path in selected):
                removed.add(child_path)
                data = size_data
                collected_removed.append(data)
                if report is not None:
                    report.append((category, len(data)))
                label = " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", child.get_filename() or "attachment").split())
                digest = sha256(data).hexdigest()
                notes.append(f"- {label} ({len(data)} bytes, SHA-256 {digest})")
                removed_files.append((label, len(data)))
                url = None
                if links is not None:
                    url = links(child.get_filename() or "attachment", digest) if callable(links) else links.get(digest)
                    if not url:
                        raise ValueError("No link was provided for a removed attachment.")
                    if collected is not None:
                        collected.append((child.get_filename() or "attachment", data, digest))
                items.append((label, len(data), digest, url))
                continue
            if content_type != "multipart/related" and not attachment_like(
                    child.get_content_disposition(), child.get_filename(), child.get_content_type()):
                if rewrite(child, child_path) == "empty":
                    continue  # now empty
            retained.append(child)

        if not retained:
            if path == ():  # the mail was only attachments
                from email.message import EmailMessage
                placeholder = EmailMessage(policy=policy.SMTPUTF8)
                placeholder.set_content("")
                del placeholder["MIME-Version"]
                retained.append(placeholder)
            elif part.get_content_maintype() == "multipart":
                part.set_payload([])
                return "empty"
        part.set_payload(retained)

    rewrite(message, ())
    if links is not None and items:
        plain = message.get_body(preferencelist=("plain",))
        html_body = message.get_body(preferencelist=("html",))
        if plain is None and html_body is None:
            raise ValueError("A link list needs a text or HTML body in the message.")
        drive = all(url.startswith("https://") for *_, url in items)  # a web link works as the file name itself
        if drive:  # lets relink match files by content
            for label, size, digest, url in items:
                message[LINK_HEADER] = f"sha256={digest}; size={size}; url={url}"
        if plain is not None:
            lines = [f"- {label} ({_size_text(size)})\r\n  {url}" for label, size, digest, url in items]
            footer = "\r\n\r\nAttachments:\r\n" + "\r\n".join(lines) + "\r\n"
            plain.set_content(body_text(plain) + footer, subtype="plain", charset="utf-8")
        if html_body is not None:
            if drive:  # looks like an ordinary mail with Drive attachments
                rows = "".join(
                    f'<div style="margin:4px 0"><a href="{escape(url, quote=True)}">{escape(label)}</a> '
                    f'<span style="color:#5f6368">({_size_text(size)})</span></div>'
                    for label, size, digest, url in items)
            else:  # Gmail hides file:// links, so show the address
                rows = "".join(
                    f'<div style="margin:4px 0"><a href="{escape(url, quote=True)}">{escape(label)}</a> '
                    f'<span style="color:#5f6368">({_size_text(size)})</span><br><small>{escape(url)}</small></div>'
                    for label, size, digest, url in items)
            block = f'<div style="margin-top:16px;padding-top:8px;border-top:1px solid #dadce0"><div style="color:#5f6368;font-size:12px">Attachments</div>{rows}</div>'
            _append_html(html_body, block)
    elif note and notes:
        body = message.get_body(preferencelist=("plain",))
        html_body = message.get_body(preferencelist=("html",)) if html_note else None
        if body is None and html_body is None:
            raise ValueError("A visible note needs a plain-text body; use no note for this message.")
        footer = ("\r\n\r\n[MailVault removed these attachments; the originals are in the "
                  "local MailVault archive:]\r\n" + "\r\n".join(notes) + "\r\n")
        if body is not None:
            body.set_content(body_text(body) + footer, subtype="plain", charset="utf-8")
        if html_body is not None:
            rows = "".join(f'<div style="margin:4px 0">{escape(label)} <span style="color:#5f6368">({_size_text(size)})'
                           "</span></div>" for label, size in removed_files)
            block = ('<div style="margin-top:16px;padding-top:8px;border-top:1px solid #dadce0">'
                     '<div style="color:#5f6368;font-size:12px">Attachments removed by MailVault. '
                     f"The originals are in your MailVault backup.</div>{rows}</div>")
            try:
                _append_html(html_body, block)
            except ValueError:  # unreadable charset: the plain text still has the note
                if body is None:
                    raise
    if selected is not None and removed != selected:
        raise ValueError("At least one selected part is missing or protected.")
    if not removed:
        return raw
    out = message.as_bytes()
    _verify_kept_binary(raw, out, collected_removed)
    return out


def _binary_leaves(message):
    """Payloads of non-text leaves sent as raw 8bit/binary: re-serialising can rewrite their line endings."""
    found = []
    for part in message.walk():
        if (not part.is_multipart() and part.get_content_maintype() not in ("text", "message")
                and str(part.get("Content-Transfer-Encoding", "")).strip().casefold() in ("8bit", "binary")):
            found.append(part.get_payload(decode=True) or b"")
    return found


def _verify_kept_binary(raw, out, removed_data):
    """Refuse rather than store an edited copy whose kept raw-binary parts differ from the original."""
    from collections import Counter
    before = Counter(_binary_leaves(BytesParser(policy=policy.SMTPUTF8).parsebytes(raw)))
    before.subtract(Counter(removed_data))
    after = Counter(_binary_leaves(BytesParser(policy=policy.SMTPUTF8).parsebytes(out)))
    if +before != after:
        raise ValueError("A kept part uses raw binary encoding that cannot be rewritten safely; nothing was changed.")
