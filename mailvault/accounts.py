"""Per-account folders on this PC.

Each Gmail account gets its own folder holding its journal, encrypted token, search
index and archive, so accounts never share state. A small registry file lists them.
"""

import hashlib
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

LOCAL = re.compile(r"^(?!\.)(?!.*\.\.)[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]{1,64}(?<!\.)$")
DOMAIN = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,}$")
RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


MAX_FOLDER_PATH = 140  # archive files add about 105 characters (hash folder, id, staging); stays under Windows' 260


class AccountError(ValueError):
    """A problem with an account or its folders that the user can fix."""


def normalize_email(value: str) -> str:
    email = value.strip().casefold()
    local, _, domain = email.rpartition("@")
    if len(email) > 254 or not LOCAL.fullmatch(local) or not DOMAIN.fullmatch(domain):
        raise AccountError("Enter a valid email address.")
    return email


def folder_name(email: str) -> str:
    safe = re.sub(r"[^a-z0-9._-]", "_", email)[:60]
    return f"{safe}-{hashlib.sha256(email.encode()).hexdigest()[:8]}"


def _key(path: Path) -> str:
    """Comparable form of a folder path. Resolving also expands Windows short names such as RUNNER~1."""
    return os.path.normcase(str(Path(path).resolve())).rstrip("\\/")


def _overlaps(first: Path, second: Path) -> bool:
    a, b = _key(first), _key(second)
    return a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep)


def clean_folder(value: str, label: str) -> Path:
    """Resolve a user-supplied folder and refuse paths that are unsafe for private mail data."""
    text = value.strip()
    if text.startswith(("\\\\", "//")):
        raise AccountError(f"{label} cannot be a network or device path.")
    if not Path(text).is_absolute():
        raise AccountError(f"{label} must be a full absolute path.")
    if ":" in text[2:] or any(ord(char) < 32 for char in text):
        raise AccountError(f"{label} cannot contain stream names, colons or control characters.")
    if len(text) > MAX_FOLDER_PATH:
        raise AccountError(f"{label} is too long for Windows.")
    if any(part != part.rstrip(" .") for part in re.split(r"[\\/]", text) if part not in {".", ".."}):
        raise AccountError(f"{label} cannot have names ending in a dot or space.")
    path = Path(text).resolve()
    if path == Path(path.anchor):
        raise AccountError(f"{label} cannot be a drive root.")
    if any(part.split(".")[0].strip().casefold() in RESERVED for part in path.parts[1:]):
        raise AccountError(f"{label} uses a reserved Windows name.")
    system = os.environ.get("SystemRoot")
    if system and _overlaps(path, Path(system)):
        raise AccountError(f"{label} cannot be inside the Windows folder.")
    return path


def _holds_data(state: Path, archive: Path) -> bool:
    """True if the account folders contain backups, journal operations, or a saved Gmail/Drive sign-in."""
    import sqlite3
    try:
        if archive.is_dir() and any(archive.rglob("manifest.json")):
            return True
        for token in state.glob("*token-*.dpapi") if state.is_dir() else []:
            return True
        journal = state / "operations.sqlite3"
        if journal.is_file():
            with sqlite3.connect(journal) as database:
                if database.execute("SELECT 1 FROM operations LIMIT 1").fetchone():
                    return True
        attachments = state / "attachments"
        if attachments.is_dir() and any(attachments.rglob("*")):
            return True
    except (OSError, sqlite3.Error):
        return True  # cannot tell: keep it
    return False


