"""Read-only backup of Gmail attachments to a folder on this PC (as ZIP files or as plain folders), and export of
archived originals to a folder. Nothing in Gmail is changed. Entry names come from sanitize_name(), so nothing
written can escape the chosen folder."""

import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from mailvault.accounts import AccountError, _overlaps, clean_folder
from mailvault.gmail import attachments as browser
from mailvault.gmail.operations import parse
from mailvault.storage.index import attachment_bytes, attachment_parts
from mailvault.storage.store import sanitize_name

BATCH_MESSAGES = browser.MAX_DOWNLOAD_MESSAGES
BATCH_BYTES = 150 * 1024 * 1024  # under the 200 MiB single-download cap
HEADROOM = 1.25


class BackupError(Exception):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


def destination(value, label, keep_away):
    """A validated, existing-or-creatable folder that is not inside (or around) MailVault's own data folders."""
    try:
        path = clean_folder(value or "", label)
    except AccountError as error:
        raise BackupError(str(error)) from None
    for other in keep_away:
        if other and _overlaps(path, Path(other)):
            raise BackupError(f"{label} cannot be inside MailVault's own data folders. Choose another folder.")
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise BackupError(f"Cannot use that folder: {error.strerror or error}") from None
    probe = path / ".mailvault-write-test"
    try:
        probe.write_bytes(b"")
        probe.unlink()
    except OSError:
        raise BackupError("MailVault cannot write to that folder. Choose another one.") from None
    return path


def _free(path):
    return shutil.disk_usage(path).free


def _free_name(folder: Path, name: str) -> Path:
    taken = {entry.casefold() for entry in os.listdir(folder)}
    return folder / browser.unique_name(name, taken)


def backup_attachments(gmail, messages, rules, spool_dir, folder: Path, *, kinds=None, older_than_days=0, min_bytes=0,
                       zipped=True, should_stop=None, progress=None):
    """Save every attachment matching the filters (protected mail included: this only reads).

    Returns {"files", "bytes", "emails", "outputs", "cancelled", "folder"}. With zipped=True each batch of up to
    25 emails becomes one ZIP in `folder`; otherwise files go into one sub-folder per email. Existing files are never
    replaced (a number is added to the name).
    """
    stop = should_stop or (lambda: False)
    state = {"files": 0, "bytes": 0, "emails": 0, "serial": 0, "cancelled": False}
    outputs, batch, batch_bytes = [], [], 0

    def flush():
        nonlocal batch, batch_bytes
        if not batch:
            return
        need = int(batch_bytes * HEADROOM) + 1024 * 1024
        if _free(spool_dir) < need or _free(folder) < need:
            raise BackupError("Not enough free disk space for this backup. Free some space or choose another folder.", 507)
        try:
            path, count, size = browser.build_download_zip(gmail, messages, batch, spool_dir, should_stop=stop,
                                                           max_bytes=browser.MAX_DOWNLOAD_BYTES)
        except browser.DownloadCancelled:
            state["cancelled"] = True
            batch, batch_bytes = [], 0
            return
        except browser.DownloadError as error:
            raise BackupError(str(error), error.status) from None
        try:
            state["serial"] += 1
            if zipped:
                target = _free_name(folder, f"mailvault-attachments-{state['serial']:03d}.zip")
                shutil.move(path, target)
                outputs.append(str(target))
            else:
                with zipfile.ZipFile(path) as archive:
                    for entry in archive.namelist():
                        if entry == "manifest.csv":
                            continue
                        directory, _, leaf = entry.partition("/")
                        directory = sanitize_name(directory)
                        (folder / directory).mkdir(exist_ok=True)
                        target = _free_name(folder / directory, sanitize_name(leaf))
                        with archive.open(entry) as source, open(target, "xb") as out:
                            shutil.copyfileobj(source, out)
                        outputs.append(str(target))
            state["files"] += count
            state["bytes"] += size
            state["emails"] += len(batch)
        finally:
            if os.path.exists(path):
                os.unlink(path)
        batch, batch_bytes = [], 0

    cursor, seen = None, 0
    while not state["cancelled"]:
        if stop():
            state["cancelled"] = True
            break
        page = browser.list_attachments(messages, rules, types=kinds, min_bytes=min_bytes,
                                        older_than_days=older_than_days, limit=100, cursor=cursor,
                                        should_stop=stop)
        by_message = {}
        for row in page["attachments"]:
            if row["part"] in ("", None):
                continue
            by_message.setdefault(row["message_id"], []).append(row)
        for message_id, rows in by_message.items():
            size = sum(int(row["bytes"] or 0) for row in rows)
            if batch and (len(batch) >= BATCH_MESSAGES or batch_bytes + size > BATCH_BYTES):
                flush()
                if state["cancelled"]:
                    break
            batch.append({"message_id": message_id, "parts": [row["part"] for row in rows]})
            batch_bytes += size
        seen += int(page.get("messages_fetched", 0))
        cursor = page.get("next_cursor")
        if progress is not None:
            progress(seen, seen + (100 if cursor else 0))
        if page.get("cancelled"):
            state["cancelled"] = True
        if not cursor:
            break
    if batch and not state["cancelled"]:
        flush()
    elif batch:
        flush()  # on cancel keep what was already gathered
    return {"files": state["files"], "bytes": state["bytes"], "emails": state["emails"], "outputs": outputs[-50:],
            "output_count": len(outputs), "cancelled": state["cancelled"], "folder": str(folder)}


