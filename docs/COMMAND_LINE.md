# Command line

You don't need this page for normal use: `MailVault.bat` opens the dashboard.

## Launcher options

```powershell
.\MailVault.bat -Check            # verify the setup without starting
.\MailVault.bat -CreateShortcut   # add a Desktop shortcut
.\MailVault.bat -Port 8766        # use another port
```

## Run MailVault from PowerShell

Almost everything in the dashboard is also available from the CLI (Rebuild Drive links is dashboard-only). It uses the `.venv` that the first `MailVault.bat` run
creates (or create it as in [CONTRIBUTING](../CONTRIBUTING.md)) and the same `.mailvault` home folder. An account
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

## All commands

| Area | Commands |
| --- | --- |
| Find and measure | `search QUERY`, `scan [--query Q] [--limit N] [--report-dir DIR]`, `duplicates`, `trash-report` |
| Remove | `cleanup [--apply] [--links] [--store local\|drive] [--types ...] [--older-than-days N]`, `optimize ID [--apply]`, `batch QUERY [--apply]`, `thread THREAD_ID [--apply]` |
| Back up and restore | `backup ID`, `restore REPLACEMENT_ID ORIGINAL_ID [--apply]`, `undo OPERATION_ID [--apply]`, `undo-all [--apply]`, `reinsert ID [--apply]`, `pending`, `resume ID [--apply] [--retry-insert]` |
| Archive (offline) | `archive-list`, `archive-rebuild`, `archive-search`, `archive-show ID`, `attachment-export ID PART FILE`, `export ID FILE`, `verify ID`, `verify-all`, `audit` |
| Bundles | `bundle-export DIR [--encrypt]`, `bundle-verify DIR`, `bundle-import DIR` |
| Accounts and access | `account-add EMAIL`, `accounts`, `connect`, `disconnect`, `drive-connect`, `drive-disconnect`, `rules [--file F]`, `download DEST.zip --item ID[:PART,PART]` |
| Scheduling | `schedule-command DIR` (prints a Task Scheduler line; never installs it) |
