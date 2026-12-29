"""Build a shareable MailVault folder and zip: unzip, double-click MailVault.bat, sign in with Google.

Ships its own Python (copied from the one this project's .venv is based on) with the packages pre-installed,
the built dashboard and the MIT license; your Google client file only with --with-client-secret.
Nobody needs to install Python or Node.js.
Never ships: .mailvault (accounts, tokens, backups), test backups, tests, probes, docs, sources of the dashboard.

Run:  .venv\\Scripts\\python.exe scripts\\make_package.py            -> package\\MailVault.zip, no Google client file:
                                                             recipients add their own (docs/GOOGLE_SETUP.md)
      .venv\\Scripts\\python.exe scripts\\make_package.py --with-client-secret   -> includes your client_secret*.json

With --with-client-secret everyone who uses the zip signs in through your Google Cloud project, and the zip is
written as MailVault-private.zip. Share it only with people you trust; never put it in a public download.
"""
import argparse
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_FILES = ["MailVault.bat", "start-mailvault.ps1", "requirements.txt", "LICENSE"]
PYTHON_TOP = ["python.exe", "pythonw.exe", "LICENSE.txt"]
SKIP_LIB = {"site-packages", "test", "idlelib", "tkinter", "turtledemo", "ensurepip", "__pycache__", "lib2to3", "venv"}
KEEP_DISCOVERY = {"gmail.v1.json", "drive.v3.json"}
FIXED_DATE = (2026, 1, 1, 0, 0, 0)
NEVER = (".mailvault", "token-", ".dpapi", "operations.sqlite3", "archive-index")

GUIDE = """MailVault - quick start
=======================

1. Unzip this folder somewhere you will keep it, for example Documents\\MailVault.
   Your backups are saved inside it (in the .mailvault folder), so do not delete it later.
2. Double-click MailVault.bat. If Windows asks whether to run it, choose Run / More info -> Run anyway.
3. Your browser opens MailVault. Click "Sign in with Google" and pick your Google account.
   Google may say "Google hasn't verified this app": click Advanced, then "Go to MailVault (unsafe)",
   tick the permission boxes and click Continue. This is normal for this small private tool.
4. Optional: to keep removed attachments in Google Drive, open Settings -> Connect Google Drive.

Keep the black MailVault window open while you use it; closing it stops MailVault.
Everything stays on this PC and in your own Google account. Nothing is sent anywhere else.
Space in Gmail is freed only after Gmail's Trash is emptied (Gmail does that by itself after 30 days).
"""


def run(command):
    print("  >", " ".join(str(part) for part in command), flush=True)
    subprocess.run([str(part) for part in command], check=True)


def copy_python(target: Path):
    base = Path(sys.base_prefix)
    if not (base / "python.exe").is_file():
        sys.exit(f"Could not find the base Python at {base}.")
    target.mkdir(parents=True)
    for name in PYTHON_TOP + [item.name for item in base.glob("*.dll")]:
        if (base / name).is_file():
            shutil.copy2(base / name, target / name)
    shutil.copytree(base / "DLLs", target / "DLLs", ignore=shutil.ignore_patterns(
        "_tkinter*", "tcl*", "tk*", "*_test*", "_ctypes_test*", "*.pdb"))
    lib = target / "Lib"
    lib.mkdir()
    for item in (base / "Lib").iterdir():
        if item.name in SKIP_LIB:
            continue
        if item.is_dir():
            shutil.copytree(item, lib / item.name, ignore=shutil.ignore_patterns("__pycache__", "test", "tests"))
        else:
            shutil.copy2(item, lib / item.name)
    site = lib / "site-packages"
    run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--quiet", "--no-compile",
         "--only-binary", ":all:", "--target", site, "-r", ROOT / "requirements.txt"])
    documents = site / "googleapiclient" / "discovery_cache" / "documents"
    for document in documents.glob("*.json"):  # ~90 MB of APIs MailVault never calls
        if document.name not in KEEP_DISCOVERY:
            document.unlink()
    for bin_dir in site.glob("bin"):
        shutil.rmtree(bin_dir)


NO_SECRET_NOTE = """BEFORE YOU START: this copy has no Google client file. Create your own (free, about 10 minutes):
https://github.com/ParulKumar7/mailvault/blob/main/docs/GOOGLE_SETUP.md
and put the downloaded client_secret*.json file in this folder, next to MailVault.bat. Then follow the steps below.

"""


def build(output: Path, with_python: bool, with_secret: bool = False):
    if not (ROOT / "frontend" / "dist" / "index.html").is_file():
        sys.exit("Build the dashboard first: cd frontend; npm run build")
    secrets = sorted(ROOT.glob("client_secret*.json")) if with_secret else []
    if with_secret and len(secrets) != 1:
        sys.exit("Put exactly one client_secret*.json (your Google desktop OAuth client) in the project folder.")
    folder = output / "MailVault"
    if (folder / ".mailvault").exists():
        sys.exit(f"{folder} has been used (it holds .mailvault with accounts and backups). Move that folder away "
                 "or choose another --output; it is never deleted.")
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    for name in APP_FILES:
        shutil.copy2(ROOT / name, folder / name)
    shutil.copytree(ROOT / "mailvault", folder / "mailvault", ignore=shutil.ignore_patterns("__pycache__"))
    if secrets:
        shutil.copy2(secrets[0], folder / secrets[0].name)
    shutil.copytree(ROOT / "frontend" / "dist", folder / "frontend" / "dist")
    (folder / "READ ME FIRST.txt").write_text(("" if secrets else NO_SECRET_NOTE) + GUIDE, encoding="utf-8")
    if with_python:
        copy_python(folder / "python")
    leaked = [path for path in folder.rglob("*") if any(mark in path.name for mark in NEVER)
              or (not with_secret and path.name.startswith("client_secret"))]
    if leaked:
        sys.exit(f"Refusing to package private files: {leaked}")
    archive = output / ("MailVault-private.zip" if secrets else "MailVault.zip")
    archive.unlink(missing_ok=True)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for path in sorted(folder.rglob("*")):
            if path.is_file():  # fixed entry dates: the zip must not reveal when or in which timezone it was built
                entry = zipfile.ZipInfo((Path("MailVault") / path.relative_to(folder)).as_posix(), FIXED_DATE)
                entry.compress_type = zipfile.ZIP_DEFLATED
                entry.external_attr = 0o644 << 16
                bundle.writestr(entry, path.read_bytes(), compresslevel=6)
    print(f"\nDone: {archive} ({archive.stat().st_size / 1_048_576:.1f} MB)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, default=ROOT / "package")
    parser.add_argument("--no-python", action="store_true", help="Leave Python out (recipients must install Python 3.13).")
    parser.add_argument("--with-client-secret", action="store_true",
                        help="Include your Google client file (private sharing only; writes MailVault-private.zip).")
    options = parser.parse_args()
    build(options.output.resolve(), not options.no_python, options.with_client_secret)
