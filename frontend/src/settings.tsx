import { useEffect, useState } from 'react';
import { request, selected } from './api';
import type { AccountEntry, Permissions, Session } from './api';
import { useConfirm } from './ui';

const ruleFields = [
  ['senders', 'Sender addresses'],
  ['domains', 'Sender domains'],
  ['subjects', 'Subject phrases'],
  ['labels', 'Gmail label IDs'],
] as const;
type Rules = Record<(typeof ruleFields)[number][0], string[]>;

interface Props {
  token: string;
  busy: boolean;
  session: Session | null;
  accounts: AccountEntry[];
  work: (action: () => Promise<void>) => Promise<void>;
  setNotice: (text: string) => void;
  setSession: (session: Session) => void;
  setAccounts: (list: AccountEntry[]) => void;
  switchAccount: (email: string) => Promise<void>;
  lockNow: () => Promise<void>;
  signIn: () => Promise<void>;
}

export function Settings({
  token,
  busy,
  session,
  accounts,
  work,
  setNotice,
  setSession,
  setAccounts,
  switchAccount,
  lockNow,
  signIn,
}: Props) {
  const [rules, setRules] = useState<Record<keyof Rules, string> | null>(null);
  const [permissions, setPermissions] = useState<Permissions | null>(null);
  const [newAccount, setNewAccount] = useState({ email: '', folder: '', archive: '' });
  const { ask, dialog } = useConfirm();
  const account = session?.account ?? '';

  useEffect(() => {
    void work(async () => {
      const existing = await request<Rules>('/api/rules', token);
      setRules({
        senders: existing.senders.join('\n'),
        domains: existing.domains.join('\n'),
        subjects: existing.subjects.join('\n'),
        labels: existing.labels.join('\n'),
      });
      setPermissions(await request<Permissions>('/api/permissions', token));
    });
  }, []);

  async function removeAccount(item: AccountEntry) {
    const ok = await ask({
      title: `Remove ${item.email}?`,
      danger: true,
      confirm: 'Remove account',
      body: (
        <p>
          This signs {item.email} out of MailVault and takes it off this list. Backups already saved on this PC are not
          deleted, and nothing in Gmail changes.
        </p>
      ),
    });
    if (!ok) return;
    void work(async () => {
      const result = await request<{ kept_folder: string | null }>('/api/accounts/remove', token, {
        email: item.email,
      });
      const rest = accounts.filter(entry => entry.email !== item.email);
      if (item.email === account) {
        selected.email = rest[0]?.email ?? '';
      }
      const next = await request<Session>('/api/session');
      setAccounts(await request<AccountEntry[]>('/api/accounts', next.token));
      setSession(next);
      setNotice(
        result.kept_folder
          ? `${item.email} removed. Its backups stay in ${result.kept_folder}.`
          : `${item.email} removed.`,
      );
    });
  }

  async function disconnect(kind: 'gmail' | 'drive') {
    const gmail = kind === 'gmail';
    const ok = await ask({
      title: `${gmail ? 'Disconnect Gmail' : 'Disconnect Google Drive'} for ${account}?`,
      danger: true,
      confirm: 'Disconnect',
      body: (
        <p>
          {gmail
            ? "Revoke all of MailVault's access at Google (Gmail and Google Drive) and delete the saved connections? Backups and history are kept."
            : "Delete the saved Google Drive connection from this PC? Gmail stays connected and files already in Drive stay there. To remove all of MailVault's Google access, use Disconnect Gmail or myaccount.google.com/permissions."}
        </p>
      ),
    });
    if (!ok) return;
    void work(async () => {
      const result = await request<{ revoked: boolean }>(
        gmail ? '/api/disconnect' : '/api/drive/disconnect',
        token,
        {},
      );
      setSession(await request<Session>('/api/session'));
      setNotice(
        !gmail
          ? 'Google Drive disconnected on this PC. Gmail stays connected.'
          : result.revoked
            ? "Disconnected. MailVault's Gmail and Google Drive access was revoked at Google."
            : 'Saved connections deleted. Revoke access at myaccount.google.com/permissions if needed.',
      );
    });
  }

  return (
    <>
      <header className="page-header">
        <div>
          <h1>Settings</h1>
          <p className="lead">Accounts, connections and what MailVault is allowed to do.</p>
        </div>
        <button disabled={busy} onClick={() => void lockNow()}>
          Lock now
        </button>
      </header>

      <section className="card">
        <h2>Accounts on this PC</h2>
        <p>
          An account appears here only after you sign in to it with Google. Each account keeps its own folder with its
          own history, saved connection and backups. Removing an account signs it out and forgets it; backups already on
          disk are never deleted.
        </p>
        {accounts.map(item => (
          <div className="list-row" key={item.email}>
            <div>
              <strong>{item.email}</strong>
              <small>{item.connected ? 'Signed in to Gmail' : 'Not signed in'}</small>
              <small>Backups: {item.archive}</small>
            </div>
            <span className="badge">
              {item.email === account ? 'in use' : item.connected ? 'connected' : 'not connected'}
            </span>
            <div className="account-row-actions">
              {item.email !== account && (
                <button disabled={busy} onClick={() => void switchAccount(item.email)}>
                  Switch to this account
                </button>
              )}
              {item.email === account && session?.connection_state && session.connection_state !== 'none' && (
                <button disabled={busy} onClick={() => void disconnect('gmail')}>
                  Sign out
                </button>
              )}
              <button className="destructive-outline" disabled={busy} onClick={() => void removeAccount(item)}>
                Remove account
              </button>
            </div>
          </div>
        ))}
        <div className="actions">
          <button className="primary" disabled={busy} onClick={() => void signIn()}>
            Sign in with another Google account
          </button>
        </div>
        <details>
          <summary>Add by address, with your own folders</summary>
          <form
            className="field-row add-account"
            onSubmit={event => {
              event.preventDefault();
              void work(async () => {
                const previous = selected.email;
                const added = await request<AccountEntry>('/api/accounts', token, {
                  email: newAccount.email,
                  folder: newAccount.folder || null,
                  archive: newAccount.archive || null,
                });
                selected.email = added.email;
                try {
                  const next = await request<Session>('/api/session');
                  setNotice(`Opening Google sign-in for ${added.email}…`);
                  await request('/api/connect', next.token, {}); // the account is only kept if signing in works
                } catch (reason) {
                  // nothing is kept for an address that did not sign in
                  const back = await request<Session>('/api/session');
                  await request('/api/accounts/remove', back.token, { email: added.email }).catch(() => {});
                  selected.email = previous;
                  const restored = await request<Session>('/api/session');
                  setAccounts(await request<AccountEntry[]>('/api/accounts', restored.token));
                  setSession(restored);
                  throw new Error(
                    `Could not sign in to ${added.email}, so it was not added. ${reason instanceof Error ? reason.message : ''}`,
                  );
                }
                setNewAccount({ email: '', folder: '', archive: '' });
                const done = await request<Session>('/api/session');
                setAccounts(await request<AccountEntry[]>('/api/accounts', done.token));
                setSession(done);
                setNotice(`Signed in and switched to ${added.email}.`);
              });
            }}
          >
            <label className="field grow">
              Gmail address
              <input
                type="email"
                required
                value={newAccount.email}
                onChange={event => setNewAccount(old => ({ ...old, email: event.target.value }))}
              />
            </label>
            <label className="field grow">
              Folder (optional, full path)
              <input
                value={newAccount.folder}
                placeholder="D:\MailVault\work"
                onChange={event => setNewAccount(old => ({ ...old, folder: event.target.value }))}
              />
            </label>
            <label className="field grow">
              Backups folder (optional)
              <input
                value={newAccount.archive}
                placeholder="E:\MailVaultBackups"
                onChange={event => setNewAccount(old => ({ ...old, archive: event.target.value }))}
              />
            </label>
            <button disabled={busy}>Add and sign in</button>
          </form>
        </details>
      </section>

      <section className="card">
        <h2>Gmail connection</h2>
        <p>{account || 'Waiting for the local service'}</p>
        <div className="actions">
          <button
            className="primary"
            disabled={busy || !session || session.connection_saved}
            onClick={() =>
              void work(async () => {
                await request('/api/connect', token, {});
                setSession(await request<Session>('/api/session'));
                setNotice('Gmail account authorized.');
              })
            }
          >
            {session?.connection_saved
              ? 'Authorization saved'
              : session?.connection_state === 'expired'
                ? 'Reconnect Gmail'
                : 'Connect Gmail'}
          </button>
          {session?.connection_state && session.connection_state !== 'none' && (
            <button className="destructive-outline" disabled={busy} onClick={() => void disconnect('gmail')}>
              Disconnect Gmail
            </button>
          )}
        </div>
        <p className="muted">
          A saved connection is removed automatically after {session?.max_connection_days ?? 30} days. Use the account
          menu in the top bar to switch accounts.
        </p>
      </section>

      <section className="card">
        <h2>Google Drive (optional)</h2>
        <p>
          Lets MailVault keep removed attachments in a Google Drive folder named "MailVault attachments" and link to
          them from the email. This is a separate permission from Gmail.
        </p>
        <div className="actions">
          <button
            className="primary"
            disabled={busy || !session || session.drive_connected}
            onClick={() =>
              void work(async () => {
                await request('/api/drive/connect', token, {});
                setSession(await request<Session>('/api/session'));
                setNotice('Google Drive connected.');
              })
            }
          >
            {session?.drive_connected
              ? 'Google Drive connected'
              : session?.drive_state === 'expired'
                ? 'Reconnect Google Drive'
                : 'Connect Google Drive'}
          </button>
          {session?.drive_state && session.drive_state !== 'none' && (
            <button className="destructive-outline" disabled={busy} onClick={() => void disconnect('drive')}>
              Disconnect Google Drive
            </button>
          )}
        </div>
        <p className="muted">
          Google shows its own approval page in your browser; choose the same Google account. MailVault forgets the
          Drive connection after 7 days; reconnect it here when asked.
        </p>
      </section>

      {permissions && (
        <section className="card">
          <h2>What MailVault can do</h2>
          <p>
            {permissions.data_stays_on_this_pc ? 'Your mail and backups stay on this PC.' : 'Some data leaves this PC.'}{' '}
            Google Drive is {permissions.drive_connected ? 'connected' : 'not connected'}.
          </p>
          <div className="perm-grid">
            {permissions.scopes.map(scope => (
              <div className="perm" key={scope.name}>
                <h3>{scope.name}</h3>
                <strong className="small">Allows</strong>
                <ul>
                  {scope.allows.map(text => (
                    <li key={text}>{text}</li>
                  ))}
                </ul>
                <strong className="small">Does not allow</strong>
                <ul>
                  {scope.does_not_allow.map(text => (
                    <li key={text}>{text}</li>
                  ))}
                </ul>
              </div>
            ))}
          </div>
        </section>
      )}

      {rules && (
        <form
          className="card"
          onSubmit={event => {
            event.preventDefault();
            void work(async () => {
              await request('/api/rules', token, {
                senders: rules.senders.split('\n'),
                domains: rules.domains.split('\n'),
                subjects: rules.subjects.split('\n'),
                labels: rules.labels.split('\n'),
              });
              setNotice('Exclusions saved for this Gmail account.');
            });
          }}
        >
          <h2>Removal exclusions</h2>
          <p>
            Enter one value per line. MailVault also protects signed or encrypted emails and common legal or financial
            subjects and attachment names.
          </p>
          <div className="rule-grid">
            {ruleFields.map(([key, label]) => (
              <label className="field" key={key}>
                {label}
                <textarea
                  rows={4}
                  value={rules[key]}
                  onChange={event => setRules(old => old && { ...old, [key]: event.target.value })}
                />
              </label>
            ))}
          </div>
          <button className="primary" disabled={busy}>
            Save exclusions
          </button>
        </form>
      )}
      {dialog}
    </>
  );
}
