"""Portable message backups. The SQLite index can be rebuilt from these files."""

import hashlib
import json
import os
import re
from errno import ENOSPC
from pathlib import Path
from shutil import disk_usage
from tempfile import TemporaryDirectory


def checksum(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def write_durable(path: Path, data: bytes) -> None:
    with path.open("xb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def read_backup(directory: Path) -> tuple[bytes, dict]:
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    raw = (directory / "original.eml").read_bytes()
    try:
        intact = (manifest["version"] == 1 and manifest["size"] == len(raw)
                  and manifest["sha256"] == checksum(raw))
    except (KeyError, TypeError):
        intact = False
    if not intact:
        raise ValueError("The archived EML failed integrity verification.")
    return raw, manifest


class Archive:
    def __init__(self, root: Path, account: str):
        self.account = account.strip().casefold()
        if not self.account:
            raise ValueError("An account is required.")
        self.directory = root / checksum(self.account.encode("utf-8"))

    def path(self, gmail_id: str) -> Path:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", gmail_id):
            raise ValueError("Invalid Gmail message ID.")
        found = self.directory / gmail_id
        if found.resolve().parent != self.directory.resolve():  # a link or junction pointing elsewhere
            raise ValueError("Invalid Gmail message ID.")
        return found

    def read(self, gmail_id: str) -> tuple[bytes, dict]:
        raw, manifest = read_backup(self.path(gmail_id))
        try:
            owned = manifest["account"] == self.account and manifest["gmail"]["id"] == gmail_id
        except (KeyError, TypeError):
            owned = False
        if not owned:
            raise ValueError("Backup belongs to a different account or message.")
        return raw, manifest

    def backup(self, raw: bytes, gmail_metadata: dict) -> Path:
        gmail_id = gmail_metadata["id"]
        target = self.path(gmail_id)
        self.directory.mkdir(parents=True, exist_ok=True)
        manifest = {
            "version": 1,
            "account": self.account,
            "size": len(raw),
            "sha256": checksum(raw),
            "gmail": {key: value for key, value in gmail_metadata.items() if key != "raw"},
        }
        if not target.exists():
            metadata = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
            if disk_usage(self.directory).free < len(raw) + len(metadata):
                raise OSError(ENOSPC, "Insufficient free space for the EML and its manifest.")
            # Stage on the same volume so publication is a single directory rename.
            with TemporaryDirectory(prefix=".staging-", dir=self.directory) as temp:
                staged = Path(temp) / "backup"
                staged.mkdir()
                write_durable(staged / "original.eml", raw)
                write_durable(staged / "manifest.json", metadata)
                read_backup(staged)
                try:
                    staged.rename(target)
                except OSError:
                    if not target.is_dir():
                        raise
        saved, _ = self.read(gmail_id)
        if saved != raw:
            raise ValueError("A different backup already exists for this Gmail ID.")
        return target
