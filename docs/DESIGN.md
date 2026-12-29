# Design notes

Why MailVault works the way it does. Most of these rules come from trying things on a disposable Gmail account. The
tests in `tests/` cover them.

## Safety order

1. Download the full original (`format=raw`), write it to the archive as `original.eml` with a SHA-256 checksum,
   then read it back and verify it before Gmail is touched. Gmail round trips change raw bytes, so the local
   `.eml` is the byte-for-byte source of truth.
2. Build a copy without the removed attachments and insert it into the same conversation with
   `messages.insert` (keeps the internal date and thread). `messages.import` with a thread id is rejected by Gmail
   (HTTP 400 "threadId not allowed").
3. Copy the original's labels to the new copy (Gmail gives inserted mail only some labels) and verify it.
4. Only then move the original to Trash. MailVault never permanently deletes mail; it only has
   `gmail.modify`, and `messages.delete` would need full mail access.

## Journal and recovery

- Every step is recorded in `operations.sqlite3` before it happens, so a crash can be resumed (`resume`) or undone
  (`undo`, newest first).
- Reads and idempotent calls retry with exponential backoff and honour `Retry-After`. `messages.insert` is never
  retried automatically: a lost response could create a duplicate. Instead each copy carries an invisible
  `X-MailVault-Operation` header, and resume looks for it; only `resume --retry-insert` inserts again, and only
  when no copy exists.
- If the original was permanently deleted, `reinsert` puts the archived `.eml` back as a new message.

## What is never removed

- Inline images referenced from the body with `cid:` (a bare `Content-ID` does not count; Gmail adds one to normal
  attachments).
- Signed or encrypted mail, mail whose subject or file names match common legal and financial terms, and mail
  matching user exclusions (sender, domain, subject phrase, label). These rules are not exhaustive.
- A dashboard run never removes more than its preview showed: each item carries its planned size and is refused if
  it grew. The CLI's `cleanup --apply` re-checks the mailbox with the same rules instead.

## The note

The optional note lists the removed files in both the plain-text and the HTML body, because Gmail shows the HTML one.
Undo and resume rebuild the copy and compare it, so the journal records `html_note`; copies made without it are rebuilt
in the old format.

## Google Drive links

- Separate consent with only `drive.file` (files MailVault creates), a separate encrypted token, and a refusal of
  any wider Drive scope. Files go into a private "MailVault attachments" folder; nothing is shared.
- Every upload is verified by MD5 and size; identical files upload once. Files of one email upload in parallel
  (up to 4), files over 8 MiB in resumable chunks.
- Copies with Drive links get the label `MailVault/Drive links` and `X-MailVault-Link` headers (SHA-256, size,
  URL), so **Rebuild Drive links** can find them and match re-supplied files by content, not by name.

## Local dashboard

- FastAPI on `127.0.0.1` only. A one-time launch link starts a server-side session with 30-minute idle and 8-hour
  absolute expiry, manual lock and brute-force lockout. Every API call needs both an HttpOnly, SameSite=Strict
  cookie and a per-session header token. Browsers share `127.0.0.1` cookies with every port, so the cookie alone is
  never enough: the token is handed over in the redirect's URL fragment (never sent to any server) and kept in the
  page's own localStorage, which belongs to this exact port.
- Host, Origin and `Sec-Fetch-Site` are checked; request bodies over 1 MiB, chunked bodies and long queries are
  refused; responses carry a strict Content-Security-Policy.
- Folder paths from the browser must be absolute, local, outside system folders and not overlapping another
  account; Windows path tricks (alternate data streams, reserved names, junction escapes) are refused.
- One mailbox-changing job at a time, enforced by instance locks shared with the CLI: the dashboard locks its home
  folder and every account folder it opens, and a changing CLI command locks its home and the account's folder, so
  they exclude each other however the account was chosen (`--home` or `--state`). The operating system holds each
  lock for the running process, so two copies started at the same moment cannot both get it, and a crash releases
  it by itself.

## Accounts and tokens

- One folder per Gmail address with its own journal, token, index and archive; accounts never share state.
- Google tokens are encrypted with Windows DPAPI (current Windows user only). MailVault forgets a saved Gmail
  connection after 30 days and a Drive connection after 7 days. Gmail and Drive are one grant at Google, and a
  revoke ends the whole grant, so **Disconnect Gmail** revokes both, while **Disconnect Google Drive** and Drive
  expiry only delete the Drive sign-in from the PC (Gmail keeps working).

## Storage

Moving mail to Trash does not free quota until Trash is emptied (Gmail does that after 30 days). Drive shares the
same 15 GB, so Drive links move space rather than free it. The dashboard says both plainly.
