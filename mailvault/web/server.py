"""Loopback-only dashboard service for MailVault."""

import argparse
from errno import ENOSPC
from hmac import compare_digest
from pathlib import Path
from secrets import token_urlsafe
import re
import os
import socket
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError
from starlette.background import BackgroundTask
from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, model_validator

from mailvault import tools
from mailvault.accounts import AccountError, Accounts, _holds_data, _overlaps, clean_folder
from mailvault.auth import connection_state, disconnect
from mailvault.cli import connect
from mailvault.gmail import attachments as browser
from mailvault.gmail.mime import clean_name_pattern
from mailvault.gmail.operations import Refused, network_errors, parse
from mailvault.gmail.rules import ProtectedMessage
from mailvault.gmail.scan import scan_mailbox
from mailvault.storage import backup
from mailvault.storage.archive import Archive
from mailvault.storage.drive import DriveError, connect_drive, drive_state, token_path
from mailvault.storage.index import ArchiveIndex, attachment_bytes, attachment_parts, describe_attachments
from mailvault.storage.journal import Journal
from mailvault.web.session import COOKIE, InstanceLockError, LockSet, SecurityLog, SessionGuard


def code_stamp() -> float:
    """Newest modification time of MailVault's own Python files."""
    return max(path.stat().st_mtime for path in Path(__file__).resolve().parents[1].rglob("*.py"))


STARTED_WITH = code_stamp()


MSG_RECONNECT = ("Your Google sign-in expired or was revoked. Open Settings and reconnect your Gmail account. "
                 "Nothing further was changed; anything already started is safe to resume afterwards.")
MSG_OFFLINE = ("MailVault cannot reach Google (offline or timed out). Check your internet connection and try again. "
               "Anything already started stays pending and is safe to resume.")


MAX_BODY = 1_048_576
MAX_QUERY = 8192
CSP = ("default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
SECURITY_HEADERS = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                    "Content-Security-Policy": CSP, "X-Frame-Options": "DENY",
                    "Cross-Origin-Resource-Policy": "same-origin"}


def request_limit_problem(content_length, transfer_encoding, query_length):
    """HTTP status for a request that is too big or has an unbounded body (chunked), else None."""
    if transfer_encoding:
        return 411  # bodies must declare a length so the size cap cannot be bypassed
    if not (content_length or "0").isdigit() or int(content_length or "0") > MAX_BODY:
        return 413
    if query_length > MAX_QUERY:
        return 414
    return None


class Mutation(BaseModel):
    apply: bool = False


# Case-insensitive glob (*.mov) or substring, at most 100 characters; blank means no filter.
NamePattern = Annotated[str | None, AfterValidator(clean_name_pattern)]


def _clean_link_folder(value):
    if value is None or not str(value).strip():
        return None
    try:
        return str(clean_folder(str(value), "Link folder"))
    except AccountError as error:
        raise ValueError(str(error)) from None


LinkFolder = Annotated[str | None, AfterValidator(_clean_link_folder)]
StoredNamePattern = Annotated[str, AfterValidator(lambda value: clean_name_pattern(value) or "")]


def filter_extra(request):
    """Optional optimize() arguments carried by a request model."""
    extra = {}
    if getattr(request, "name_pattern", None):
        extra["name_pattern"] = request.name_pattern
    if getattr(request, "label", False):
        extra["label"] = True
    return extra


class Optimize(Mutation):
    parts: list[list[Annotated[int, Field(ge=0)]]] | None = None
    min_bytes: Annotated[int, Field(ge=0)] = 0
    note: bool = False
    links: bool = False
    store: Literal["local", "drive"] = "local"
    name_pattern: NamePattern = None
    label: bool = False


class Batch(Mutation):
    query: str = ""
    limit: Annotated[int, Field(ge=1, le=100)] = 25
    min_bytes: Annotated[int, Field(ge=0)] = 0
    note: bool = False
    links: bool = False
    store: Literal["local", "drive"] = "local"
    ids: list[Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]] | None = None
    name_pattern: NamePattern = None
    label: bool = False


Kind = Literal["images", "documents", "spreadsheets", "archives", "video", "audio", "other"]


class CleanupPlan(BaseModel):
    folder: LinkFolder = None  # a folder chosen for local links (default: inside the account's own folder)
    limit: Annotated[int, Field(ge=1, le=500)] = 200
    min_bytes: Annotated[int, Field(ge=0)] = 0
    note: bool = True
    links: bool = False
    store: Literal["local", "drive"] = "local"
    kinds: Annotated[list[Kind], Field(max_length=7)] | None = None
    older_than_days: Annotated[int, Field(ge=0, le=36500)] = 0
    preset: Annotated[str, Field(min_length=1, max_length=60)] | None = None
    name_pattern: NamePattern = None
    label: bool = False


class PresetFilters(BaseModel):
    model_config = {"extra": "forbid"}
    q: Annotated[str, Field(max_length=300)] = ""
    types: Annotated[list[Kind], Field(max_length=7)] = Field(default_factory=list)
    min_bytes: Annotated[int, Field(ge=0, le=2**40)] = 0
    older_than_days: Annotated[int, Field(ge=0, le=36500)] = 0
    sender: Annotated[str, Field(max_length=200)] = ""
    label: Annotated[str, Field(max_length=100)] = ""
    name_pattern: StoredNamePattern = ""


class Preset(BaseModel):
    model_config = {"extra": "forbid"}
    name: Annotated[str, Field(min_length=1, max_length=60, pattern=r"^[^\x00-\x1f\x7f]+$")]
    filters: PresetFilters


class PresetSet(BaseModel):
    model_config = {"extra": "forbid"}
    presets: Annotated[list[Preset], Field(max_length=browser.MAX_PRESETS)]

    @model_validator(mode="after")
    def unique_names(self):
        names = [item.name.strip().casefold() for item in self.presets]
        if len(set(names)) != len(names) or "" in names:
            raise ValueError("Preset names must be unique and not blank.")
        return self


def _dotted_part(value):
    """The attachment list reports a part as "1.2"; accept that as well as [1, 2]."""
    if isinstance(value, str):
        if not value or not re.fullmatch(browser.PART_PATTERN, value):
            raise ValueError("Invalid attachment part.")
        return [int(piece) for piece in value.split(".")]
    return value


class RemoveItem(BaseModel):
    message_id: Annotated[str, Field(pattern=browser.ID_PATTERN)]
    parts: Annotated[list[Annotated[list[Annotated[int, Field(ge=0, le=9999)]], Field(min_length=1, max_length=16),
                                    BeforeValidator(_dotted_part)]],
                     Field(min_length=1, max_length=200)]
    planned_bytes: Annotated[int, Field(ge=0)] | None = None