class Accounts:
    def __init__(self, home: Path):
        self.home = Path(home).resolve()
        self.file = self.home / "accounts.json"
        self.lock = self.home / "accounts.lock"

    @contextmanager
    def _locked(self):
        self.home.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + 10
        while True:
            try:
                handle = os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except FileExistsError:
                try:
                    if time.time() - self.lock.stat().st_mtime > 30:
                        self.lock.unlink()  # stale lock from a crashed process
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() > deadline:
                    raise AccountError("The account list is busy. Try again.")
                time.sleep(0.05)
        try:
            yield
        finally:
            os.close(handle)
            try:
                self.lock.unlink()
            except FileNotFoundError:
                pass

    def _read(self) -> dict:
        if not self.file.is_file():
            return {}
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or any(
                    not isinstance(v, dict) or set(v) != {"state", "archive"} for v in data.values()):
                raise ValueError
            return data
        except ValueError as error:
            raise AccountError(f"{self.file} is damaged. Fix or delete it, then add the accounts again.") from error

    def _write(self, data: dict) -> None:
        descriptor, name = tempfile.mkstemp(dir=self.home, prefix="accounts-", suffix=".tmp")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(data, file, indent=2)
                file.flush()
                os.fsync(file.fileno())
            os.replace(name, self.file)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def list(self) -> list[dict]:
        return [{"email": email, **entry} for email, entry in sorted(self._read().items())]

    def get(self, email: str) -> SimpleNamespace:
        email = normalize_email(email)
        entry = self._read().get(email)
        if entry is None:
            raise KeyError(email)
        return SimpleNamespace(account=email, state=Path(entry["state"]), archive=Path(entry["archive"]))

    @staticmethod
    def _check_free(email, state, archive, data):
        if _overlaps(state, archive) and not (
                _key(archive) == _key(state) or _key(archive).startswith(_key(state) + os.sep)):
            raise AccountError("The backups folder cannot contain the account folder.")
        for other, entry in data.items():
            if other == email:
                continue
            for mine in (state, archive):
                for theirs in (Path(entry["state"]), Path(entry["archive"])):
                    if _overlaps(mine, theirs):
                        raise AccountError(f"That folder overlaps the one used by {other}.")

    def add(self, email: str, folder: str | None = None, archive: str | None = None) -> dict:
        email = normalize_email(email)
        state = (clean_folder(folder, "Folder") if folder
                 else self.home / "accounts" / folder_name(email))
        backups = clean_folder(archive, "Backups folder") if archive else state / "archive"
        for protected, label in ((self.home, "the MailVault home folder"),
                                 (Path(__file__).resolve().parents[1], "the MailVault program folder")):
            for path in (state, backups):
                if _key(path) == _key(protected):
                    raise AccountError(f"A folder cannot be {label}.")
        with self._locked():
            data = self._read()
            if email in data:
                raise AccountError("This account is already added.")
            self._check_free(email, state, backups, data)
            created = []
            try:
                for path in (state, backups):
                    if not path.exists():
                        path.mkdir(parents=True)
                        created.append(path)
                data[email] = {"state": str(state), "archive": str(backups)}
                self._write(data)
            except OSError as error:
                for path in reversed(created):
                    try:
                        path.rmdir()
                    except OSError:
                        pass
                raise AccountError(f"Could not create the folders: {error.strerror or error}") from error
        return {"email": email, "state": str(state), "archive": str(backups)}

    def remove(self, email: str) -> dict:
        """Forget an account. Its folders are deleted only when they hold nothing worth keeping (no backups, no
        recorded operations, no saved sign-in); otherwise they are left alone and reported."""
        import shutil
        import sqlite3
        email = normalize_email(email)
        with self._locked():
            data = self._read()
            if email not in data:
                raise AccountError("That account is not in the list.")
            entry = data.pop(email)
            state, archive = Path(entry["state"]), Path(entry["archive"])
            kept = _holds_data(state, archive)
            self._write(data)
        removed = False
        if not kept:
            home_accounts = (self.home / "accounts").resolve()
            for folder in (archive, state):
                try:
                    if folder.is_dir() and (folder.resolve() == home_accounts or home_accounts in folder.resolve().parents):
                        shutil.rmtree(folder, ignore_errors=True)  # only folders MailVault itself created for this account
                        removed = True
                except OSError:
                    pass
        return {"email": email, "folders_deleted": removed, "kept_folder": str(state) if kept else None}

    def register_existing(self, email: str, state: Path, archive: Path) -> None:
        """Record an account whose folders already exist (for example from earlier CLI use)."""
        email = normalize_email(email)
        state, archive = Path(state).resolve(), Path(archive).resolve()
        with self._locked():
            data = self._read()
            entry = data.get(email)
            if entry is not None:
                if (_key(Path(entry["state"])), _key(Path(entry["archive"]))) != (_key(state), _key(archive)):
                    raise AccountError(f"{email} is already registered with different folders.")
                return
            for other, existing in data.items():
                for mine in (state, archive):
                    for theirs in (Path(existing["state"]), Path(existing["archive"])):
                        if _overlaps(mine, theirs):
                            raise AccountError(f"That folder overlaps the one used by {other}.")
            data[email] = {"state": str(state), "archive": str(archive)}
            self._write(data)
