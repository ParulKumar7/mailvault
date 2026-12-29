"""Dashboard login session: one-time launch link, idle and absolute expiry, lockout, security log."""

import json
import os
import threading
import time
from datetime import datetime, timezone
from hmac import compare_digest
from pathlib import Path
from secrets import token_urlsafe

COOKIE = "mv_session"
LOG_LIMIT = 1_048_576  # security.log is rotated to security.log.1 at this size, so it cannot grow forever


class SecurityLog:
    """Append-only record of sign-in events. Never stores tokens, keys or message content."""

    def __init__(self, path: Path | None):
        self.path = path
        self.lock = threading.Lock()

    def write(self, event: str, detail: str = "") -> None:
        if self.path is None:
            return
        line = json.dumps({"time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                           "event": event, "detail": detail[:200]})
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                if self.path.stat().st_size > LOG_LIMIT:
                    os.replace(self.path, self.path.with_name(self.path.name + ".1"))
            except OSError:
                pass
            with self.path.open("a", encoding="utf-8") as file:
                file.write(line + "\n")


class SessionGuard:
    """One browser session at a time.

    The launch key printed at startup is single use and starts the session. The session ends
    after `idle` seconds without a request, after `absolute` seconds in total, on logout, or
    when the server stops. Repeated bad tokens lock the API for a short time.
    """

    def __init__(self, idle=1800, absolute=28800, *, clock=time.monotonic, log: SecurityLog | None = None,
                 max_failures=10, lockout=60):
        self.idle, self.absolute, self.clock = idle, absolute, clock
        self.log = log or SecurityLog(None)
        self.launch_key = token_urlsafe(24)
        self._key_available = True
        self.sid = self.token = None
        self.started = self.last = 0.0
        self.failures: list[float] = []
        self.locked_until = 0.0
        self.max_failures, self.lockout = max_failures, lockout
        self.lock = threading.Lock()

    def redeem(self, key: str):
        """Exchange the launch key for a session id (cookie value). Single use."""
        with self.lock:
            if not self._key_available or not compare_digest(key.encode(), self.launch_key.encode()):
                self._fail_locked("bad launch key")
                return None
            self._key_available = False
            self.sid, self.token = token_urlsafe(32), token_urlsafe(32)
            self.started = self.last = self.clock()
            self.log.write("login", "launch link used")
            return self.sid

    def _active_locked(self, sid: str) -> bool:
        if self.sid is None:
            return False
        if not compare_digest(sid.encode(), self.sid.encode()):
            self._fail_locked("bad session cookie")  # a live session exists: a wrong cookie counts toward lockout
            return False
        now = self.clock()
        if now - self.last > self.idle:
            self._end_locked("idle timeout")
            return False
        if now - self.started > self.absolute:
            self._end_locked("maximum session length")
            return False
        return True

    def check(self, sid: str, *, touch=True) -> bool:
        with self.lock:
            ok = self._active_locked(sid or "")
            if ok and touch:
                self.last = self.clock()
            return ok

    def token_ok(self, value: str) -> bool:
        with self.lock:
            ok = self.token is not None and compare_digest(value.encode(), self.token.encode())
            if not ok:
                self._fail_locked("bad session token")
            return ok

    def current_token(self) -> str:
        return self.token or ""

    def _end_locked(self, reason: str) -> None:
        if self.sid is not None:
            self.log.write("logout", reason)
        self.sid = self.token = None

    def end(self, reason="logout") -> None:
        with self.lock:
            self._end_locked(reason)

    def _fail_locked(self, why: str) -> None:
        now = self.clock()
        self.failures = [t for t in self.failures if now - t < 60] + [now]
        self.log.write("denied", why)
        if len(self.failures) >= self.max_failures:
            self.locked_until = now + self.lockout
            self.failures = []
            self.log.write("lockout", f"{self.lockout}s")

    def limited(self) -> bool:
        with self.lock:
            return self.clock() < self.locked_until


class InstanceLockError(RuntimeError):
    pass


def pid_alive(pid: int) -> bool:
    """True if a process with this id is running. (os.kill(pid, 0) would terminate it on Windows.)"""
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 5  # access denied: it exists
    try:
        code = wintypes.DWORD()
        return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        kernel.CloseHandle(handle)


class InstanceLock:
    """One running MailVault per state folder, whatever port it uses.

    The operating system holds the lock (a byte-range lock on Windows, flock elsewhere) on an open handle for as
    long as this process keeps it, so two processes starting at the same moment cannot both win, and a crashed
    process releases it automatically. The file also records the owner's process id for the error message; the
    file itself is left in place on release (deleting it could let two processes lock two different files).
    """

    REGION = 1 << 20  # lock a byte far past the pid text, so the owner's id stays readable while locked

    def __init__(self, path: Path, *, alive=pid_alive):
        self.path, self.alive, self.held = Path(path), alive, False
        self._fd = None

    def _owner(self):
        try:
            return int(json.loads(self.path.read_text(encoding="utf-8"))["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _lock(self, fd) -> bool:
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, self.REGION, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def acquire(self) -> None:
        if self.held:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0))
        if not self._lock(fd):
            os.close(fd)
            owner = self._owner()
            who = f" (process {owner})" if owner and self.alive(owner) else ""
            raise InstanceLockError(
                f"Another MailVault{who} is already running for this account folder. "
                "Close it first; two copies must not change the mailbox at the same time.")
        self._fd, self.held = fd, True
        try:  # the pid is only for the message; if it cannot be written, give the lock back instead of leaking it
            record = json.dumps({"pid": os.getpid(), "started": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, record.encode("utf-8"))
            os.fsync(fd)
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        if self._fd is not None:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(self._fd, self.REGION, os.SEEK_SET)
                    msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            os.close(self._fd)  # closing the handle releases the lock in any case
        self._fd, self.held = None, False


LOCK_NAME = "mailvault.lock"


class LockSet:
    """The instance locks one process holds: the home folder's and every account folder it works on.

    The dashboard locks its home and then each account's own state folder; the CLI locks its home (if any) and the
    account's state folder. So a CLI run with only --state still meets the dashboard's lock for that account, even
    when the account folder is a custom one outside the home. A path is held once per process (a second OS lock
    on the same file from the same process would be refused).
    """

    def __init__(self):
        self.held: dict[str, InstanceLock] = {}
        self.guard = threading.Lock()

    def hold(self, folder: Path) -> None:
        path = Path(folder).resolve() / LOCK_NAME
        key = os.path.normcase(str(path))
        with self.guard:
            if key in self.held:
                return
            lock = InstanceLock(path)
            lock.acquire()
            self.held[key] = lock

    def release_all(self) -> None:
        with self.guard:
            for lock in self.held.values():
                lock.release()
            self.held.clear()