class RemoveAttachments(BaseModel):
    folder: LinkFolder = None
    items: Annotated[list[RemoveItem], Field(min_length=1, max_length=25)]
    store: Literal["none", "local", "drive"] = "none"
    note: bool = False
    name_pattern: NamePattern = None
    label: bool = False

    @model_validator(mode="after")
    def unique_messages(self):
        ids = [item.message_id for item in self.items]
        if len(set(ids)) != len(ids):
            raise ValueError("List each message once.")
        return self


class DownloadAttachments(BaseModel):
    """Same selection as RemoveAttachments, nothing else: downloading changes nothing in Gmail."""
    items: Annotated[list[RemoveItem], Field(min_length=1, max_length=browser.MAX_DOWNLOAD_MESSAGES)]

    @model_validator(mode="after")
    def unique_messages(self):
        ids = [item.message_id for item in self.items]
        if len(set(ids)) != len(ids):
            raise ValueError("List each message once.")
        return self


class CleanupItem(BaseModel):
    id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]
    note: bool = False
    planned_bytes: Annotated[int, Field(ge=0)] | None = None


class CleanupRun(BaseModel):
    folder: LinkFolder = None
    items: list[CleanupItem] = Field(min_length=1, max_length=10)
    min_bytes: Annotated[int, Field(ge=0)] = 0
    links: bool = False
    store: Literal["local", "drive"] = "local"
    kinds: Annotated[list[Kind], Field(max_length=7)] | None = None
    name_pattern: NamePattern = None
    label: bool = False


class ThreadBatch(Batch):
    thread_id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]


class NewAccount(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    folder: str | None = Field(default=None, max_length=500)
    archive: str | None = Field(default=None, max_length=500)


class Folder(BaseModel):
    directory: str = Field(min_length=1, max_length=500)
    encrypt: bool = False


class UndoAll(Mutation):
    confirm_count: Annotated[int, Field(ge=0)] | None = None  # must equal the number of operations to undo


class Restore(Mutation):
    original_id: str


class Reinsert(Mutation):
    original_id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]


class Exclusions(BaseModel):
    senders: list[str] = Field(default_factory=list, max_length=250)
    domains: list[str] = Field(default_factory=list, max_length=250)
    subjects: list[str] = Field(default_factory=list, max_length=250)
    labels: list[str] = Field(default_factory=list, max_length=250)


def downloadable(content, name, media_type="application/octet-stream"):
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe=""),
    })


def link_mode(request):
    """False (no links), True (local folder) or "drive"."""
    if not request.links:
        return False
    if request.store == "drive":
        return "drive"
    return getattr(request, "folder", None) or True


