"""Rebuild broken Google Drive links from files the person downloaded from Drive (no PC backup needed).

A MailVault Drive file is named "<first 12 hex of its SHA-256>-<name>", and newer emails also carry an
invisible X-MailVault-Link header (sha256, size, url) for every link. So a file picked on the PC is matched to a
link by its content: exactly by SHA-256 when the email has the header, otherwise by name and size, and only if
the file's own content still matches the 12-character prefix in its name.

The new email text comes from the email copy that is in Gmail now; only the link addresses change.
"""

import hashlib
import html
import re
import zipfile
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser
from pathlib import Path

from mailvault.gmail.mime import LINK_HEADER, _size_text, body_text
from mailvault.gmail.operations import Refused
from mailvault.storage.store import sanitize_name

DRIVE_LINK = re.compile(r"https://drive\.google\.com/file/d/([A-Za-z0-9_-]{10,200})/view[^\s\"'<>]*")
PREFIXED = re.compile(r"^([0-9a-f]{12})-(.+)$")
COPY_NUMBER = re.compile(r" \(\d{1,3}\)(?=\.[^.]*$|$)")  # "report (1).pdf" from a second download
HEADER_PART = re.compile(r"^sha256=([0-9a-f]{64}); size=(\d{1,12}); url=(\S+)$")
HTML_ROW = re.compile(r'<a href="([^"]+)">([^<]*)</a> <span style="color:#5f6368">\(([^)]*)\)</span>')
PLAIN_ROW = re.compile(r"^- (.+) \(([^()\r\n]*)\)\r?\n  (https://\S+)", re.MULTILINE)
OLD_PLAIN_ROW = re.compile(r"^- (.+) \((\d{1,12}) bytes, SHA-256 ([0-9a-f]{64})\)\r?\n  Link: (https://\S+)", re.MULTILINE)
MAX_FILE_BYTES = 60_000_000  # Gmail never had a larger attachment; also caps what a zip member may expand to
MAX_FILES = 5000


def file_id(url: str) -> str:
    found = DRIVE_LINK.fullmatch(url)
    return found.group(1) if found else ""


class RelinkError(Refused):
    """A plain-language problem with the picked files; nothing was changed."""


@dataclass
class Link:
    url: str
    file_id: str
    name: str
    size_text: str
    sha256: str | None = None
    size: int | None = None


@dataclass
class Picked:
    """One picked file (or one file inside a picked zip). Bytes are read again only when uploaded."""
    path: Path
    member: str | None
    name: str
    size: int
    sha256: str
    base: str = field(default="")      # name without the "<prefix>-" part and without " (1)"
    trusted: bool = field(default=False)  # its content matches the prefix in its name

    def read(self) -> bytes:
        if self.member is None:
            data = self.path.read_bytes()
        else:
            with zipfile.ZipFile(self.path) as bundle:
                data = bundle.read(self.member)
        if hashlib.sha256(data).hexdigest() != self.sha256:
            raise RelinkError(f"{self.name} changed on disk while MailVault was using it. Nothing was changed for it.")
        return data


def parse(raw: bytes):
    return BytesParser(policy=policy.SMTPUTF8).parsebytes(raw)


def read_links(raw: bytes) -> list[Link]:
    """Drive links in a MailVault copy, from its invisible header (exact) or its visible Attachments list."""
    message = parse(raw)
    found: dict[str, Link] = {}
    for value in message.get_all(LINK_HEADER, []):
        hit = HEADER_PART.match(" ".join(str(value).split()))
        if hit and DRIVE_LINK.fullmatch(hit.group(3)):
            sha, size, url = hit.group(1), int(hit.group(2)), hit.group(3)
            found[url] = Link(url, DRIVE_LINK.fullmatch(url).group(1), "", _size_text(size), sha, size)
    plain = message.get_body(preferencelist=("plain",))
    html_body = message.get_body(preferencelist=("html",))
    rows = []
    if plain is not None:
        rows = [(name, size, url) for name, size, url in PLAIN_ROW.findall(body_text(plain))]
    if not rows and html_body is not None:
        rows = [(html.unescape(name), size, html.unescape(url)) for url, name, size in HTML_ROW.findall(body_text(html_body))]
    if plain is not None:  # the first format: size in bytes and full SHA-256 in the text (exact, like the header)
        for name, size, sha, url in OLD_PLAIN_ROW.findall(body_text(plain)):
            match = DRIVE_LINK.fullmatch(url)
            if match and url not in found:
                found[url] = Link(url, match.group(1), name, _size_text(int(size)), sha, int(size))
    for name, size_text, url in rows:
        match = DRIVE_LINK.fullmatch(url)
        if not match:
            continue
        link = found.get(url)
        if link:
            link.name = link.name or name
        else:
            found[url] = Link(url, match.group(1), name, size_text)
    return list(found.values())


