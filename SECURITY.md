# Security policy

MailVault handles Gmail access, so security reports are very welcome.

## Reporting a vulnerability

Please **do not open a public issue**. Use GitHub's private
[security advisory form](../../security/advisories/new) for this repository. Include the version or commit, the
steps to reproduce, and what an attacker could do. You should get a reply within 7 days.

## Scope

In scope: the local dashboard server (`mailvault/web/server.py`, sign-in link, session, Host/Origin checks), token storage
(`mailvault/auth.py`), path handling for archives, bundles and stores, MIME processing, and anything that could
change or lose mail without the user's confirmation.

Out of scope: problems that need an attacker who already runs code as the same Windows user, Google's own OAuth
screens, and the "unverified app" warning shown for self-created OAuth clients.

## Handling credentials

- Never attach `client_secret*.json`, `*.dpapi` token files, `.mailvault/` contents or `.eml` backups to an issue.
- If you committed a client file by mistake, delete the client in Google Cloud console → Google Auth Platform →
  Clients and create a new one; removing the file from git history is not enough.