def create_app(args, *, connector=connect, session_token=None, accounts=None, drive_connector=connect_drive):
    archive = Archive(args.archive or args.state / "archive", args.account)
    journal = Journal(args.state / "operations.sqlite3")
    index = ArchiveIndex(args.state / "archive-index.sqlite3", archive)
    token_file = args.state / f"token-{archive.directory.name}.dpapi"
    fixed_token = session_token if isinstance(session_token, str) else token_urlsafe(32)
    get_token = session_token if callable(session_token) else (lambda: fixed_token)
    max_days = getattr(args, "max_connection_days", 30)
    drive_token = token_path(args.state, archive.directory.name)
    cancel_cleanup = threading.Event()  # set by /api/cleanup/cancel, checked between messages
    run_lock = threading.Lock()  # one mailbox-changing run at a time (second tab, double click)
    ops_cache, ops_lock = {"ops": None, "at": 0.0}, threading.Lock()
    jobs = set()  # one cancel Event per running read-only job, so a cancel never leaks into a later job
    scan_state = {"active": 0, "kind": "", "done": 0, "total": 0, "started": 0.0, "label": ""}
    scan_guard = threading.Lock()
    for stale in args.state.glob("download-*.zip"):  # spool files left by a crash
        try:
            stale.unlink()
        except OSError:
            pass

    @contextmanager
    def scanning(kind):
        """Marks a read-only job (listing, plan, download) as running so progress and cancel can see it."""
        stop = threading.Event()
        with scan_guard:
            jobs.add(stop)
            scan_state.update(active=scan_state["active"] + 1, kind=kind, done=0, total=0, label="", started=time.monotonic())
        try:
            yield stop
        finally:
            with scan_guard:
                jobs.discard(stop)
                scan_state["active"] -= 1

    def tick(done, total, label=None):
        scan_state["done"], scan_state["total"] = done, total
        if label is not None:
            scan_state["label"] = label

    @contextmanager
    def exclusive_run():
        if not run_lock.acquire(blocking=False):
            raise HTTPException(409, "Another MailVault run is already in progress (maybe in another tab or a "
                                     "double click). Wait for it to finish, then try again. Nothing was started.")
        try:
            yield
        finally:
            run_lock.release()

    def connection():
        return connection_state(token_file, max_days)
    origin = f"http://127.0.0.1:{args.port}"
    dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    app = FastAPI(title="MailVault", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def isolate_local_requests(request: Request, call_next):
        if request.headers.getlist("host") != [origin.removeprefix("http://")]:
            return Response(status_code=403)
        if request.headers.getlist("origin") not in ([], [origin]):
            return Response(status_code=403)
        if request.headers.get("sec-fetch-site", "same-origin") not in {"same-origin", "none"}:
            return Response(status_code=403)
        problem = request_limit_problem(request.headers.get("content-length"), request.headers.get("transfer-encoding"),
                                        len(request.url.query))
        if problem:
            return Response(status_code=problem)
        if request.url.path.startswith("/api/") and request.url.path != "/api/session":
            try:
                authorized = compare_digest(request.headers.get("x-mailvault-session", ""), get_token())
            except TypeError:
                authorized = False
            if not authorized:
                return Response(status_code=403)
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.update(SECURITY_HEADERS)
        return response

    @app.exception_handler(RecursionError)
    async def too_deep(request, error):
        return JSONResponse({"detail": "The request is nested too deeply."}, status_code=422)

    @app.exception_handler(AccountError)
    async def account_problem(request, error):
        return JSONResponse({"detail": str(error)}, status_code=400)

    @app.exception_handler(Refused)
    async def plain_refusal(request, error):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(ValueError)
    async def invalid_operation(request, error):
        return JSONResponse({"detail": "The request or stored message failed verification."}, status_code=409)

    @app.exception_handler(ProtectedMessage)
    async def protected_mail(request, error):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(OSError)
    async def disk_failure(request, error):
        if error.errno == ENOSPC:
            return JSONResponse({"detail": "Insufficient free space for a verified backup."}, status_code=507)
        return JSONResponse({"detail": "A local file could not be read or written. Check that the backup folder and "
                                       "its drive are available and not full, then try again. Anything already "
                                       "started stays pending and safe to resume."}, status_code=500)

    @app.exception_handler(FileNotFoundError)
    async def missing_file(request, error):
        return JSONResponse({"detail": "A local backup file is missing (folder moved, renamed or deleted, or its "
                                       "drive is unplugged). Put it back and try again."}, status_code=404)

    for offline in network_errors():
        @app.exception_handler(offline)
        async def offline_problem(request, error):
            return JSONResponse({"detail": MSG_OFFLINE}, status_code=503)

    @app.exception_handler(sqlite3.IntegrityError)
    async def duplicate_operation(request, error):
        return JSONResponse({"detail": "A conflicting operation is already pending."}, status_code=409)

    @app.exception_handler(GoogleAuthError)
    async def gmail_authorization(request, error):
        return JSONResponse({"detail": MSG_RECONNECT}, status_code=409)

    @app.exception_handler(DriveError)
    async def drive_problem(request, error):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(HttpError)
    async def gmail_error(request, error):
        status = error.resp.status
        if status == 401:
            forget_operations()
            return JSONResponse({"detail": MSG_RECONNECT}, status_code=409)
        return JSONResponse({"detail": f"Gmail returned HTTP {status}. Check pending operations before retrying."},
                            status_code=502)

    def operations():
        if code_stamp() > STARTED_WITH:
            raise HTTPException(409, "MailVault was updated while it was running. Close it and open MailVault.bat again.")
        if connection() != "connected":
            raise HTTPException(409, f"{archive.account} is not connected to Gmail. Connect it in Settings first "
                                f"(a saved connection expires after {max_days:g} days). Nothing was changed.")
        with ops_lock:  # one Gmail client for a few minutes: no repeat sign-in check, profile call or token refresh per request
            if ops_cache["ops"] is None or time.monotonic() - ops_cache["at"] > 600:
                ops_cache.update(ops=connector(args, archive, journal), at=time.monotonic())
            return ops_cache["ops"]

    def forget_operations():
        with ops_lock:
            ops_cache["ops"] = None

    def drive_ready():
        """Operations for relinking: Google Drive must be connected (nothing is touched otherwise)."""
        if drive_state(drive_token) != "connected":
            raise HTTPException(409, "Connect Google Drive in Settings first (Settings, Google Drive, Connect).")
        return operations()

    def drive_operations(request):
        """Operations for a request; refuses Drive link mode until Drive is connected (nothing is touched)."""
        if request.links and request.store == "drive" and drive_state(drive_token) != "connected":
            raise HTTPException(409, "Connect Google Drive in Settings first (or choose Local folder).")
        folder = getattr(request, "folder", None)
        if folder and any(_overlaps(Path(folder), Path(own)) for own in (archive.directory, args.state)):
            raise HTTPException(422, "The link folder cannot be inside MailVault's own data folders. Choose another folder.")
        return operations()

    @app.get("/api/session")
    def session():
        return {"token": get_token(), "account": archive.account, "connection_saved": connection() == "connected",
                "connection_state": connection(), "max_connection_days": max_days,
                "restart_needed": code_stamp() > STARTED_WITH,
                "drive_state": drive_state(drive_token), "drive_connected": drive_state(drive_token) == "connected"}

    if accounts is not None:
        def token_for(entry):
            return Path(entry["state"]) / f"token-{Archive(Path(entry['archive']), entry['email']).directory.name}.dpapi"

        def forget_unused():
            """An address that was only typed (never signed in, no backups, no history) is not kept for long."""
            for entry in accounts.list():
                if entry["email"] == archive.account:
                    continue
                state = Path(entry["state"])
                try:
                    age = time.time() - state.stat().st_ctime
                except OSError:
                    continue
                if (age > 900 and connection_state(token_for(entry), max_days) != "connected"
                        and not _holds_data(state, Path(entry["archive"]))):
                    try:
                        accounts.remove(entry["email"])
                    except AccountError:
                        pass

        @app.get("/api/accounts")
        def list_accounts():
            forget_unused()
            rows = []
            for entry in accounts.list():
                state = connection_state(token_for(entry), max_days)
                rows.append({**entry, "connected": state == "connected", "connection": state})
            return rows

        class AccountRef(BaseModel):
            email: str = Field(min_length=3, max_length=254)

        @app.post("/api/accounts/remove")
        def remove_account(request: AccountRef):
            """Sign out of Google and forget this account. Backups are never deleted: if the account has any, its
            folder stays where it is and is reported."""
            try:
                entry = accounts.get(request.email)
            except (KeyError, AccountError):
                raise HTTPException(404, "That account is not in the list.") from None
            row = {"email": request.email, "state": str(entry.state), "archive": str(entry.archive)}
            for token in (token_for(row), token_path(Path(entry.state), Archive(Path(entry.archive), request.email).directory.name)):
                try:
                    disconnect(token)
                except Exception:  # signing out is best effort; the local token file is always removed
                    pass
            try:
                result = accounts.remove(request.email)
            except AccountError as error:
                raise HTTPException(409, str(error)) from None
            if request.email.casefold() == archive.account.casefold():
                forget_operations()
            return result

        @app.post("/api/accounts")
        def add_account(request: NewAccount):
            return accounts.add(request.email, request.folder, request.archive)

    @app.post("/api/disconnect")
    def disconnect_account():
        forget_operations()
        return disconnect(token_file, also_forget=[drive_token])  # revoking ends the Drive sign-in too

    @app.post("/api/connect")
    def authorize_account():
        connector(args, archive, journal)
        return {"connected": True}

    @app.post("/api/drive/connect")
    def drive_connect_account():
        # Separate consent for the drive.file scope only; the Gmail connection is not touched.
        drive_connector(args.credentials, archive.account, drive_token)
        return {"drive_connected": True}

    @app.post("/api/drive/disconnect")
    def drive_disconnect_account():
        from mailvault.auth import forget
        return forget(drive_token)  # revoking would also end the Gmail connection (same Google grant)

    @app.get("/api/rules")
    def exclusions():
        return journal.rules(archive.account)

    @app.post("/api/rules")
    def save_exclusions(request: Exclusions):
        try:
            return journal.set_rules(archive.account, request.model_dump())
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.get("/api/scan")
    def scan(query: str = "", limit: Annotated[int, Query(ge=1, le=500)] = 100):
        return scan_mailbox(operations().messages, query=query, limit=limit,
                            archive_path=archive.directory)

    @app.get("/api/storage")
    def storage():
        return tools.storage_report(operations(), journal, archive.account)

    @app.get("/api/permissions")
    def permissions():
        gmail = connection() == "connected"
        drive = drive_state(drive_token) == "connected"
        stays = ("Your mail, the archive of removed attachments and the operation log stay on this PC. "
                 "MailVault talks only to Google (Gmail, and Drive if you connected it), never to any other service.")
        granted = []
        if gmail:
            granted.append({
                "scope": "https://www.googleapis.com/auth/gmail.modify", "service": "Gmail", "name": "Gmail: read and change mail",
                "allows": ["Read your messages and attachments so they can be backed up and shrunk.",
                           "Add a replacement copy of a message and change labels.",
                           "Move messages to Trash and bring them back from Trash."],
                "does_not_allow": ["Permanently delete mail (so Trash must be emptied by you).",
                                   "Send mail or change your Gmail settings.",
                                   "Touch any Google service other than Gmail."]})
        if drive:
            granted.append({
                "scope": "https://www.googleapis.com/auth/drive.file", "service": "Google Drive",
                "name": "Google Drive: only files MailVault creates",
                "allows": ["Create files and a folder for the attachments you choose to keep in Drive.",
                           "Read and change only those files."],
                "does_not_allow": ["See or change any other file in your Drive."]})
        return {"account": archive.account, "gmail_connected": gmail, "drive_connected": drive,
                "scopes": granted, "data_stays_on_this_pc": stays}

    @app.get("/api/archive")
    def archive_search(sender: str = "", subject: str = "", date: str = "", attachment: str = "",
                       status: bool = False, limit: Annotated[int, Query(ge=1, le=500)] = 100,
                       offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0):
        index.sync()  # picks up originals archived by removals since the last look
        rows = index.search(sender=sender, subject=subject, date=date, attachment=attachment)
        rows = rows[offset:offset + limit]  # status below asks Gmail about each row, so only the shown page is checked
        if status:  # restorable (stripped copy in Gmail) vs needs_reinsert (nothing left in Gmail)
            found = tools.restore_status(operations(), journal, archive.account, [row["message_id"] for row in rows])
            rows = [row | {"restore_status": found[row["message_id"]]["status"],
                           "replacement_id": found[row["message_id"]]["replacement_id"]} for row in rows]
        return rows

    @app.post("/api/archive/rebuild")
    def archive_rebuild():
        return index.rebuild()

    @app.get("/api/archive/{message_id}")
    def archive_message(message_id: str):
        raw, manifest = archive.read(message_id)
        message = parse(raw)
        body = message.get_body(preferencelist=("plain",))
        return {"subject": str(message["Subject"] or ""), "sender": str(message["From"] or ""),
                "text": body.get_content() if body else "", "sha256": manifest["sha256"],
                "attachments": describe_attachments(message)}

    @app.get("/api/archive/{message_id}/eml")
    def archive_eml(message_id: str):
        raw, _ = archive.read(message_id)
        return downloadable(raw, message_id + ".eml", "message/rfc822")

    @app.get("/api/archive/{message_id}/attachment/{part_path}")
    def archive_attachment(message_id: str, part_path: str):
        raw, _ = archive.read(message_id)
        parts = {".".join(map(str, path)): part for path, part in attachment_parts(parse(raw))}
        part = parts.get(part_path)
        if part is None:
            raise HTTPException(404, "Attachment was not found.")
        return downloadable(attachment_bytes(part), part.get_filename() or "attachment.bin")

    @app.get("/api/operations")
    def history(pending: bool = False):
        return journal.history(archive.account, pending=pending)

    @app.post("/api/operations/{operation_id}/resume")
    def resume(operation_id: str, request: Mutation):
        if not request.apply:
            return journal.get(operation_id, archive.account)
        with exclusive_run():
            return operations().run(operation_id)

    @app.post("/api/operations/{operation_id}/undo")
    def undo(operation_id: str, request: Mutation):
        with exclusive_run() if request.apply else nullcontext():
            return operations().undo(operation_id, apply=request.apply)

    @app.post("/api/messages/{message_id}/optimize")
    def optimize(message_id: str, request: Optimize):
        selected = None if request.parts is None else {tuple(path) for path in request.parts}
        with exclusive_run() if request.apply else nullcontext():
            return drive_operations(request).optimize(message_id, selected, apply=request.apply,
                                                      min_bytes=request.min_bytes, note=request.note,
                                                      links=link_mode(request), **filter_extra(request))

    @app.post("/api/messages/reinsert")
    def reinsert(request: Reinsert):
        with exclusive_run() if request.apply else nullcontext():
            return operations().reinsert(request.original_id, apply=request.apply)

    @app.post("/api/messages/{message_id}/restore")
    def restore(message_id: str, request: Restore):
        with exclusive_run() if request.apply else nullcontext():
            return operations().restore(message_id, request.original_id, apply=request.apply)

    def stored_presets():
        """Stored presets read tolerantly: unknown (newer/removed) fields dropped, missing ones defaulted."""
        clean = []
        for item in journal.presets(archive.account):
            try:
                filters = item.get("filters") if isinstance(item.get("filters"), dict) else {}
                known = {key: value for key, value in filters.items() if key in PresetFilters.model_fields}
                name = Preset(name=item.get("name"), filters=PresetFilters(**known)).name
                clean.append({"name": name, "filters": PresetFilters(**known).model_dump()})
            except (ValueError, TypeError):
                continue  # an unreadable preset is skipped, not fatal
        return clean

    @app.get("/api/presets")
    def get_presets():
        return {"presets": stored_presets(), "max": browser.MAX_PRESETS}

    @app.put("/api/presets")
    def put_presets(request: PresetSet):
        return {"presets": journal.set_presets(archive.account, [
            {"name": item.name.strip(), "filters": item.filters.model_dump()} for item in request.presets]),
            "max": browser.MAX_PRESETS}

    @app.post("/api/cleanup/plan")
    def cleanup_preview(request: CleanupPlan):
        if not run_lock.locked():
            cancel_cleanup.clear()  # a new plan starts a new job
        kinds, days, minimum, extra = request.kinds, request.older_than_days, request.min_bytes, ""
        pattern = request.name_pattern
        if request.preset is not None:
            wanted = request.preset.strip().casefold()
            found = next((item for item in stored_presets() if item["name"].casefold() == wanted), None)
            if found is None:
                raise HTTPException(404, "That cleanup preset does not exist.")
            filters = found["filters"]
            kinds, days, minimum = filters.get("types") or None, filters.get("older_than_days", 0), filters.get("min_bytes", 0)
            extra = " ".join(part for part in (filters.get("q", "").strip(), browser.preset_query(filters)) if part)
            pattern = filters.get("name_pattern") or pattern
        ops = drive_operations(request)
        with scanning("plan") as stop:
            return tools.cleanup_plan(ops, request.limit, minimum, request.note,
                                      kinds, days, link_mode(request), extra_query=extra, name_pattern=pattern,
                                      label=request.label, progress=tick, should_stop=stop.is_set)

    @app.post("/api/cleanup/cancel")
    def cleanup_cancel():
        running = run_lock.locked()
        if running:  # with nothing running there is nothing to cancel, and a stale flag would stop the next run
            cancel_cleanup.set()
        with scan_guard:
            scanning_now = scan_state["active"] > 0
            if scanning_now:  # a listing, plan or download stops cleanly and keeps what it has
                for job in jobs:
                    job.set()
        return {"cancelled": running or scanning_now}

    @app.get("/api/progress")
    def progress():
        """Lightweight counter for the running listing, plan or download (polled by the dashboard)."""
        with scan_guard:
            active = scan_state["active"] > 0
            return {"active": active, "kind": scan_state["kind"] if active else "", "done": scan_state["done"],
                    "total": scan_state["total"], "label": scan_state["label"] if active else "", "cancelling": active and any(job.is_set() for job in jobs),
                    "elapsed": round(time.monotonic() - scan_state["started"], 1) if active else 0}

    @app.get("/api/attachments")
    def attachment_list(
            q: Annotated[str, Query(max_length=500)] = "",
            types: Annotated[list[str], Query(max_length=20)] = (),
            min_bytes: Annotated[int, Query(ge=0, le=2**40)] = 0,
            older_than_days: Annotated[int, Query(ge=0, le=36500)] = 0,
            sender: Annotated[str, Query(max_length=200)] = "",
            label: Annotated[str, Query(max_length=100)] = "",
            sort: Literal["size", "date", "name", "type", "sender"] = "size",
            direction: Literal["asc", "desc"] = "desc",
            limit: Annotated[int, Query(ge=1, le=500)] = 100,
            cursor: Annotated[str, Query(max_length=3000)] = "",
            include_trash: bool = False,
            name_pattern: Annotated[str, Query(max_length=100)] = ""):
        kinds = [item.strip() for value in types for item in value.split(",") if item.strip()]
        if not set(kinds) <= set(Kind.__args__):
            raise HTTPException(422, "Unknown attachment type category.")
        messages = operations().messages
        try:
            with scanning("list") as stop:
                return browser.list_attachments(
                    messages, journal.rules(archive.account), q=q, types=kinds or None,
                    min_bytes=min_bytes, older_than_days=older_than_days, sender=sender, label=label, sort=sort,
                    direction=direction, limit=limit, cursor=cursor or None, include_trash=include_trash,
                    name_pattern=name_pattern or None, progress=tick, should_stop=stop.is_set)
        except ValueError as error:
            if "cursor" in str(error):
                raise HTTPException(422, str(error)) from None
            raise

    @app.get("/api/attachments/thumbnail")
    def attachment_thumbnail(message_id: Annotated[str, Query(pattern=browser.ID_PATTERN)],
                             part: Annotated[str, Query(pattern=browser.PART_PATTERN, max_length=80)]):
        ops = operations()
        result = browser.thumbnail(ops.gmail, ops.messages, message_id, part)
        if result is None:
            raise HTTPException(404, "No thumbnail for this attachment.")
        data, content_type = result
        return Response(data, media_type=content_type, headers={
            "Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": "inline; filename=thumbnail"})

    def remove_request(request: RemoveAttachments, apply):
        ops = drive_operations(SimpleNamespace(links=request.store != "none", store=request.store))
        links = False if request.store == "none" else ("drive" if request.store == "drive" else (request.folder or True))
        with exclusive_run() if apply else nullcontext():
            return browser.remove_attachments(ops, [item.model_dump() for item in request.items],
                                              links=links, note=request.note, apply=apply,
                                              name_pattern=request.name_pattern, label=request.label)

    @app.post("/api/attachments/remove/preview")
    def attachment_remove_preview(request: RemoveAttachments):
        return remove_request(request, False)

    @app.post("/api/attachments/remove")
    def attachment_remove(request: RemoveAttachments):
        return remove_request(request, True)

    @app.post("/api/attachments/download")
    def attachment_download(request: DownloadAttachments):
        """Read-only: a ZIP of the chosen attachments. Protected mail is allowed; Gmail is not changed."""
        ops = operations()
        items = [item.model_dump(exclude={"planned_bytes"}) for item in request.items]
        with scanning("download") as stop:
            try:
                path, _, size = browser.build_download_zip(
                    ops.gmail, ops.messages, items, args.state, should_stop=stop.is_set, progress=tick)
            except browser.DownloadError as error:
                raise HTTPException(error.status, str(error)) from None
        path = Path(path)

        def stream():
            try:
                with path.open("rb") as handle:
                    while chunk := handle.read(1024 * 256):
                        yield chunk
            finally:
                path.unlink(missing_ok=True)

        try:
            return StreamingResponse(stream(), media_type="application/zip", background=BackgroundTask(
                lambda: path.unlink(missing_ok=True)), headers={
                "Content-Length": str(path.stat().st_size), "X-Content-Type-Options": "nosniff",
                "Content-Disposition": "attachment; filename=\"mailvault-attachments.zip\""})
        except BaseException:  # the spool file must not outlive a response that could not be built
            path.unlink(missing_ok=True)
            raise

    class BackupRequest(BaseModel):
        folder: str = Field(min_length=1, max_length=500)
        kinds: Annotated[list[Kind], Field(max_length=7)] | None = None
        zip: bool = True
        older_than_days: Annotated[int, Field(ge=0, le=36500)] = 0
        min_bytes: Annotated[int, Field(ge=0)] = 0

    @app.post("/api/backup/attachments")
    def backup_attachments_endpoint(request: BackupRequest):
        """Read-only: save every matching attachment to a folder on this PC, as ZIP files or plain folders."""
        ops = operations()
        try:
            folder = backup.destination(request.folder, "Backup folder", [archive.directory, args.state])
            with scanning("backup") as stop:
                return backup.backup_attachments(
                    ops.gmail, ops.messages, journal.rules(archive.account), args.state, folder,
                    kinds=request.kinds, older_than_days=request.older_than_days, min_bytes=request.min_bytes,
                    zipped=request.zip, should_stop=stop.is_set, progress=tick)
        except backup.BackupError as error:
            raise HTTPException(error.status, str(error)) from None

    class PickRequest(BaseModel):
        title: Annotated[str, Field(max_length=100)] = "Choose a folder"

    @app.post("/api/pick-folder")
    def pick_folder_endpoint(request: PickRequest):
        """Opens Windows' folder dialog on this PC (the dashboard only runs locally) and returns the chosen path."""
        try:
            return {"folder": backup.pick_folder(request.title)}
        except backup.BackupError as error:
            raise HTTPException(error.status, str(error)) from None

    @app.post("/api/pick-files")
    def pick_files_endpoint(request: PickRequest):
        """Opens Windows' file dialog (several files) on this PC and returns the chosen paths."""
        try:
            return {"files": backup.pick_files(request.title)}
        except backup.BackupError as error:
            raise HTTPException(error.status, str(error)) from None

    class RelinkScan(Mutation):
        copy_ids: list[Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]] | None = Field(default=None, max_length=5000)
        full: bool = False  # search every message again instead of using Gmail's "MailVault/Drive links" label

    @app.post("/api/relink/scan")
    def relink_scan(request: RelinkScan | None = None):
        """Read-only: which Drive links in MailVault's emails still work (all emails, or just the given ones)."""
        with scanning("relink") as stop:
            ids = request.copy_ids if request else None
            return {"emails": drive_ready().relink_scan(progress=tick, should_stop=stop.is_set, copy_ids=ids,
                                                      full=bool(request and request.full))}

    class RelinkRequest(Mutation):
        files: list[Annotated[str, Field(min_length=3, max_length=1000)]] = Field(min_length=1, max_length=5000)
        copy_ids: list[Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]] | None = Field(default=None, max_length=5000)

    @app.post("/api/relink/fix")
    def relink_fix(request: RelinkRequest):
        """Preview (apply=false) or fix broken Drive links using files picked on this PC (downloaded from Drive)."""
        from mailvault.gmail.relink import collect
        ops = drive_ready()
        with exclusive_run() if request.apply else nullcontext(), scanning("relink") as stop:
            tick(0, 0, "Reading the files you chose")
            files = collect(request.files)
            wanted = request.copy_ids or [email["copy_id"] for email in ops.relink_scan(progress=tick, should_stop=stop.is_set)
                                          if any(link["status"] != "ok" for link in email["links"])]
            results = []
            for number, copy_id in enumerate(wanted):
                tick(number, len(wanted), "Rebuilding links" if request.apply else "Preparing the preview")
                if stop.is_set():
                    break
                try:
                    results.append(ops.relink(copy_id, files, apply=request.apply))
                except (Refused, DriveError) as error:
                    results.append({"copy_id": copy_id, "error": str(error)})
                except (ValueError, HttpError) as error:
                    results.append({"copy_id": copy_id, "error": "Gmail or Drive did not confirm a step; this email "
                                    "was left as it was (or is safe to retry)." if not isinstance(error, HttpError)
                                    else f"Google returned HTTP {error.resp.status}; try again later."})
            return {"files": len(files), "results": results, "cancelled": stop.is_set()}

    class ExportRequest(BaseModel):
        folder: str = Field(min_length=1, max_length=500)

    @app.post("/api/open-folder")
    def open_folder(request: ExportRequest):
        """Shows a folder in Windows Explorer. Only existing folders are opened, never files."""
        try:
            path = clean_folder(request.folder, "Folder")
        except AccountError as error:
            raise HTTPException(422, str(error)) from None
        if not path.is_dir():
            raise HTTPException(404, "That folder does not exist.")
        if sys.platform != "win32":
            raise HTTPException(501, "Opening folders is only available on Windows.")
        os.startfile(path)  # noqa: S606 - a validated directory, opened in Explorer
        return {"opened": str(path)}

    @app.post("/api/archive/{message_id}/export")
    def archive_export(message_id: str, request: ExportRequest):
        """Save one archived original (the .eml and its attachments) into a folder you choose."""
        try:
            folder = backup.destination(request.folder, "Folder", [archive.directory, args.state])
            return backup.export_archived(archive, message_id, folder)
        except backup.BackupError as error:
            raise HTTPException(error.status, str(error)) from None

    @app.get("/api/report.csv")
    def report():
        text = browser.report_csv(journal, archive, archive.account)
        return Response(text.encode("utf-8-sig"), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": 'attachment; filename="mailvault-report.csv"'})

    @app.post("/api/cleanup/run")
    def cleanup_run(request: CleanupRun):
        # Every message is re-checked (account, protection rules, eligibility) inside optimize().
        ops = drive_operations(request)
        with exclusive_run():
            cancel_cleanup.clear()
            results = tools.batch_apply(
                ops, [item.id for item in request.items], request.min_bytes, False,
                {item.id: item.note for item in request.items}, request.kinds,
                {item.id: item.planned_bytes for item in request.items if item.planned_bytes is not None},
                link_mode(request), request.name_pattern, request.label, should_stop=cancel_cleanup.is_set)
            stopped = cancel_cleanup.is_set()
            cancel_cleanup.clear()  # never leaks into the next run
        return {"results": results, "cancelled": stopped}

    @app.post("/api/tools/batch")
    def tool_batch(request: Batch):
        ops = drive_operations(request)
        plan = tools.batch_plan(ops, request.query, request.limit, request.min_bytes, request.note, None,
                                link_mode(request), request.name_pattern, request.label)
        if not request.apply:
            return plan
        allowed = {item["message_id"] for item in plan["candidates"]}
        chosen = [i for i in (request.ids if request.ids is not None else allowed) if i in allowed]
        with exclusive_run():
            return {"plan": plan, "results": tools.batch_apply(
                ops, chosen, request.min_bytes, request.note, links=link_mode(request),
                name_pattern=request.name_pattern, label=request.label)}

    @app.post("/api/tools/thread")
    def tool_thread(request: ThreadBatch):
        ops = drive_operations(request)
        ids = tools.thread_message_ids(ops, request.thread_id)
        plan = tools.batch_plan_ids(ops, ids, request.min_bytes, request.note, None, link_mode(request),
                                    request.name_pattern, request.label)
        if not request.apply:
            return plan
        chosen = [item["message_id"] for item in plan["candidates"]]
        with exclusive_run():
            return {"plan": plan, "results": tools.batch_apply(
                ops, chosen, request.min_bytes, request.note, links=link_mode(request),
                name_pattern=request.name_pattern, label=request.label)}

    @app.get("/api/tools/verify-all")
    def tool_verify_all():
        return tools.verify_all(archive)

    @app.get("/api/tools/duplicates")
    def tool_duplicates():
        return tools.find_duplicates(archive)

    @app.get("/api/tools/audit")
    def tool_audit():
        return tools.audit(journal, archive.account)

    @app.get("/api/tools/trash-report")
    def tool_trash_report():
        return tools.trash_report(operations(), journal, archive.account)

    @app.post("/api/tools/undo-all")
    def tool_undo_all(request: UndoAll):
        ops = operations()
        if request.apply:
            count = sum(1 for item in journal.history(archive.account) if item["state"] == "complete")
            if request.confirm_count != count:
                raise HTTPException(409, f"Undo all would reverse {count} operation(s) in {archive.account}. "
                                         "Run 'Check undo all' first and confirm that exact number. Nothing was changed.")
            with exclusive_run():
                return tools.undo_all(ops, journal, archive.account, apply=True)
        return tools.undo_all(ops, journal, archive.account, apply=False)

    @app.post("/api/tools/bundle/export")
    def bundle_export(request: Folder):
        return tools.export_bundle(archive, args.state, clean_folder(request.directory, "Bundle folder"),
                                   encrypt=request.encrypt)

    @app.post("/api/tools/bundle/verify")
    def bundle_verify(request: Folder):
        return tools.verify_bundle(clean_folder(request.directory, "Bundle folder"))

    @app.post("/api/tools/bundle/import")
    def bundle_import(request: Folder):
        return tools.restore_bundle(clean_folder(request.directory, "Bundle folder"),
                                    args.archive or args.state / "archive", args.state)

    @app.get("/api/tools/schedule-command")
    def tool_schedule(report_dir: str):
        import sys
        report_dir = str(clean_folder(report_dir, "Report folder"))
        return {"command": tools.schedule_command(sys.executable, archive.account, report_dir,
                                                  args.state, args.archive)}

    @app.get("/")
    def dashboard():
        home = dist / "index.html"
        if not home.is_file():
            raise HTTPException(503, "Build the MailVault dashboard frontend first.")
        return FileResponse(home)

    @app.get("/theme-init.js")
    def theme_init():  # a separate file because the page's CSP forbids inline scripts
        script = dist / "theme-init.js"
        if not script.is_file():
            raise HTTPException(404, "Not found.")
        return FileResponse(script, media_type="text/javascript")

    if (dist / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="dashboard-assets")
    return app


def ensure_port_free(port):
    """Exit with a clear message if the port is taken, so the sign-in link is never opened for another program."""
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            sys.exit(f"Port {port} is already in use (is MailVault already running?). "
                     "Close it or choose another port with --port.")


def _json(status, detail, extra_headers=None):
    """Hub-level refusals (bad host, no session, rate limit) carry the same hardening headers as app responses."""
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Content-Security-Policy": CSP,
               "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "Cross-Origin-Resource-Policy": "same-origin"}
    return JSONResponse({"detail": detail}, status_code=status, headers={**headers, **(extra_headers or {})})


def save_sign_in(accounts, email, credentials):
    """Register the address Google reported (if new) and store its encrypted Gmail token. Returns (entry, added)."""
    from mailvault.auth import protect_token

    try:
        accounts.get(email)
        added = False
    except KeyError:
        accounts.add(email)
        added = True
    entry = accounts.get(email)
    token = Path(entry.state) / f"token-{Archive(Path(entry.archive), email).directory.name}.dpapi"
    try:
        encrypted = protect_token(credentials.to_json().encode("utf-8"))
        temporary = token.with_name(token.name + ".new")
        temporary.unlink(missing_ok=True)
        with temporary.open("xb") as file:
            file.write(encrypted)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, token)  # a fresh sign-in replaces an expired or older saved connection
    except Exception:
        if added:
            try:
                accounts.remove(email)
            except AccountError:
                pass
        raise
    return entry, added


