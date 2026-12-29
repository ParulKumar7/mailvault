# Contributing

Thanks for helping. MailVault changes real mailboxes, so please be careful with anything that could lose mail.

## Set up

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
npm --prefix frontend ci
npm --prefix frontend run build
```

You need your own Google OAuth client only for live use ([docs/GOOGLE_SETUP.md](docs/GOOGLE_SETUP.md)); the tests
use a fake Gmail and never contact Google.

To try the dashboard without a Google account, run the real server against an in-memory fake Gmail:

```powershell
.venv\Scripts\python.exe scripts\demo_server.py 8777
```

You need Windows, Python 3.13, Node.js 22.12 or newer, and Microsoft Edge for the dashboard test.

## Where things are

```text
mailvault/
  cli.py, accounts.py, auth.py, tools.py    command line, account folders, Google sign-in
  gmail/      finding mail, removing attachments, skip rules
  storage/    backups, history, search index, local and Drive storage
  web/        local web server and sign-in session
frontend/     dashboard (React, TypeScript, Vite)
scripts/      build a shareable zip, run a demo with a fake Gmail
tests/        Python tests by area: gmail, storage, web
site/         home page and privacy policy
```

## Before you open a pull request

```powershell
.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests
npm --prefix frontend run build
npm --prefix frontend test
```

- Add a regression test for every bug fix and a test for every new behaviour.
- Keep the safety order: save and verify the original locally, insert and verify the copy, and only then move the
  original to Trash. Never add permanent deletion or a wider Google scope without discussing it in an issue first.
- Anything that changes Gmail needs a preview and a confirmation that names the account.
- Explain new design rules in [docs/DESIGN.md](docs/DESIGN.md) and user-visible changes in
  [CHANGELOG.md](CHANGELOG.md).
- Test live only with a disposable Gmail account.
- Never commit credentials, tokens, `.mailvault/`, backups or real email content. Screenshots must use synthetic data
  (`npm --prefix frontend test` regenerates them from fixtures).

## Build a zip for other people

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

## Style

Python 3.13, standard library first, small functions, plain error messages that tell the user what to do next.
TypeScript in strict mode, accessible markup (labels, roles, keyboard support).
