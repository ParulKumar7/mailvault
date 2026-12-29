# Changelog

All notable changes are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project uses [semantic versioning](https://semver.org/).

## Unreleased

### Fixed
- The note about removed attachments now shows in Gmail for formatted emails.
- Sorting the attachment list by size works again.
- `scripts/demo_server.py` starts again.

## 0.1.0 - 2026-12-14

First public release.

### Added
- Remove attachments from all matching emails at once, or pick them one by one, with a preview and a confirmation.
- Back up attachments to ZIP files or folders without changing Gmail.
- Local archive of every original email, with offline search and export.
- Restore, undo, resume after an interruption, and re-insert from the archive after Trash was emptied.
- Optional links to the removed files, in a local folder or in Google Drive, and a tool to repair Drive links.
- Skip rules for signed, encrypted, legal and financial mail, plus your own exclusions.
- Several Gmail accounts, each with its own backups and history.
- `MailVault.bat` launcher, command line, and `scripts/make_package.py` to build a zip with Python included.

### Notes
- Keep the MailVault folder where it is: your backups are inside it, and moving it breaks the link to them.
- Requires your own Google Cloud OAuth client: see [docs/GOOGLE_SETUP.md](docs/GOOGLE_SETUP.md).
- Gmail storage is freed only after Gmail's Trash is emptied.