def create_lobby(args, accounts, token, signer):
    """Serves the dashboard before any account exists, and the 'Sign in with Google' endpoint for every case."""
    dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    lobby = FastAPI(title="MailVault", docs_url=None, redoc_url=None, openapi_url=None)
    signing = threading.Lock()

    @lobby.middleware("http")
    async def harden(request: Request, call_next):
        if request.url.path.startswith("/api/") and request.url.path != "/api/session":
            try:
                authorized = compare_digest(request.headers.get("x-mailvault-session", ""), token())
            except TypeError:
                authorized = False
            if not authorized:
                return Response(status_code=403)
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.update(SECURITY_HEADERS)
        return response

    @lobby.get("/api/session")
    def session():
        return {"token": token(), "account": None, "no_accounts": True, "connection_saved": False,
                "connection_state": "none", "max_connection_days": getattr(args, "max_connection_days", 30),
                "restart_needed": code_stamp() > STARTED_WITH, "drive_state": "none", "drive_connected": False}

    @lobby.get("/api/accounts")
    def list_accounts():
        return []

    @lobby.post("/api/accounts/google")
    def google():
        from mailvault.auth import SignInError
        if not signing.acquire(blocking=False):
            raise HTTPException(409, "A Google sign-in window is already open. Finish or close it first.")
        try:
            email, credentials = signer(args.credentials)
            entry, added = save_sign_in(accounts, email, credentials)
        except SignInError as error:
            raise HTTPException(400, str(error)) from None
        except AccountError as error:
            raise HTTPException(409, str(error)) from None
        finally:
            signing.release()
        return {"email": email, "added": added, "state": str(entry.state), "archive": str(entry.archive)}

    @lobby.get("/")
    def dashboard():
        home = dist / "index.html"
        if not home.is_file():
            raise HTTPException(503, "Build the MailVault dashboard frontend first.")
        return FileResponse(home)

    @lobby.get("/theme-init.js")
    def theme_init():
        script = dist / "theme-init.js"
        if not script.is_file():
            raise HTTPException(404, "Not found.")
        return FileResponse(script, media_type="text/javascript")

    if (dist / "assets").is_dir():
        lobby.mount("/assets", StaticFiles(directory=dist / "assets"), name="dashboard-assets")
    return lobby


