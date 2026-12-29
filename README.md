<p align="center">
  <img src="docs/media/banner.png" alt="MailVault: free up Gmail space, keep every email" width="100%">
</p>

<p align="center">
  <b>Remove heavy attachments from Gmail, keep the emails, and keep a verified backup of every original on your own PC.</b>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="docs/GOOGLE_SETUP.md">Google setup</a> ·
  <a href="#keep-your-files-in-google-drive">Google Drive</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#safety">Safety</a> ·
  <a href="#faq">FAQ</a> ·
  <a href="#command-line">Command line</a> ·
  <a href="CONTRIBUTING.md">Contributing</a>
</p>

<p align="center">
  <img alt="Platform: Windows" src="https://img.shields.io/badge/platform-Windows%2010%2F11-0f172b">
  <img alt="Python 3.13" src="https://img.shields.io/badge/python-3.13-3776ab">
  <img alt="React 19" src="https://img.shields.io/badge/dashboard-React%2019-149eca">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-green">
</p>

---

Gmail full? Large attachments are often the reason. MailVault takes the big files out of your emails but **leaves the
emails themselves in Gmail**, in the same conversations. Before it changes anything, it saves a complete copy of each
email on your PC, so you can put it back later. If you like, the files can move to your **Google Drive**, with links to
them in the email.

How it works:

1. See which attachments use the most space.
2. Choose what to remove, and check the preview.
3. Confirm. MailVault backs up each email, removes its attachments and moves the original to Gmail's Trash.
   The space is freed when Trash is emptied.

<p align="center">
  <img src="docs/media/demo.gif" alt="Demo: browse attachments, preview, confirm, progress, restore" width="85%">
</p>

## Is it for me?

**Yes, if** you use Gmail on a Windows 10 or 11 PC, and you are comfortable following a one-time setup guide.

**What you need:** two free programs (Python and Node.js), and a free Google "client file". That
file is like a key that lets your own copy of MailVault talk to your Gmail. The
[setup guide](docs/GOOGLE_SETUP.md) shows how to make one.

**Your privacy:** there is no MailVault server or account. Your mail travels only between your PC and Google.

## Keep your files in Google Drive

You don't have to choose between a full mailbox and losing quick access to your files. MailVault can move attachments
to your own Google Drive and put links to them in the email.

<p align="center">
  <img src="docs/media/drive-links.png" alt="The same email before, with two attachments, and after, with Google Drive links in their place" width="85%">
</p>

- The files stay one click away, right in the email, on your phone or any computer.
- They go into one folder, "MailVault attachments", so big files are easy to find and sort out.
- They stay private to you. MailVault can only see files it created, not the rest of your Drive.
- Each upload is checked, and your PC still keeps the full original email.
- If you delete a file from Drive by mistake, pick your own copy of it and MailVault repairs the link.

**About storage:** Gmail and Drive share the same Google storage, so moving files to Drive tidies your mailbox but does
not free space until you delete files there. To free space right away, remove attachments without links or keep them in
a folder on your PC.

