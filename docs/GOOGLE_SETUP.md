# Set up your own Google OAuth client

This page creates the "Google sign-in file" that MailVault needs. Google calls it an *OAuth client*. Follow the steps in
order; you don't need to understand every term.

MailVault does not ship with Google credentials. Every person or team that runs it creates their own Google Cloud
project and OAuth client. It is free and takes about 10 minutes. You need a Google account; it can be the same
Gmail account you want to clean up.

> **Never commit or publish your client file.** `client_secret*.json` is listed in `.gitignore`. A desktop client's
> secret is not a strong secret, but publishing it lets other apps pretend to be yours.

## 1. Create a project

1. Open the [Google Cloud console](https://console.cloud.google.com/) and sign in.
2. Click the project picker at the top → **New project**. Name it, for example, `MailVault`, and click **Create**.
3. Make sure the new project is selected in the project picker.

## 2. Enable the Gmail API

1. Open [APIs & Services → Library](https://console.cloud.google.com/apis/library).
2. Search for **Gmail API**, open it and click **Enable**.
3. Optional, only for Drive links: also enable **Google Drive API**.

## 3. Configure the consent screen (Google Auth Platform)

1. Open [Google Auth Platform](https://console.cloud.google.com/auth/overview) and click **Get started**.
2. **App information**: app name `MailVault` (or your own name), and your email as the user support email.
3. **Audience**: choose **External** (for a Google Workspace domain where only your organisation will use it,
   **Internal** is simpler: no test users and no verification).
4. **Contact information**: your email. Agree to the policy and click **Create**.
5. Do not upload a logo: a logo makes Google require brand verification.

## 4. Add the permissions MailVault uses

Open **Data access** → **Add or remove scopes**. Paste the scopes in "Manually add scopes", click **Add to table**,
then **Update** and **Save**.

| Scope | Needed for | Google's category |
| --- | --- | --- |
| `https://www.googleapis.com/auth/gmail.modify` | Reading mail, inserting the stripped copy, labels, moving originals to Trash. Cannot permanently delete. | Restricted |
| `https://www.googleapis.com/auth/drive.file` | Optional: Drive links. Only files MailVault creates. | Non-sensitive |

## 5. Add yourself as a test user

Skip this step for an **Internal** app. For an External app, open **Audience** → **Test users** → **Add users** and
add every Gmail address that will sign in to MailVault (up to 100). While the app is in **Testing**, only these
addresses can sign in.

## 6. Create the desktop client and download it

1. Open **Clients** → **Create client**.
2. Application type: **Desktop app**. Name: `MailVault desktop`. Click **Create**.
3. Click **Download JSON** in the dialog (or the download icon in the clients list).
4. Move the downloaded file (named `client_secret_<id>.apps.googleusercontent.com.json`) into the MailVault folder,
   next to `MailVault.bat`. Keep the `client_secret` prefix: the launcher looks for `client_secret*.json`.
   Keep exactly one such file there.

Now double-click `MailVault.bat` and click **Sign in with Google**. Google shows a warning that the app is not
verified (it is your own app): click **Continue**, tick the permission boxes and continue.

## Testing vs. production

| | Testing (default) | In production, unverified |
| --- | --- | --- |
| Who can sign in | Only listed test users | Any Google account, up to 100 users in total |
| Sign-in lifetime | **Google expires it after 7 days**; sign in again | Until revoked or invalidated by Google (for example after a password change) |
| Warning screen | "Google hasn't verified this app" | Same; users click **Advanced → Go to MailVault (unsafe)** |
| Requirements | None | Homepage and privacy policy URL on an authorised domain |

Independently of Google, MailVault forgets a saved Gmail connection after 30 days (`--max-connection-days`) and a
Drive connection after 7 days, so you sign in again then. For your own use, Testing is fine: you only sign in again
once a week. **Audience → Publish app** avoids that, but Google may first ask for a homepage and privacy policy. Internal (Workspace) apps have neither the 7-day expiry
nor the warning screen.

## Sharing with other people

If other people will sign in through *your* client (for example with a zip from `scripts/make_package.py`), you are the
app's publisher in Google's eyes:

- Publishing to production needs a public **homepage** and **privacy policy** on a domain you control. The
  [`site/`](../site) folder holds MailVault's own pages: in a fork, rewrite them to match what your copy does, put
  in your own contact address and links, and publish them (the `Pages` workflow publishes `site/` with GitHub
  Pages). Add the URLs under **Branding**, and the domain (for example `yourname.github.io`) under **Authorised
  domains**; Google must accept that domain for your project (it may ask you to verify it in Search Console, or you
  can use a custom domain of your own).
- If you only use MailVault yourself with your own client, you need none of this; ignore `site/`.
- An unverified app is limited to 100 users ever, and everyone sees the unverified-app warning.
- Removing the warning means Google's verification, which for a restricted scope such as `gmail.modify` is a
  longer review. Google may also require an annual third-party security assessment depending on how the app handles
  Gmail data; check [Google's restricted-scope verification page](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification)
  for the current rules. For small groups, it is simpler for each person to create their own client with this
  guide; `scripts/make_package.py` builds a zip without your client file by default.
- You are responsible for following the
  [Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy).

## Optional: Google Drive

1. Enable **Google Drive API** (step 2) and add the `drive.file` scope (step 4).
2. In MailVault open **Settings → Connect Google Drive** and approve the separate request.

MailVault stores the Gmail and Drive sign-ins separately and refuses a Drive sign-in that grants more than
`drive.file`. At Google they are one grant to your client, so **Disconnect Google Drive** only deletes the Drive
sign-in from your PC (Gmail keeps working), while **Disconnect Gmail** revokes MailVault's access at Google and
clears both.

## Troubleshooting

| Message | Fix |
| --- | --- |
| "Access blocked: … has not completed the Google verification process" (Error 403: access_denied) | The address is not a test user. Add it in **Audience → Test users**, or publish the app. |
| "Error 400: redirect_uri_mismatch" | The client is not a *Desktop app*. Create a new Desktop client and replace the JSON file. |
| "Gmail API has not been used in project … or it is disabled" | Enable the Gmail API in the same project as the client. |
| Sign-in worked, then fails after about a week (`invalid_grant`) | Testing-mode expiry. Settings → **Reconnect**, or publish the app. |
| "Put your Google OAuth desktop client file … in this folder" | The launcher found no `client_secret*.json` next to `MailVault.bat`. |
| Drive connect is refused for wider permissions | Remove other Drive scopes from the consent request; MailVault accepts only `drive.file`. |

To remove MailVault's access at any time, use **Disconnect Gmail** in Settings or
[myaccount.google.com/permissions](https://myaccount.google.com/permissions).