def create_hub(args, accounts, *, connector=connect, guard=None, drive_connector=connect_drive, signer=None,
               locks=None):
    """One isolated app per account, chosen by the X-MailVault-Account request header.

    With a guard, every API call needs a live login session (cookie from the one-time launch
    link) and the matching per-session token; sessions expire when idle or after a maximum time.
    Before any account exists, a small lobby app serves the dashboard and 'Sign in with Google'.
    """
    if signer is None:
        from mailvault.auth import google_sign_in as signer
    fixed = token_urlsafe(32)
    token = guard.current_token if guard else (lambda: fixed)
    apps, apps_lock = {}, threading.Lock()
    host = f"127.0.0.1:{args.port}"
    origin = "http://" + host
    lobby = create_lobby(args, accounts, token, signer)

    def app_for(email):
        with apps_lock:
            if email not in apps:
                entry = accounts.get(email)
                if locks is not None:  # this account's own folder lock, which a CLI run with --state also takes
                    try:
                        locks.hold(Path(entry.state))
                    except InstanceLockError:
                        raise _Reject(_json(409, f"A MailVault command is running for {email} in another window. "
                                                 "Wait for it to finish, then try again.")) from None
                apps[email] = create_app(
                    SimpleNamespace(account=email, state=entry.state, archive=entry.archive,
                                    credentials=args.credentials, port=args.port,
                                    max_connection_days=getattr(args, "max_connection_days", 30)),
                    connector=connector, session_token=token, accounts=accounts,
                    drive_connector=drive_connector)
            return apps[email]

    async def hub(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                else:
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            await send({"type": "websocket.close"})
            return
        started = False

        async def tracked_send(message):
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            response = _route(scope)
            if response is not None:
                await response(scope, receive, send)
                return
            if scope["path"] == "/api/accounts/google" or not accounts.list():
                await lobby(scope, receive, tracked_send)
                return
            email = _account(scope)
            await app_for(email)(scope, receive, tracked_send)
        except _Reject as reject:
            await reject.response(scope, receive, send)
        except Exception:
            if not started:  # a second response after the first would only crash the server's own error path
                await _json(500, "The local service could not handle this request.")(scope, receive, send)

    class _Reject(Exception):
        def __init__(self, response):
            self.response = response

    def _headers(scope):
        found = {}
        for name, value in scope["headers"]:
            found.setdefault(name.decode("latin1"), []).append(value.decode("latin1"))
        return found

    def _cookie(headers):
        for chunk in "; ".join(headers.get("cookie", [])).split(";"):
            name, _, value = chunk.strip().partition("=")
            if name == COOKIE:
                return value
        return ""

    def _route(scope):
        """Security checks that run before any account is chosen. Returns a response or None."""
        headers = _headers(scope)
        path, method = scope["path"], scope["method"]
        if headers.get("host", []) != [host]:
            return Response(status_code=403)
        if headers.get("origin", [origin]) != [origin]:
            return Response(status_code=403)
        if headers.get("sec-fetch-site", ["same-origin"]) not in (["same-origin"], ["none"]):
            return Response(status_code=403)
        problem = request_limit_problem((headers.get("content-length") or [None])[0],
                                        (headers.get("transfer-encoding") or [None])[0],
                                        len(scope.get("query_string", b"")))
        if problem:
            return Response(status_code=problem)
        if guard is None:
            return None
        if path == "/" and b"key=" in scope.get("query_string", b""):
            key = dict(item.partition("=")[::2] for item in scope["query_string"].decode().split("&")).get("key", "")
            if guard.limited():
                return _json(429, "Too many failed attempts. Wait a minute.")
            sid = guard.redeem(key)
            if sid is None:
                return Response(
                    "<!doctype html><meta charset=utf-8><title>MailVault</title><body style='font-family:sans-serif;"
                    "max-width:36em;margin:3em auto'><h1>This sign-in link was already used</h1><p>Each link works once. "
                    "Close this tab, close MailVault, and open MailVault again (Desktop shortcut or MailVault.bat) "
                    "to get a fresh link.</p></body>", status_code=403, media_type="text/html",
                    headers={"Cache-Control": "no-store"})
            # The header token travels in the fragment, which browsers never send to a server. Cookies on
            # 127.0.0.1 are shared with every port, so the cookie alone must never be enough (see /api/session).
            return Response(status_code=303, headers={
                "Location": f"/#session={guard.current_token()}", "Set-Cookie": f"{COOKIE}={sid}; HttpOnly; SameSite=Strict; Path=/; "
                                              f"Max-Age={int(guard.absolute)}", "Cache-Control": "no-store"})
        if not path.startswith("/api/"):
            return None
        if guard.limited():
            return _json(429, "Too many failed attempts. Wait a minute.", {"Retry-After": "60"})
        if not guard.check(_cookie(headers)):
            return _json(401, "MailVault was restarted or the session ended. Close this tab and reopen MailVault (Desktop shortcut or MailVault.bat) to get a new link.")
        if not guard.token_ok(headers.get("x-mailvault-session", [""])[0]):
            # 401 (not 403): the dashboard stops at once on 401, so a tab left open from an earlier session sends
            # one request and locks itself instead of polling until it trips the lockout for the new session.
            return _json(401, "This tab is not signed in. Close it and reopen MailVault (Desktop shortcut or MailVault.bat) to get a new link.")
        if path == "/api/logout" and method == "POST":
            guard.end("logout button")
            return Response(status_code=204, headers={
                "Set-Cookie": f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"})
        return None

    def _account(scope):
        headers = _headers(scope)
        values = headers.get("x-mailvault-account", [])
        if len(values) > 1:
            raise _Reject(_json(400, "Send one account header."))
        path, method = scope["path"], scope["method"]
        if not values and method not in {"GET", "HEAD"} and path not in {"/api/accounts", "/api/logout"}:
            raise _Reject(_json(400, "Choose an account first."))
        try:
            registered = accounts.list()
            email = (values[0] if values else registered[0]["email"]).strip().casefold()
            accounts.get(email)
            return email
        except (KeyError, IndexError, AccountError):
            raise _Reject(_json(404, "Unknown account."))

    return hub


def main():
    import webbrowser

    import uvicorn

    parser = argparse.ArgumentParser(prog="mailvault.web", description=__doc__)
    parser.add_argument("--account", help="Add or select this Gmail address at launch.")
    parser.add_argument("--home", type=Path, help="Folder holding every account's own state and backups.")
    parser.add_argument("--state", type=Path, help="Legacy: explicit state folder for --account.")
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--credentials", type=Path)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--idle-minutes", type=float, default=30, help="Sign out after this much inactivity.")
    parser.add_argument("--max-hours", type=float, default=8, help="Sign out after this long, active or not.")
    parser.add_argument("--max-connection-days", type=float, default=30,
                        help="Remove saved Gmail connections older than this.")
    parser.add_argument("--no-open", action="store_true", help="Print the sign-in link without opening a browser.")
    settings = parser.parse_args()
    home = settings.home or settings.state or Path(".mailvault")
    registry = Accounts(home)
    try:
        if settings.account:
            try:
                registry.get(settings.account)
            except KeyError:
                if settings.state or settings.home is None:
                    state = settings.state or Path(".mailvault")
                    registry.register_existing(settings.account, state, settings.archive or state / "archive")
                else:
                    registry.add(settings.account, None, str(settings.archive) if settings.archive else None)
            else:
                if settings.state or settings.archive:
                    registry.register_existing(settings.account, settings.state or registry.get(settings.account).state,
                                               settings.archive or registry.get(settings.account).archive)
    except AccountError as error:
        parser.error(str(error))
    locks = LockSet()
    try:
        locks.hold(registry.home)
    except InstanceLockError as error:
        sys.exit(str(error))
    try:
        ensure_port_free(settings.port)
        session = SessionGuard(settings.idle_minutes * 60, settings.max_hours * 3600,
                               log=SecurityLog(registry.home / "security.log"))
        link = f"http://127.0.0.1:{settings.port}/?key={session.launch_key}"
        print("Open this one-time sign-in link in your browser (it works once):\n  " + link, flush=True)
        if not settings.no_open:
            webbrowser.open(link)
        uvicorn.run(create_hub(settings, registry, guard=session, locks=locks), host="127.0.0.1", port=settings.port,
                    proxy_headers=False, log_level="warning")
    finally:
        locks.release_all()