To turn it on, open **Settings** and choose **Connect Google Drive**. It needs one extra step in your Google project;
see [Google Drive setup](docs/GOOGLE_SETUP.md#optional-google-drive).

## Features

- Find every attachment that can be removed, see the total size, and clear them after one confirmation.
- Or pick files yourself, filtered by type, size, sender, age or name.
- Move attachments to your own Google Drive and link them from the email.
- Save attachments to your PC without changing anything in Gmail.
- Put an original email back, undo a whole batch, or bring an email back even after Trash was emptied.
- Signed or encrypted mail and common legal and financial emails are skipped, along with any senders, subjects or
  labels you list.
- Use several Gmail accounts, in a light or dark theme.

## Screenshots

| Overview | Attachment browser |
| --- | --- |
| ![Overview in the dark theme](docs/screenshots/overview.png) | ![Attachment browser](docs/screenshots/attachments.png) |
| **Free up space: preview** | **Restore** |
| ![Free up space plan](docs/screenshots/cleanup-plan.png) | ![Restore centre](docs/screenshots/restore.png) |
| **Google Drive option** | **Rebuild Drive links** |
| ![Choosing Google Drive for removed attachments](docs/screenshots/drive.png) | ![Rebuild Drive links tool](docs/screenshots/relink.png) |

All screenshots use synthetic data from the test suite.

## Quick start

1. **Install two free programs**, if you don't have them:
   - [Python 3.13](https://www.python.org/downloads/)
   - [Node.js](https://nodejs.org/) 22.12 or newer (used once, to build the dashboard)

2. **Download MailVault.** At the top of this page choose **Code → Download ZIP**, then right-click the file and
   choose **Extract All**. If you use git:

   ```powershell
   git clone https://github.com/ParulKumar7/mailvault.git
   ```

3. **Create your Google client file** with the [setup guide](docs/GOOGLE_SETUP.md). Put the downloaded
   `client_secret_….json` file in the MailVault folder, next to `MailVault.bat`. Keep it private.

4. **Double-click `MailVault.bat`.** The first start takes a few minutes while it installs what it needs. Your
   browser then opens; click **Sign in with Google**.

5. **Press Free up space**, check the preview and confirm. When you are happy with the result, empty Gmail's Trash.
   (Google also empties it by itself after 30 days.)

Keep the black console window open while you use MailVault; closing it stops the app. Next time, just double-click
`MailVault.bat` again.

<details>
<summary>Launcher options</summary>

```powershell
.\MailVault.bat -Check            # verify the setup without starting
.\MailVault.bat -CreateShortcut   # add a Desktop shortcut
.\MailVault.bat -Port 8766        # use another port
```

MailVault only runs on Windows, because it uses Windows to encrypt your Google sign-in. Its Python packages go into
a private `.venv` folder; nothing is installed system-wide.

</details>

## How it works

In short: download the original, save and check the backup, put a copy without attachments into the same
conversation, and only then move the original to Trash.

```mermaid
flowchart LR
    A[Find mail with attachments] --> B[Download full original]
    B --> C[Save .eml + SHA-256<br/>re-read and verify]
    C --> D{Drive links?}
    D -- yes --> E[Upload files to private<br/>Drive folder, verify MD5]
    D -- no --> F
    E --> F[Insert stripped copy into<br/>the same conversation]
    F --> G[Copy labels, verify copy]
    G --> H[Move original to Gmail Trash]
```

<details>
<summary>Technical details</summary>

Every step is written to a local journal (`operations.sqlite3`) before it happens, so an interrupted run can be
resumed or undone. `messages.insert` is never retried automatically (a lost response could create a duplicate); a
stuck operation is reconciled through an invisible operation header instead.

```text
mailvault/
  cli.py, accounts.py, auth.py, tools.py    command line, account folders, Google sign-in
  gmail/      finding mail, removing attachments, skip rules
  storage/    backups, history, search index, local and Drive storage
  web/        local web server and sign-in session
frontend/     dashboard (React, TypeScript, Vite)
scripts/      build a shareable zip, run a demo with a fake Gmail
tests/        Python tests
site/         home page and privacy policy
```

Why each step works the way it does (and what was tested live against Gmail) is in [docs/DESIGN.md](docs/DESIGN.md).

</details>

## Safety

MailVault saves the original email on your PC and checks that copy before it touches Gmail. It then moves the original
to Trash. It never deletes mail permanently, and you decide when to empty Trash.

From the dashboard, a run removes only what its preview showed, and you confirm the account first.

The dashboard is only reachable from your own PC. It opens with a one-time link and locks after 30 minutes without
use, or 8 hours in total. Your Google sign-in is encrypted by Windows and forgotten after 30 days; **Disconnect** also
asks Google to remove its access. There is no telemetry.

The rules for sensitive mail look for common legal and financial terms, so they can miss things. Try MailVault on a
test account first and read the preview. To report a vulnerability, see [SECURITY.md](SECURITY.md).

## FAQ

**Why do I need my own Google client file?** MailVault is a local app, and Google requires every app that reads
Gmail to have an OAuth client. Shipping one shared client in a public repository would let anyone impersonate it,
and Gmail's `gmail.modify` scope is "restricted", so a shared public app would need Google's full verification.
Your own client keeps you in control.

**Why does Gmail still show the same storage?** The originals are in Trash, which still counts. Empty Trash (or wait
30 days). With Drive links, the files now count in Drive.

**My sign-in stopped working after a week.** While your Google app is External and in *Testing*, Google expires
sign-ins after 7 days. Sign in again, or publish the app (see the setup guide). MailVault also forgets saved
connections on its own after 30 days (Gmail) and 7 days (Drive).

**Can I get an original back after Trash was emptied?** Yes, from the local archive: Restore → **Re-insert from archive**.

## Command line

<details>
<summary>For advanced users: run MailVault from PowerShell</summary>

Almost everything in the dashboard is also available from the CLI (Rebuild Drive links is dashboard-only). It uses the `.venv` that the first `MailVault.bat` run
creates (or create it as in [Development](#development)) and the same `.mailvault` home folder. An account
signed in through the dashboard is already registered; otherwise register it once with `account-add`. Close the
dashboard before running commands that change Gmail: both share one lock.

```powershell
$py = ".venv\Scripts\python.exe"
$client = (Get-ChildItem client_secret*.json).FullName
& $py -m mailvault --home .mailvault account-add you@example.com                    # once, if not signed in via the dashboard
& $py -m mailvault --home .mailvault --account you@example.com --credentials $client connect
& $py -m mailvault --home .mailvault --account you@example.com cleanup              # preview
& $py -m mailvault --home .mailvault --account you@example.com cleanup --apply      # do it
& $py -m mailvault --home .mailvault --account you@example.com pending
& $py -m mailvault --home .mailvault --account you@example.com undo OPERATION_ID --apply
& $py -m mailvault --help                                                          # every command
```

The first `connect` needs `--credentials`; later Gmail commands reuse the saved sign-in. Archive commands work
offline. `cleanup --apply` checks the mailbox again and applies the same rules, so it can include mail that arrived
after the preview; the dashboard's **Free up space** removes only what its preview showed.

<details>
<summary>All commands</summary>

| Area | Commands |
| --- | --- |
| Find and measure | `search QUERY`, `scan [--query Q] [--limit N] [--report-dir DIR]`, `duplicates`, `trash-report` |
| Remove | `cleanup [--apply] [--links] [--store local\|drive] [--types ...] [--older-than-days N]`, `optimize ID [--apply]`, `batch QUERY [--apply]`, `thread THREAD_ID [--apply]` |
| Back up and restore | `backup ID`, `restore REPLACEMENT_ID ORIGINAL_ID [--apply]`, `undo OPERATION_ID [--apply]`, `undo-all [--apply]`, `reinsert ID [--apply]`, `pending`, `resume ID [--apply] [--retry-insert]` |
| Archive (offline) | `archive-list`, `archive-rebuild`, `archive-search`, `archive-show ID`, `attachment-export ID PART FILE`, `export ID FILE`, `verify ID`, `verify-all`, `audit` |
| Bundles | `bundle-export DIR [--encrypt]`, `bundle-verify DIR`, `bundle-import DIR` |
| Accounts and access | `account-add EMAIL`, `accounts`, `connect`, `disconnect`, `drive-connect`, `drive-disconnect`, `rules [--file F]`, `download DEST.zip --item ID[:PART,PART]` |
| Scheduling | `schedule-command DIR` (prints a Task Scheduler line; never installs it) |

</details>

</details>

## Sharing your copy

<details>
<summary>Build a zip that runs without installing Python or Node.js</summary>

You can build a zip that includes its own Python, so other people can run your copy without installing anything:

```powershell
npm --prefix frontend ci; npm --prefix frontend run build
.venv\Scripts\python.exe scripts\make_package.py                        # package\MailVault.zip, no Google client file
.venv\Scripts\python.exe scripts\make_package.py --with-client-secret   # package\MailVault-private.zip, includes yours
```

By default the zip has no Google client file: each recipient creates their own with the setup guide and drops it
next to `MailVault.bat`. With `--with-client-secret`, everyone who uses the zip signs in through **your** Google
Cloud project, so they must be your test users or the app must be published (they then see "Google hasn't verified
this app"; unverified apps are limited to 100 users). Read
[Sharing with other people](docs/GOOGLE_SETUP.md#sharing-with-other-people) first, and never put a client file in
a public download or repository.

</details>

## Development

<details>
<summary>Set up, test and build from source</summary>

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests      # Python tests (fake Gmail, no network)
npm --prefix frontend ci
npm --prefix frontend run build
npm --prefix frontend test       # dashboard flows in Microsoft Edge (Playwright, mocked API); refreshes docs/screenshots
.venv\Scripts\python.exe scripts\demo_server.py 8777                   # real server against an in-memory fake Gmail
```

The tests never contact Google. See [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

</details>

## License

[MIT](LICENSE). MailVault is not affiliated with or endorsed by Google. Gmail and Google Drive are trademarks of Google LLC.
