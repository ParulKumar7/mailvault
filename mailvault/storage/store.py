"""Where removed attachments are kept so the mail can link to them.

A backend only has to implement `Store.put`. LocalStore is a local-folder stand-in; mailvault.storage.drive.DriveStore
implements the same protocol (put/url/verify) for Google Drive.
"""

import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Protocol

RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
NAME_LIMIT = 120


class Store(Protocol):
    def put(self, name: str, data: bytes, sha256: str) -> str:
        """Save the bytes (verified against sha256) and return a stable URL for them."""


def sanitize_name(name: str) -> str:
    """A file name that is safe on Windows and cannot escape its folder. Unicode is kept."""
    text = ILLEGAL.sub("_", " ".join(str(name or "").split()))
    text = text.replace("..", "_").strip(" .")
    if not text:
        return "attachment"
    if text.partition(".")[0].strip().casefold() in RESERVED:
        text = "_" + text
    if len(text) > NAME_LIMIT:
        _, dot, extension = text.rpartition(".")
        extension = ("." + extension) if dot and len(extension) <= 16 else ""
        text = text[:NAME_LIMIT - len(extension)].rstrip(" .") + extension
    return text or "attachment"


class LocalStore:
    """Content-addressed folder: <root>/<sha[:2]>/<sha>-<name>. Identical bytes are stored once."""

    kind = "local"

    def __init__(self, root):
        self.root = Path(root).resolve()

    def path(self, name: str, sha256: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError("Invalid SHA-256.")
        return self.root / sha256[:2] / f"{sha256}-{sanitize_name(name)}"

    def spec(self) -> str:
        return str(self.root)

    def url(self, name: str, sha256: str) -> str:
        """The URL put() will return; computed without writing anything."""
        return self.path(name, sha256).as_uri()

    def verify(self, name: str, sha256: str) -> bool:
        target = self.path(name, sha256)
        try:
            return target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == sha256
        except OSError:
            return False

    def put(self, name: str, data: bytes, sha256: str) -> str:
        if hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError("Attachment bytes do not match their SHA-256.")
        target = self.path(name, sha256)
        if self.verify(name, sha256):
            return target.as_uri()  # identical content is already stored; a damaged file is rewritten below
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, temp = tempfile.mkstemp(prefix=".tmp-", dir=target.parent)
        try:
            with os.fdopen(handle, "wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, target)
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise
        if not self.verify(name, sha256):
            raise OSError("The stored attachment failed verification after writing.")
        return target.as_uri()