def export_archived(archive, message_id, folder: Path):
    """Write one archived original (its .eml and its attachments) into a new sub-folder of `folder`."""
    raw, _ = archive.read(message_id)
    message = parse(raw)
    sender = str(message["From"] or "")
    subject = str(message["Subject"] or "(no subject)")
    name = sanitize_name(f"{message_id} {sender} - {subject}")[:80].rstrip(" .") or message_id
    target = _free_name(folder, name)
    target.mkdir()
    (target / "original.eml").write_bytes(raw)
    saved, names = 0, set()
    for _, part in attachment_parts(message):
        data = attachment_bytes(part)
        leaf = browser.unique_name(sanitize_name(part.get_filename() or "attachment"), names)
        (target / leaf).write_bytes(data)
        saved += 1
    return {"folder": str(target), "attachments": saved}


def pick_files(title="Choose files", timeout=600):
    """Open Windows' own file dialog (several files allowed) on this PC; returns the chosen paths. Local use only."""
    if sys.platform != "win32":
        raise BackupError("Choosing files is only available on Windows.", 501)
    script = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8;"
        "Add-Type -AssemblyName System.Windows.Forms;"
        "$owner = New-Object System.Windows.Forms.Form -Property @{TopMost=$true; ShowInTaskbar=$false; "
        "StartPosition='CenterScreen'; Width=1; Height=1; Opacity=0};"
        "$owner.Show();"
        "$d = New-Object System.Windows.Forms.OpenFileDialog;"
        "$d.Title = $env:MV_PICK_TITLE; $d.Multiselect = $true; $d.CheckFileExists = $true;"
        "$d.Filter = 'All files (*.*)|*.*';"
        "if ($d.ShowDialog($owner) -eq 'OK') { [Console]::Out.Write(($d.FileNames -join \"`n\")) }; $owner.Close()")
    try:
        done = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", script], capture_output=True,
                              timeout=timeout, env={**os.environ, "MV_PICK_TITLE": title[:100]},
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return []
    text = done.stdout.decode("utf-8", "replace").lstrip("﻿")
    return [line.strip() for line in text.splitlines() if line.strip()]


def pick_folder(title="Choose a folder", timeout=300):
    """Open Windows' own folder dialog on this PC and return the chosen path, or None. Local use only."""
    if sys.platform != "win32":
        raise BackupError("Folder selection is only available on Windows. Type the folder path instead.", 501)
    script = (
        "Add-Type -AssemblyName System.Windows.Forms;"
        "$owner = New-Object System.Windows.Forms.Form -Property @{TopMost=$true; ShowInTaskbar=$false; "
        "StartPosition='CenterScreen'; Width=1; Height=1; Opacity=0};"
        "$owner.Show();"
        "$d = New-Object System.Windows.Forms.FolderBrowserDialog;"
        "$d.Description = $env:MV_PICK_TITLE; $d.ShowNewFolderButton = $true;"
        "if ($d.ShowDialog($owner) -eq 'OK') { [Console]::Out.Write($d.SelectedPath) }; $owner.Close()")
    try:
        done = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", script], capture_output=True, text=True,
                              timeout=timeout, env={**os.environ, "MV_PICK_TITLE": title[:100]},
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() or None
