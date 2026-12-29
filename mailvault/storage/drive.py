"""Optional Google Drive store for removed attachments (opt-in, separate consent).

Uses only the drive.file scope: MailVault can create and manage the files it created itself and
cannot see anything else in Drive. The Drive token is a separate encrypted file from the Gmail
token. Files stay private to the owner: no permission or sharing call is ever made.
"""

import hashlib
import io
import json
import os
import re
import tempfile
from pathlib import Path
import threading
from concurrent.futures import ThreadPoolExecutor
from time import sleep

from googleapiclient.errors import HttpError

from mailvault.storage.store import sanitize_name

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.file"]
FOLDER_NAME = "MailVault attachments"
FOLDER_MIME = "application/vnd.google-apps.folder"
DRIVE_MAX_DAYS = 7  # Google expires refresh tokens of apps in Testing mode after 7 days
RETRYABLE = {429, 500, 502, 503, 504}
FIELDS = "id,name,size,md5Checksum,webViewLink,appProperties"
ID = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
SHA = re.compile(r"^[0-9a-f]{64}$")


class DriveError(Exception):
    """Google Drive could not complete a request; nothing was trashed because of it."""


class DriveNotConnected(DriveError):
    """Google Drive is not connected (or its connection expired)."""


def token_path(state: Path, directory_name: str) -> Path:
    return Path(state) / f"drive-token-{directory_name}.dpapi"


def drive_state(token: Path) -> str:
    from mailvault.auth import connection_state
    return connection_state(token, DRIVE_MAX_DAYS)


def load_credentials(token: Path):
    """Credentials from the encrypted Drive token, refreshed if needed. Never used for Gmail."""
    from google.auth.exceptions import GoogleAuthError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    from mailvault.auth import protect_token

    state = drive_state(token)
    if state != "connected":
        raise DriveNotConnected("Google Drive is not connected. Connect it in Settings first." if state == "none"
                                else "The Google Drive connection expired. Reconnect it in Settings.")
    info = json.loads(protect_token(Path(token).read_bytes(), decrypt=True))
    credentials = Credentials.from_authorized_user_info(info, DRIVE_SCOPES)
    if not credentials.valid:
        try:
            credentials.refresh(Request())
        except GoogleAuthError as error:
            if "invalid_grant" in str(error):  # expired or revoked at Google: drop it so Settings offers Connect again
                Path(token).unlink(missing_ok=True)
            raise DriveNotConnected("Google rejected the saved Drive connection (it may have expired). "
                                    "Reconnect Google Drive in Settings.") from error
    return credentials


def connect_drive(credentials_file, account, token: Path, *, authorizer=None):
    """Run the separate Drive consent (loopback flow, PKCE) and save an encrypted Drive token."""
    from mailvault.auth import authorize, forget, protect_token

    token = Path(token)
    if drive_state(token) == "expired":
        forget(token)  # never revoke here: that would also end the Gmail connection (same Google grant)
    credentials = (authorizer or authorize)(credentials_file, account, token, DRIVE_SCOPES)
    if set(credentials.scopes or DRIVE_SCOPES) != set(DRIVE_SCOPES):
        raise DriveError("Google granted a different permission than requested; the Drive connection was not saved.")
    if not token.exists():
        encrypted = protect_token(credentials.to_json().encode("utf-8"))
        with token.open("xb") as file:
            file.write(encrypted)
            file.flush()
            os.fsync(file.fileno())
    return credentials


def build_service(credentials):
    from googleapiclient.discovery import build
    return build("drive", "v3", credentials=credentials, cache_discovery=False)