def _describe(path: Path, member: str | None, name: str, data: bytes) -> Picked:
    sha = hashlib.sha256(data).hexdigest()
    hit = PREFIXED.match(name)
    base = COPY_NUMBER.sub("", hit.group(2) if hit else name)
    return Picked(path, member, name, len(data), sha, base, bool(hit and sha.startswith(hit.group(1))))


def collect(paths) -> list[Picked]:
    """Every picked file; a picked .zip (Google Drive's bulk download) contributes the files inside it."""
    out: list[Picked] = []
    for raw_path in paths:
        path = Path(raw_path)
        if not path.is_absolute() or not path.is_file():
            raise RelinkError(f"{path} is not a file on this PC.")
        if path.suffix.casefold() == ".zip":
            try:
                with zipfile.ZipFile(path) as bundle:
                    for info in bundle.infolist():
                        if info.is_dir() or info.file_size > MAX_FILE_BYTES:
                            continue
                        name = Path(info.filename.replace("\\", "/")).name
                        if name:
                            out.append(_describe(path, info.filename, name, bundle.read(info)))
                        if len(out) > MAX_FILES:
                            raise RelinkError(f"Pick at most {MAX_FILES} files at a time.")
                continue
            except zipfile.BadZipFile:
                pass  # not a real zip: treat it as an ordinary file (it may itself be an attachment)
        if path.stat().st_size > MAX_FILE_BYTES:
            continue
        out.append(_describe(path, None, path.name, path.read_bytes()))
        if len(out) > MAX_FILES:
            raise RelinkError(f"Pick at most {MAX_FILES} files at a time.")
    return out


def match(link: Link, files: list[Picked]) -> tuple[Picked | None, str]:
    """(file, '') when exactly one content fits the link, else (None, reason)."""
    if link.sha256:
        for item in files:
            if item.sha256 == link.sha256:
                return item, ""
        return None, "no picked file has this content"
    wanted = sanitize_name(link.name)
    fits = [item for item in files if item.trusted and item.base == wanted and _size_text(item.size) == link.size_text]
    contents = {item.sha256 for item in fits}
    if len(contents) == 1:
        return fits[0], ""
    if len(contents) > 1:
        return None, "several picked files have this name and size; pick only the right one"
    return None, "no picked file has this name and size"


def rewrite(raw: bytes, replacements: dict[str, tuple[str, str, int]], operation_header: str, operation_id: str) -> bytes:
    """The same email with each old link address swapped for its new one (url -> (new url, sha256, size)).

    Only the link addresses change: text, other parts and headers stay as they are. The invisible link list is
    written again so a later rebuild can match exactly.
    """
    message = parse(raw)
    for part in message.walk():
        if part.is_multipart() or part.get_content_maintype() != "text" or part.get_filename():
            continue
        subtype = part.get_content_subtype()
        if subtype not in ("plain", "html"):
            continue
        text = body_text(part)
        changed = text
        for old, (new, _, _) in replacements.items():
            changed = changed.replace(old, new)
            if subtype == "html":
                changed = changed.replace(html.escape(old, quote=True), html.escape(new, quote=True))
        if changed != text:
            part.set_content(changed, subtype=subtype, charset="utf-8")
    links = {}
    for value in message.get_all(LINK_HEADER, []):
        hit = HEADER_PART.match(" ".join(str(value).split()))
        if hit:
            links[hit.group(3)] = (hit.group(1), int(hit.group(2)))
    for old, (new, sha, size) in replacements.items():
        links.pop(old, None)
        links[new] = (sha, size)
    del message[LINK_HEADER]
    for url, (sha, size) in links.items():
        message[LINK_HEADER] = f"sha256={sha}; size={size}; url={url}"
    del message[operation_header]
    message[operation_header] = operation_id
    return message.as_bytes()
