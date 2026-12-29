<p align="center">
  <img src="docs/media/banner.png" alt="MailVault: remove big attachments from Gmail, keep the emails" width="100%">
</p>

<p align="center"><b>Remove big attachments from Gmail. Keep the emails.</b><br>
Free, open source, and runs on your own Windows PC.</p>

<p align="center">
  <a href="#get-started">Get started</a> ·
  <a href="docs/GOOGLE_SETUP.md">Google setup</a> ·
  <a href="#keep-your-files-in-google-drive">Google Drive</a> ·
  <a href="#is-it-safe">Is it safe?</a> ·
  <a href="#questions">Questions</a>
</p>

<p align="center">
  <a href="https://github.com/ParulKumar7/mailvault/actions/workflows/ci.yml"><img src="https://github.com/ParulKumar7/mailvault/actions/workflows/ci.yml/badge.svg" alt="Tests"></a>
  <img src="https://img.shields.io/badge/Windows-10%20%7C%2011-0f172b" alt="Windows 10 and 11">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-0f172b" alt="MIT license"></a>
</p>

Gmail storage full? In Gmail, getting rid of an attachment means deleting the whole email. MailVault takes out only the
attachments and leaves the message in its conversation, with its sender, date and labels.

It saves the complete original on your PC first, so you can put it back. The space comes back once you empty Gmail's
Trash.

<p align="center">
  <img src="docs/media/demo.gif" alt="MailVault: find attachments, preview, confirm and restore" width="100%">
</p>

## What you get

- **Find and clear big attachments.** Filter by size, type or age, see how much space you will free, and remove them
  together. Or pick files one by one.
- **A backup before every change.** The full email is saved on your PC and checked first. You can undo, even after
  Gmail's Trash was emptied, as long as you keep the backup.
- **Private by design.** MailVault runs on your PC and talks only to Google. No subscription, no tracking, no MailVault
  server.
- **Google Drive links, if you want them.** Move attachments to your own Drive and open them from the email. (This tidies
  your mailbox; it does not free space by itself.)

## How it works

1. **Save.** MailVault downloads the full email to your PC and checks the saved file.
2. **Replace.** It adds a copy without the attachments to the same conversation. A short note lists what was removed; you
   can turn that off.
3. **Trash.** Only then does it move the original to Gmail's Trash. It never deletes mail permanently.

<table>
  <tr>
    <th width="50%">Pick attachments yourself</th>
    <th width="50%">Preview before anything changes</th>
  </tr>
  <tr>
    <td width="50%"><img src="docs/screenshots/readme-pick.png" alt="List of attachments sorted by size" width="100%"></td>
    <td width="50%"><img src="docs/screenshots/readme-preview.png" alt="Preview showing how much space will be freed" width="100%"></td>
  </tr>
</table>

Screenshots use made-up emails.

## Keep your files in Google Drive

MailVault can move attachments to a private folder in your own Google Drive and put links to them in the email.

<p align="center">
  <img src="docs/media/drive-links.png" alt="Illustration: an email with two attachments, and the same email with Google Drive links instead" width="85%">
</p>

- Your files stay one click away, on any device signed in to your Google account.
- They are together in one folder, so they are easy to sort through.
- MailVault can only see the Drive files it created, not the rest of your Drive.

**Good to know:** Gmail and Drive share the same storage, so this makes your mailbox tidier but does not free space until
you delete files from Drive. To free space, remove attachments without links or keep them in a folder on your PC.

This is optional and needs [one extra setup step](docs/GOOGLE_SETUP.md#optional-google-drive).

## Is it safe?

MailVault needs permission to read and change your mail, so it is fair to ask.

- **You stay in control.** You see a preview and confirm before anything is removed.
- **Your sign-in stays on your PC**, encrypted by Windows. The dashboard can only be opened from your own computer.
- **Some emails are skipped:** signed or encrypted mail, and common legal and financial mail such as invoices and
  contracts. These rules look for English words and can miss some, so read the preview. You can add your own.
- **Look after your backups.** They are ordinary, unencrypted files in the `.mailvault` folder inside the MailVault
  folder. Once Trash is emptied they are your only complete originals, so don't delete, move or rename that folder.
- **It is new.** It has automated tests, but has not been proven on very large mailboxes. Start with a few emails.

Found a security problem? See [SECURITY.md](SECURITY.md).

## Get started

You need Windows 10 or 11 and, the first time, some patience: the Google setup takes about 10 minutes.

1. **Install two free programs**, if you don't have them: [Python 3.13](https://www.python.org/downloads/) and
   [Node.js](https://nodejs.org/) 22.12 or newer.

2. **Download MailVault.** At the top of this page choose **Code → Download ZIP** and extract it to a folder where it can
   stay, for example `C:\MailVault`. Avoid folders that sync to the cloud, because your backups are stored there.

3. **Create your Google sign-in file** with the [setup guide](docs/GOOGLE_SETUP.md) and put it next to `MailVault.bat`.
   This registers your copy of MailVault with Google under your own account. Keep the file private.

4. **Double-click `MailVault.bat`.** The first start takes a few minutes. When your browser opens, click **Sign in with
   Google**. Google will say the app isn't verified: that is the one you just created. Keep the black window open while
   you use MailVault.

5. **Press Free up space**, check the preview and confirm. It handles up to 200 emails at a time; run it again for more.

6. **Empty Gmail's Trash** when you are happy with the result. Google also does this after 30 days.

With the usual Google setting, you sign in again about once a week.

## Questions

**Why do I have to create a Google sign-in file?** Google requires every app that reads Gmail to be registered. A shared
registration would need Google's full review and could be misused by others, so MailVault asks you to make your own. It is
free.

**Why hasn't my storage gone down?** The originals are still in Trash, which counts towards your storage. After you empty
it, Google can take a day or more to update the number. Files moved to Drive still count too.

**Can I get an original back after emptying Trash?** Yes, if you still have the backup: open **Restore** and choose
**Re-insert from archive**.

**Can I use more than one Gmail account?** Yes. Each account has its own backups and history.

**Does it work on a Mac or phone?** No, MailVault only runs on Windows.

## More

- [Command line](docs/COMMAND_LINE.md): everything from PowerShell, plus launcher options
- [Design notes](docs/DESIGN.md): how each step works and why
- [Contributing](CONTRIBUTING.md): set up, test and build from source
- [Changelog](CHANGELOG.md) · [Privacy policy](https://parulkumar7.github.io/mailvault/privacy.html)

[MIT license](LICENSE). MailVault is not affiliated with or endorsed by Google. Gmail and Google Drive are trademarks of
Google LLC.