class DriveStore:
    """Content-addressed Drive folder: files are named <sha[:12]>-<name> and tagged with their SHA-256."""

    kind = "drive"

    RESUMABLE_BYTES = 8 * 1024 * 1024   # bigger files go up in resumable chunks (a dropped connection continues)
    CHUNK_BYTES = 8 * 1024 * 1024       # must be a multiple of 256 KiB
    UPLOAD_WORKERS = 4                  # files of one email uploaded at the same time

    def __init__(self, service, *, folder_id=None, cache: Path | None = None, pause=sleep, attempts=5,
                 service_factory=None):
        self.files = service.files()
        self._service_factory = service_factory  # builds one more Drive service (one per upload thread)
        self.cache = Path(cache) if cache else None
        self._folder = folder_id
        self.pause = pause
        self.attempts = attempts
        self._links = {}
        if folder_id is not None and not ID.fullmatch(str(folder_id)):
            raise ValueError("Invalid Drive folder id.")

    def _call(self, request):
        last = None
        for attempt in range(self.attempts):
            try:
                return request.execute(num_retries=0)
            except HttpError as error:
                status = error.resp.status
                detail = str(error.reason or "") + bytes(error.content or b"").decode("utf-8", "replace")
                transient = status in RETRYABLE or (status == 403 and any(
                    word in detail for word in ("rateLimitExceeded", "userRateLimitExceeded", "Rate Limit")))
                if not transient:
                    raise DriveError(f"Google Drive returned HTTP {status}.") from error
                last = f"HTTP {status}"
            except (OSError, TimeoutError) as error:
                last = type(error).__name__
            if attempt < self.attempts - 1:
                self.pause(min(30, 2 ** attempt))
        raise DriveError(f"Google Drive kept failing ({last}). Nothing was changed in Gmail; try again later.")

    @property
    def folder_id(self) -> str:
        if self._folder:
            return self._folder
        if self.cache and self.cache.is_file():
            try:
                cached = json.loads(self.cache.read_text(encoding="utf-8")).get("folder_id")
            except (OSError, ValueError):
                cached = None
            if isinstance(cached, str) and ID.fullmatch(cached):
                self._folder = cached
                return cached
        found = self._call(self.files.list(
            q=f"mimeType='{FOLDER_MIME}' and name='{FOLDER_NAME}' and trashed=false "
              "and appProperties has { key='mailvault' and value='attachments' }",
            fields="files(id)", pageSize=1, spaces="drive")).get("files", [])
        if found:
            folder = found[0]["id"]
        else:
            folder = self._call(self.files.create(
                body={"name": FOLDER_NAME, "mimeType": FOLDER_MIME,
                      "appProperties": {"mailvault": "attachments"}}, fields="id"))["id"]
        if not ID.fullmatch(str(folder)):
            raise DriveError("Google Drive returned an unexpected folder id.")
        self._folder = folder
        if self.cache:
            descriptor, temp = tempfile.mkstemp(dir=self.cache.parent, prefix=".tmp-")
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump({"folder_id": folder}, file)
            os.replace(temp, self.cache)
        return folder

    def file_status(self, file_id: str) -> str:
        """'ok', 'trashed' (in Drive's Trash, can be restored with its link intact) or 'gone'."""
        if not ID.fullmatch(str(file_id)):
            return "gone"
        try:
            found = self.files.get(fileId=file_id, fields="id,trashed").execute(num_retries=0)
        except HttpError as error:
            if error.resp.status in (403, 404):  # deleted, or no longer one of MailVault's files
                return "gone"
            raise DriveError(f"Google Drive returned HTTP {error.resp.status}.") from error
        return "trashed" if found.get("trashed") else "ok"

    def untrash(self, file_id: str) -> None:
        """Take one of MailVault's own files (or its folder) out of Drive's Trash: its old link works again."""
        if not ID.fullmatch(str(file_id)):
            raise ValueError("Invalid Drive file id.")
        self._call(self.files.update(fileId=file_id, body={"trashed": False}, fields="id"))

    def ensure_folder(self) -> str:
        """The folder for new uploads: restored from Drive's Trash, or made again if it was deleted."""
        folder = self.folder_id
        state = self.file_status(folder)
        if state == "trashed":
            self.untrash(folder)
        elif state == "gone":
            self._folder = None
            if self.cache:
                self.cache.unlink(missing_ok=True)
            folder = self.folder_id
        return folder

    def forget(self, sha256: str) -> None:
        """Drop a remembered link (its file was deleted), so put() checks Drive and uploads again."""
        self._links.pop(sha256, None)

    def spec(self) -> dict:
        """What the journal stores so a resume rebuilds the same copy."""
        return {"kind": "drive", "folder_id": self.folder_id}

    @staticmethod
    def drive_name(name: str, sha256: str) -> str:
        # The file keeps its own name in Drive, so a download is named like the attachment. Content is tracked by the
        # sha256 in the file's properties, and every email records its links' hashes. (Files from before this change
        # carry a "<sha12>-" prefix, which matching still understands.)
        return sanitize_name(name)

    def _find(self, sha256):
        if not SHA.fullmatch(sha256):
            raise ValueError("Invalid SHA-256.")
        return self._call(self.files.list(
            q=f"'{self.folder_id}' in parents and trashed=false "
              f"and appProperties has {{ key='sha256' and value='{sha256}' }}",
            fields=f"files({FIELDS})", pageSize=10, spaces="drive")).get("files", [])

    @staticmethod
    def _matches(item, data: bytes) -> bool:
        return (item.get("md5Checksum") == hashlib.md5(data, usedforsecurity=False).hexdigest()
                and str(item.get("size")) == str(len(data)) and bool(item.get("webViewLink")))

    def url(self, name: str, sha256: str) -> str:
        """The link put() returned (or would return) for these bytes; never uploads."""
        if sha256 in self._links:
            return self._links[sha256]
        for item in self._find(sha256):
            if item.get("webViewLink") and item.get("appProperties", {}).get("sha256") == sha256:
                self._links[sha256] = item["webViewLink"]
                return item["webViewLink"]
        raise DriveError("The attachment is not in Google Drive yet.")

    def verify(self, name: str, sha256: str) -> bool:
        try:
            return bool(self.url(name, sha256))
        except DriveError:
            return False

    def _upload_chunks(self, request):
        """A resumable upload: sends one chunk at a time; transient failures are retried for that chunk only."""
        try:
            response = None
            while response is None:
                _, response = request.next_chunk(num_retries=self.attempts - 1)
            return response
        except HttpError as error:
            raise DriveError(f"Google Drive returned HTTP {error.resp.status}.") from error
        except (OSError, TimeoutError) as error:
            raise DriveError(f"Google Drive kept failing ({type(error).__name__}). Nothing was changed in Gmail; "
                             "try again later.") from error

    def put_many(self, items, workers=None):
        """Upload several (name, data, sha256) files, a few at a time. Each thread has its own Drive connection
        (the Google library is not thread-safe); identical content is uploaded once. The first failure stops the
        batch and is raised after the running uploads finish, so nothing is left half-checked."""
        unique = {}
        for name, data, digest in items:
            unique.setdefault(digest, (name, data, digest))
        todo = [item for digest, item in unique.items() if digest not in self._links]
        workers = min(workers or self.UPLOAD_WORKERS, len(todo))
        if workers < 2 or self._service_factory is None:
            for item in todo:
                self.put(*item)
            return
        self.folder_id  # found or made once, here, so the threads never create two folders
        local = threading.local()

        def work(item):
            worker = getattr(local, "store", None)
            if worker is None:
                worker = local.store = DriveStore(self._service_factory(), folder_id=self.folder_id, pause=self.pause,
                                                  attempts=self.attempts)
            return item[2], worker.put(*item)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for digest, url in pool.map(work, todo):
                self._links[digest] = url

    def put(self, name: str, data: bytes, sha256: str) -> str:
        if hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError("Attachment bytes do not match their SHA-256.")
        if sha256 in self._links:
            return self._links[sha256]  # already uploaded and verified in this run
        for item in self._find(sha256):  # identical bytes upload once
            if self._matches(item, data):
                self._links[sha256] = item["webViewLink"]
                return item["webViewLink"]
        from googleapiclient.http import MediaIoBaseUpload
        big = len(data) > self.RESUMABLE_BYTES
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype="application/octet-stream", resumable=big,
                                  **({"chunksize": self.CHUNK_BYTES} if big else {}))
        request = self.files.create(
            body={"name": self.drive_name(name, sha256), "parents": [self.folder_id],
                  "appProperties": {"sha256": sha256}},
            media_body=media, fields=FIELDS)
        created = self._upload_chunks(request) if big else self._call(request)
        if not self._matches(created, data):
            if ID.fullmatch(str(created.get("id", ""))):
                try:
                    self._call(self.files.delete(fileId=created["id"]))  # remove only our own bad upload
                except DriveError:
                    pass
            raise ValueError("Google Drive's copy failed verification (size or MD5 mismatch).")
        self._links[sha256] = created["webViewLink"]
        return created["webViewLink"]
