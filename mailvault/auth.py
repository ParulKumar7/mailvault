"""Installed-app OAuth and Windows user-bound credential storage."""

import ctypes
from ctypes import wintypes
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow


SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]


class DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def protect_token(value, decrypt=False):
    source_buffer = ctypes.create_string_buffer(value)
    source = DataBlob(len(value), ctypes.addressof(source_buffer))
    destination = DataBlob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    transform = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    transform.argtypes = [ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                          ctypes.POINTER(DataBlob)]
    transform.restype = wintypes.BOOL
    if not transform(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(destination)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(destination.data, destination.size)
    finally:
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        free(destination.data)


def authorize(path, account, token=Path("token-mailvault.dpapi"), scopes=SCOPES):
    if token.exists():
        decoded = protect_token(token.read_bytes(), decrypt=True)
        credentials = Credentials.from_authorized_user_info(json.loads(decoded), scopes)
        if not credentials.valid:
            credentials.refresh(Request())
    else:
        if path is None:
            raise ValueError("Pass a desktop OAuth client JSON file with --credentials.")
        flow = InstalledAppFlow.from_client_secrets_file(
            str(path), scopes, autogenerate_code_verifier=True,
        )
        credentials = flow.run_local_server(
            host="127.0.0.1", port=0, timeout_seconds=180, login_hint=account,
            authorization_prompt_message=None,
        )
    return credentials


class SignInError(Exception):
    """Google sign-in did not finish; the message is safe to show to the person."""


def google_sign_in(path, scopes=SCOPES):
    """Open Google's account chooser, then ask Gmail which address signed in.

    Returns (email, credentials). Nothing is saved here: the caller stores the token once it knows the account.
    """
    from googleapiclient.discovery import build

    if path is None:
        raise SignInError("MailVault has no Google client file (client_secret*.json) next to MailVault.bat.")
    flow = InstalledAppFlow.from_client_secrets_file(str(path), scopes, autogenerate_code_verifier=True)
    try:
        credentials = flow.run_local_server(
            host="127.0.0.1", port=0, timeout_seconds=300, prompt="select_account",
            authorization_prompt_message=None, success_message=(
                "Signed in. You can close this tab and go back to the MailVault tab."))
    except Exception as error:  # timeout, cancel ("access_denied"), closed tab
        raise SignInError("Google sign-in was cancelled or not finished within 5 minutes. Try again.") from error
    if credentials is None or not set(scopes) <= set(credentials.scopes or scopes):
        raise SignInError("MailVault needs the \"read and change mail\" permission. Sign in again and tick it.")
    try:
        profile = build("gmail", "v1", credentials=credentials, cache_discovery=False).users().getProfile(userId="me").execute()
        email = str(profile["emailAddress"]).strip().casefold()
    except Exception as error:
        raise SignInError("Signed in, but Gmail did not answer. Check your connection and try again.") from error
    return email, credentials


DEFAULT_MAX_CONNECTION_DAYS = 30


def connection_state(token: Path, max_days: float = DEFAULT_MAX_CONNECTION_DAYS) -> str:
    """'none', 'connected' or 'expired'. A saved Gmail connection is never kept forever."""
    if not Path(token).is_file():
        return "none"
    age_days = (time.time() - Path(token).stat().st_mtime) / 86400
    return "expired" if age_days > max_days else "connected"


def forget(token: Path) -> dict:
    """Delete a saved sign-in from this PC without revoking it at Google.

    Gmail and Drive sign-ins are grants to the same Google client, and Google's revoke ends the whole grant, so
    revoking the Drive token would also end the Gmail connection. Drive disconnects and expiries only forget.
    """
    token = Path(token)
    removed = token.is_file()
    token.unlink(missing_ok=True)
    return {"revoked": False, "removed": removed}


def disconnect(token: Path, *, urlopen=None, also_forget=()) -> dict:
    """Revoke the saved Google authorization, then delete the local encrypted token.

    The local file is always removed, even if revocation could not reach Google. Revoking ends every sign-in of
    this Google client for the account, so tokens in `also_forget` (the Drive token) are deleted as well.
    """
    urlopen = urlopen or urllib.request.urlopen
    saved = [path for path in [Path(token), *map(Path, also_forget)] if path.is_file()]
    if not saved:
        return {"revoked": False, "removed": False}
    revoked = False
    for path in saved:  # any saved sign-in of this client can revoke the grant (the Gmail one may be gone already)
        try:
            info = json.loads(protect_token(path.read_bytes(), decrypt=True))
            secret = info.get("refresh_token") or info.get("token")
            if secret:
                data = urllib.parse.urlencode({"token": secret}).encode()
                request = urllib.request.Request("https://oauth2.googleapis.com/revoke", data=data, headers={
                    "Content-Type": "application/x-www-form-urlencoded"})
                with urlopen(request, timeout=15):
                    revoked = True
                    break
        except Exception:
            continue
    for path in saved:
        path.unlink(missing_ok=True)
    return {"revoked": revoked, "removed": True}
