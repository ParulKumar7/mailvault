"""Local command-line entry point for MailVault."""

import argparse
import json
import re
from pathlib import Path

from mailvault import tools
from mailvault.accounts import Accounts
from mailvault.gmail import attachments as browser
from mailvault.gmail.mime import CATEGORIES, clean_name_pattern
from mailvault.gmail.operations import GmailOperations, decode, parse, with_backoff
from mailvault.gmail.scan import scan_mailbox
from mailvault.storage.archive import Archive, write_durable
from mailvault.storage.index import ArchiveIndex, attachment_bytes, attachment_parts, describe_attachments
from mailvault.storage.journal import Journal


def kinds_arg(value):
    kinds = [item.strip().casefold() for item in value.split(",") if item.strip()]
    if not kinds or not set(kinds) <= set(CATEGORIES) | {"other"}:
        raise argparse.ArgumentTypeError("Use a comma list of: " + ", ".join([*CATEGORIES, "other"]))
    return kinds


def name_pattern_arg(value):
    try:
        return clean_name_pattern(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def add_filters(command):
    command.add_argument("--types", type=kinds_arg, help="Only these categories, e.g. video,archives.")
    command.add_argument("--older-than-days", type=int, default=0, help="Only mail older than this many days.")
    command.add_argument("--name-pattern", type=name_pattern_arg,
                         help="Only files whose name matches (case-insensitive glob like *.mov, or substring).")
    command.add_argument("--label", action="store_true",
                         help="Add the Gmail label MailVault/Processed to the stripped copies.")


def command_line():
    parser = argparse.ArgumentParser(prog="mailvault", description=__doc__)
    parser.add_argument("--account", help="Gmail address (required except for accounts commands).")
    parser.add_argument("--home", type=Path,
                        help="Multi-account home folder: each account gets its own state and archive folders.")
    parser.add_argument("--state", type=Path, help="Default: .mailvault, or the account's folder under --home.")
    parser.add_argument("--archive", type=Path, help="Backup directory, including removable media.")
    parser.add_argument("--credentials", type=Path, help="Google desktop OAuth client JSON.")
    parser.add_argument("--max-connection-days", type=float, default=30,
                        help="Saved Gmail connections older than this are removed (default 30).")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("connect")
    sub.add_parser("accounts")
    sub.add_parser("disconnect")
    sub.add_parser("drive-connect", help="Separate consent: let MailVault keep removed attachments in Google Drive.")
    sub.add_parser("drive-disconnect", help="Delete the Google Drive connection from this PC (Gmail stays connected; "
                                                    "'disconnect' revokes all access at Google).")
    add = sub.add_parser("account-add")
    add.add_argument("email")
    add.add_argument("--folder", help="Absolute folder for this account (default: under --home).")
    add.add_argument("--account-archive", help="Absolute folder for this account's backups.")
    search = sub.add_parser("search")
    search.add_argument("query", help="Gmail search syntax.")
    search.add_argument("--limit", type=int, choices=range(1, 101), default=25, metavar="1-100")
    scan = sub.add_parser("scan")
    scan.add_argument("--query", default="")
    scan.add_argument("--limit", type=int, default=100)
    scan.add_argument("--report-dir", type=Path, help="Also write a dated JSON report here.")
    sub.add_parser("verify-all")
    sub.add_parser("trash-report")
    cleanup = sub.add_parser("cleanup", help="Remove every removable attachment from active mail, keep the mail.")
    cleanup.add_argument("--limit", type=int, default=200)
    cleanup.add_argument("--min-bytes", type=int, default=0)
    cleanup.add_argument("--no-note", action="store_true")
    cleanup.add_argument("--links", action="store_true",
                         help="Save attachments to <state>/attachments and link them in the email.")
    cleanup.add_argument("--store", choices=("local", "drive"), default="local",
                         help="Where --links saves attachments (drive needs drive-connect first).")
    add_filters(cleanup)
    cleanup.add_argument("--apply", action="store_true")
    thread = sub.add_parser("thread")
    thread.add_argument("thread_id")
    thread.add_argument("--min-bytes", type=int, default=0)
    thread.add_argument("--note", action="store_true")
    add_filters(thread)
    thread.add_argument("--apply", action="store_true")
    duplicates = sub.add_parser("duplicates")
    duplicates.add_argument("--min-bytes", type=int, default=1)
    sub.add_parser("audit")
    undo_all = sub.add_parser("undo-all")
    undo_all.add_argument("--apply", action="store_true")
    batch = sub.add_parser("batch")
    batch.add_argument("query")
    batch.add_argument("--limit", type=int, default=25)
    batch.add_argument("--min-bytes", type=int, default=0)
    batch.add_argument("--note", action="store_true")
    add_filters(batch)
    batch.add_argument("--apply", action="store_true")
    bundle = sub.add_parser("bundle-export")
    bundle.add_argument("destination", type=Path)
    bundle.add_argument("--encrypt", action="store_true")
    bundle_verify = sub.add_parser("bundle-verify")
    bundle_verify.add_argument("directory", type=Path)
    bundle_import = sub.add_parser("bundle-import")
    bundle_import.add_argument("directory", type=Path)
    schedule = sub.add_parser("schedule-command")
    schedule.add_argument("report_dir", type=Path)
    sub.add_parser("pending")
    rules = sub.add_parser("rules")
    rules.add_argument("--file", type=Path, help="Replace this account's exclusions from a JSON file.")
    archive_list = sub.add_parser("archive-list")
    archive_list.add_argument("--status", action="store_true",
                              help="Also check Gmail: restorable, needs_reinsert or in_gmail (needs a connection).")
    reinsert = sub.add_parser("reinsert", help="Insert an archived original as a NEW message when Gmail no longer has it.")
    reinsert.add_argument("id", help="Gmail id of the archived original.")
    reinsert.add_argument("--apply", action="store_true")
    sub.add_parser("archive-rebuild")
    download = sub.add_parser("download", help="Read-only: save chosen attachments from Gmail into a new ZIP file "
                                               "(nothing is changed in Gmail).")
    download.add_argument("destination", type=Path, help="New .zip file to create (never overwritten).")
    download.add_argument("--item", action="append", required=True, type=download_item, metavar="ID[:PART,PART]",
                          help="Gmail message id, optionally with MIME paths such as 1,2.0; no path = every attachment.")
    archive_search = sub.add_parser("archive-search")
    for field in ("sender", "subject", "date", "attachment"):
        archive_search.add_argument(f"--{field}", default="")
    for name in ("backup", "verify", "export", "archive-show", "attachment-export",
                 "optimize", "restore", "resume", "undo"):
        action = sub.add_parser(name)
        action.add_argument("id")
        if name in {"optimize", "restore", "resume", "undo"}:
            action.add_argument("--apply", action="store_true")
        if name == "resume":
            action.add_argument("--retry-insert", action="store_true",
                                help="Insert again if the thread holds no copy for this operation.")
        if name == "restore":
            action.add_argument("original_id")
        if name == "optimize":
            action.add_argument("--part", action="append", type=mime_path,
                                help="Zero-based MIME path such as 1 or 0.2.")
            action.add_argument("--min-bytes", type=int, default=0,
                                help="Keep attachments smaller than this many bytes.")
            action.add_argument("--note", action="store_true",
                                help="Add a visible note listing removed files.")
        if name == "attachment-export":
            action.add_argument("part", type=mime_path)
        if name in {"export", "attachment-export"}:
            action.add_argument("destination", type=Path)
    args = parser.parse_args()
    if args.command in {"accounts", "account-add"}:
        if args.home is None:
            parser.error("accounts commands need --home.")
        return args
    if not args.account:
        parser.error("--account is required for this command.")
    if args.home is not None:
        try:
            entry = Accounts(args.home).get(args.account)
        except KeyError:
            parser.error(f"{args.account} is not in {args.home}. Run account-add first.")
        args.state = args.state or entry.state
        args.archive = args.archive or entry.archive
    args.state = args.state or Path(".mailvault")
    return args


def mime_path(value):
    if any(not index.isascii() or not index.isdigit() for index in value.split(".")):
        raise argparse.ArgumentTypeError("Expected a dot-separated path of nonnegative indexes.")
    return tuple(map(int, value.split(".")))


def download_item(value):
    message_id, _, parts = value.partition(":")
    try:
        paths = [mime_path(part) for part in parts.split(",")] if parts else None
    except argparse.ArgumentTypeError as error:
        raise argparse.ArgumentTypeError(str(error)) from None
    if not re.fullmatch(browser.ID_PATTERN, message_id):
        raise argparse.ArgumentTypeError("Expected a Gmail message id, optionally followed by :PART,PART.")
    return message_id, paths


def connect(args, archive, journal):
    from googleapiclient.discovery import build

    from mailvault.auth import authorize, connection_state, disconnect, protect_token

    from mailvault.storage.drive import DriveStore, build_service, load_credentials, token_path

    token = args.state / f"token-{archive.directory.name}.dpapi"
    drive_token = token_path(args.state, archive.directory.name)

    drive_credentials = {}

    def credentials_now():  # loaded once and reused until Google says it expired (threads share it safely)
        current = drive_credentials.get("value")
        if current is None or not current.valid:
            current = drive_credentials["value"] = load_credentials(drive_token)
        return current

    def drive(folder_id=None):  # built only when links go to Drive; uses the separate Drive token
        return DriveStore(build_service(credentials_now()), folder_id=folder_id,
                          cache=args.state / f"drive-folder-{archive.directory.name}.json",
                          service_factory=lambda: build_service(credentials_now()))

    if connection_state(token, getattr(args, "max_connection_days", 30)) == "expired":
        disconnect(token, also_forget=[drive_token])  # the revoke ends the Drive sign-in too
        raise ValueError("The saved Gmail connection expired and was removed. Connect again.")
    from google.auth.exceptions import RefreshError
    try:
        credentials = authorize(args.credentials, archive.account, token)
    except RefreshError as error:
        if "invalid_grant" in str(error):  # expired or revoked at Google: drop it so Settings offers Connect again
            token.unlink(missing_ok=True)
        raise
    operations = GmailOperations(build("gmail", "v1", credentials=credentials), archive, journal,
                                 store_root=args.state / "attachments", drive=drive)
    encrypted = protect_token(credentials.to_json().encode("utf-8"))
    # Reuse the verified encrypted credential without storing a plaintext intermediate.
    if not token.exists():
        write_durable(token, encrypted)
    return operations


CHANGING_WITH_APPLY = {"cleanup", "batch", "thread", "restore", "undo", "undo-all", "reinsert", "optimize", "resume"}


def execute(args):
    """Run a command; commands that change the mailbox first take the same lock as the dashboard."""
    changes = args.command == "drive-connect" or (args.command in CHANGING_WITH_APPLY and getattr(args, "apply", False))
    if not changes:
        return _execute(args)
    from mailvault.web.session import InstanceLockError, LockSet
    locks = LockSet()
    try:  # the home's lock (as the dashboard) and the account folder's own lock (as the dashboard per account)
        for folder in ([args.home] if args.home else []) + [args.state or Path(".mailvault")]:
            locks.hold(folder)
    except InstanceLockError as error:
        locks.release_all()
        raise SystemExit(f"{error} Nothing was changed.") from None
    try:
        return _execute(args)
    finally:
        locks.release_all()


def download_zip(operations, args):
    """Same ZIP as POST /api/attachments/download; the file is written only when it is complete."""
    import shutil

    from mailvault.gmail.scan import attachment_rows
    destination = args.destination
    if destination.exists():
        raise ValueError(f"{destination} already exists. Choose a new file name; nothing was written.")
    items = []
    for message_id, paths in args.item:
        if paths is None:  # every attachment of the message
            message = with_backoff(operations.messages.get(userId="me", id=message_id, format="full"))
            paths = [row["path"] for row in attachment_rows(message.get("payload", {})) if row["path"]]
        items.append({"message_id": message_id, "parts": [path if isinstance(path, str) else ".".join(map(str, path))
                                                            for path in paths]})
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        spooled, files, size = browser.build_download_zip(operations.gmail, operations.messages, items, args.state)
    except browser.DownloadError as error:
        raise ValueError(str(error)) from None
    try:
        shutil.move(spooled, destination)
    except BaseException:
        Path(spooled).unlink(missing_ok=True)
        raise
    return {"file": str(destination), "files": files, "bytes": size, "changed_in_gmail": False}


def _execute(args):
    if args.command == "accounts":
        return Accounts(args.home).list()
    if args.command == "account-add":
        return Accounts(args.home).add(args.email, args.folder, args.account_archive)
    archive = Archive(args.archive or args.state / "archive", args.account)
    journal = Journal(args.state / "operations.sqlite3")
    action = args.command
    if action == "disconnect":
        from mailvault.auth import disconnect
        from mailvault.storage.drive import token_path
        return disconnect(args.state / f"token-{archive.directory.name}.dpapi",
                          also_forget=[token_path(args.state, archive.directory.name)])
    if action in {"drive-connect", "drive-disconnect"}:
        from mailvault.auth import forget
        from mailvault.storage.drive import connect_drive, token_path
        drive_token = token_path(args.state, archive.directory.name)
        if action == "drive-disconnect":
            return forget(drive_token)  # revoking would also end the Gmail connection (same Google grant)
        connect_drive(args.credentials, archive.account, drive_token)
        return {"account": archive.account, "drive_connected": True}
    if action == "pending":
        return journal.pending(archive.account)
    if action == "rules":
        if args.file is None:
            return journal.rules(archive.account)
        return journal.set_rules(archive.account, json.loads(args.file.read_text(encoding="utf-8")))
    if action in {"archive-rebuild", "archive-search"}:
        index = ArchiveIndex(args.state / "archive-index.sqlite3", archive)
        if action == "archive-rebuild":
            return index.rebuild()
        return index.search(sender=args.sender, subject=args.subject,
                            date=args.date, attachment=args.attachment)
    if action == "verify-all":
        return tools.verify_all(archive)
    if action == "duplicates":
        return tools.find_duplicates(archive, args.min_bytes)
    if action == "audit":
        return tools.audit(journal, archive.account)
    if action == "bundle-export":
        return tools.export_bundle(archive, args.state, args.destination, encrypt=args.encrypt)
    if action == "bundle-verify":
        return tools.verify_bundle(args.directory)
    if action == "bundle-import":
        return tools.restore_bundle(args.directory, args.archive or args.state / "archive", args.state)
    if action == "schedule-command":
        import sys
        return {"command": tools.schedule_command(sys.executable, archive.account, args.report_dir,
                                                  args.state, args.archive)}
    if action == "archive-list" and not args.status:
        entries = []
        for path in sorted(archive.directory.glob("*/manifest.json")):
            if path.parent.name.startswith("."):
                continue
            raw, manifest = archive.read(path.parent.name)
            message = parse(raw)
            entries.append({"id": path.parent.name, "subject": str(message["Subject"] or ""),
                            "sender": str(message["From"] or ""), "bytes": manifest["size"]})
        return entries
    if action in {"verify", "export", "archive-show", "attachment-export"}:
        raw, manifest = archive.read(args.id)
        if action == "export":
            write_durable(args.destination, raw)
            return {"file": str(args.destination), "sha256": manifest["sha256"]}
        if action == "archive-show":
            message = parse(raw)
            body = message.get_body(preferencelist=("plain",))
            return {"id": args.id, "subject": str(message["Subject"] or ""),
                    "text": body.get_content() if body else "",
                    "attachments": describe_attachments(message)}
        if action == "attachment-export":
            part = dict(attachment_parts(parse(raw))).get(args.part)
            if part is None:
                raise ValueError("No attachment at the given MIME path.")
            data = attachment_bytes(part)
            write_durable(args.destination, data)
            return {"file": str(args.destination), "bytes": len(data)}
        return {"id": args.id, "sha256": manifest["sha256"], "bytes": manifest["size"]}
    if action == "resume" and not args.apply:
        return journal.get(args.id, archive.account)
    operations = connect(args, archive, journal)
    if action == "connect":
        return {"account": archive.account, "connected": True}
    if action == "search":
        return with_backoff(operations.messages.list(userId="me", q=args.query, maxResults=args.limit))
    if action == "archive-list":
        entries = []
        for path in sorted(archive.directory.glob("*/manifest.json")):
            if path.parent.name.startswith("."):
                continue
            raw, manifest = archive.read(path.parent.name)
            message = parse(raw)
            entries.append({"id": path.parent.name, "subject": str(message["Subject"] or ""),
                            "sender": str(message["From"] or ""), "bytes": manifest["size"]})
        found = tools.restore_status(operations, journal, archive.account, [item["id"] for item in entries])
        return [item | found[item["id"]] for item in entries]
    if action == "download":
        return download_zip(operations, args)
    if action == "reinsert":
        return operations.reinsert(args.id, apply=args.apply)
    if action == "scan":
        report = scan_mailbox(operations.messages, query=args.query, limit=args.limit,
                              archive_path=archive.directory)
        if args.report_dir:
            from datetime import date
            args.report_dir.mkdir(parents=True, exist_ok=True)
            (args.report_dir / f"scan-{date.today()}.json").write_text(
                json.dumps(report, indent=2), encoding="utf-8")
        return report
    if action == "batch":
        plan = tools.batch_plan(operations, args.query, args.limit, args.min_bytes, args.note, args.types, False,
                                args.name_pattern, args.label, args.older_than_days)
        if not args.apply:
            return plan
        return {"plan": plan, "results": tools.batch_apply(
            operations, [item["message_id"] for item in plan["candidates"]],
            args.min_bytes, args.note, kinds=args.types, name_pattern=args.name_pattern, label=args.label)}
    if action == "cleanup":
        links = False if not args.links else ("drive" if args.store == "drive" else True)
        plan = tools.cleanup_plan(operations, args.limit, args.min_bytes, not args.no_note, args.types,
                                  args.older_than_days, links=links, name_pattern=args.name_pattern, label=args.label)
        if not args.apply:
            return plan
        notes = {item["message_id"]: item["note"] for item in plan["candidates"]}
        return {"plan": plan, "results": tools.batch_apply(
            operations, [item["message_id"] for item in plan["candidates"]], args.min_bytes, False, notes, args.types,
            links=links, name_pattern=args.name_pattern, label=args.label)}
    if action == "trash-report":
        return tools.trash_report(operations, journal, archive.account)
    if action == "thread":
        ids = tools.thread_message_ids(operations, args.thread_id)
        plan = tools.batch_plan_ids(operations, ids, args.min_bytes, args.note, args.types, False,
                                    args.name_pattern, args.label)
        if not args.apply:
            return plan
        return {"plan": plan, "results": tools.batch_apply(
            operations, [item["message_id"] for item in plan["candidates"]],
            args.min_bytes, args.note, kinds=args.types, name_pattern=args.name_pattern, label=args.label)}
    if action == "undo-all":
        return tools.undo_all(operations, journal, archive.account, apply=args.apply)
    if action == "backup":
        message = operations._get(args.id)
        return {"directory": str(archive.backup(decode(message), message))}
    if action == "optimize":
        selected = None if args.part is None else set(args.part)
        return operations.optimize(args.id, selected, apply=args.apply,
                                   min_bytes=args.min_bytes, note=args.note)
    if action == "restore":
        return operations.restore(args.id, args.original_id, apply=args.apply)
    if action == "resume":
        return operations.run(args.id, retry_insert=args.retry_insert)
    if action == "undo":
        return operations.undo(args.id, apply=args.apply)
    raise ValueError("Unknown command.")


def main():
    print(json.dumps(execute(command_line()), indent=2))
