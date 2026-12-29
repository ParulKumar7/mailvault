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

## Style

Python 3.13, standard library first, small functions, plain error messages that tell the user what to do next.
TypeScript in strict mode, accessible markup (labels, roles, keyboard support).
