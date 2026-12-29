import { Component, useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { createRoot } from 'react-dom/client';
import { hooks, request, selected, signInWithGoogle } from './api';
import type { AccountEntry, AttachmentsPage, Session, StorageInfo } from './api';
import { Attachments } from './attachments';
import { Cleanup } from './cleanup';
import { Restore } from './restore';
import { Settings } from './settings';
import { Tools } from './tools';
import {
  ActivityBar,
  CATEGORIES,
  Collapsible,
  FolderField,
  Icon,
  Logo,
  ScanStatus,
  ThemeToggle,
  Toast,
  bytes,
  categoryLabel,
} from './ui';
import './style.css';

const sections = ['Overview', 'Attachments', 'Free up space', 'Restore', 'Tools', 'Settings'] as const;
type Section = (typeof sections)[number];

function BackupCard({ token, enabled }: { token: string; enabled: boolean }) {
  const [folder, setFolder] = useState(() => localStorage.getItem('mv-backup-folder') ?? '');
  const [kinds, setKinds] = useState<string[]>([]); // empty = every type
  const [zipped, setZipped] = useState(true);
  const [running, setRunning] = useState(false);
  const [result, setResult] = useState<{
    files: number;
    bytes: number;
    emails: number;
    cancelled: boolean;
    folder: string;
    output_count: number;
  } | null>(null);
  const [problem, setProblem] = useState('');
  const toggle = (name: string) =>
    setKinds(old => (old.includes(name) ? old.filter(item => item !== name) : [...old, name]));
  async function start(only?: string[]) {
    const chosen = only ?? kinds;
    setRunning(true);
    setResult(null);
    setProblem('');
    localStorage.setItem('mv-backup-folder', folder.trim());
    try {
      setResult(
        await request('/api/backup/attachments', token, {
          folder: folder.trim(),
          zip: zipped,
          kinds: chosen.length ? chosen : null,
        }),
      );
    } catch (reason) {
      setProblem(reason instanceof Error ? reason.message : 'The backup failed.');
    } finally {
      setRunning(false);
    }
  }
  return (
    <Collapsible title="Back up your attachments" className="backup-card">
      <p>
        Save a copy of your attachments on this PC without changing anything in Gmail. Pick a folder, choose what to
        include, and MailVault writes ZIP files there.
      </p>
      <FolderField token={token} label="Save to this folder" value={folder} disabled={running} onChange={setFolder} />
      <fieldset className="kinds" disabled={running}>
        <legend>What to include (none ticked = everything)</legend>
        {CATEGORIES.map(name => (
          <label className="check" key={name}>
            <input type="checkbox" checked={kinds.includes(name)} onChange={() => toggle(name)} />
            {categoryLabel(name)}
          </label>
        ))}
      </fieldset>
      <label className="check">
        <input
          type="checkbox"
          checked={zipped}
          disabled={running}
          onChange={event => setZipped(event.target.checked)}
        />
        Put them in ZIP files (otherwise one plain folder per email)
      </label>
      <div className="actions">
        <button className="primary" disabled={!enabled || running || !folder.trim()} onClick={() => void start()}>
          Download all attachments
        </button>
        <button
          disabled={!enabled || running || !folder.trim()}
          onClick={() => {
            setKinds(['audio']);
            void start(['audio']);
          }}
        >
          Download audio attachments
        </button>
        {result && (
          <button
            type="button"
            onClick={() => void request('/api/open-folder', token, { folder: result.folder }).catch(() => {})}
          >
            Open folder
          </button>
        )}
      </div>
      <ScanStatus
        token={token}
        running={running}
        verb="Checked"
        onCancel={() => void request('/api/cleanup/cancel', token, {}).catch(() => {})}
      />
      {problem && (
        <p className="feedback error" role="alert">
          {problem}
        </p>
      )}
      {result && (
        <p className="feedback" role="status">
          {result.cancelled ? 'Stopped. ' : 'Done. '}Saved {result.files.toLocaleString()} file
          {result.files === 1 ? '' : 's'} ({bytes(result.bytes)}) from {result.emails.toLocaleString()} email
          {result.emails === 1 ? '' : 's'} to {result.folder}.
        </p>
      )}
    </Collapsible>
  );
}

function Overview({ token, enabled, go }: { token: string; enabled: boolean; go: (section: Section) => void }) {
  const [totals, setTotals] = useState<AttachmentsPage['totals'] | null>(null);
  const [storage, setStorage] = useState<StorageInfo | null>(null);
  const [error, setError] = useState('');
  const [checked, setChecked] = useState(0);
  const [cursor, setCursor] = useState<string | null>(null);
  const [scanning, setScanning] = useState(false);
  const latest = useRef(0);
  // Gmail cannot total attachments in one call, so the overview adds up pages of emails ("Scan more" continues).
  function scan(from: string | null) {
    setScanning(true);
    setError('');
    const mine = ++latest.current; // a slow older answer must not overwrite a newer scan
    request<AttachmentsPage & { messages_fetched?: number }>(
      `/api/attachments?limit=500${from ? `&cursor=${encodeURIComponent(from)}` : ''}`,
      token,
    )
      .then(page => {
        if (mine !== latest.current) return;
        setTotals(previous => {
          const merged: NonNullable<typeof previous> = from ? { ...(previous ?? {}) } : {};
          for (const [name, item] of Object.entries(page.totals ?? {})) {
            const old = merged[name] ?? { count: 0, bytes: 0, eligible_bytes: 0 };
            merged[name] = {
              count: old.count + item.count,
              bytes: old.bytes + item.bytes,
              eligible_bytes: old.eligible_bytes + item.eligible_bytes,
            };
          }
          return merged;
        });
        setChecked(previous => (from ? previous : 0) + (page.messages_fetched ?? 0));
        setCursor(page.next_cursor ?? null);
      })
      .catch(reason => {
        if (mine === latest.current) setError(String(reason.message ?? reason));
      })
      .finally(() => {
        if (mine === latest.current) setScanning(false);
      });
  }
  useEffect(() => {
    if (!enabled) return;
    scan(null);
    request<StorageInfo>('/api/storage', token)
      .then(setStorage)
      .catch(() => {});
  }, [enabled, token]);
  const list = Object.entries(totals ?? {}).sort((a, b) => b[1].bytes - a[1].bytes);
  const sum = (key: 'count' | 'bytes' | 'eligible_bytes') => list.reduce((total, [, item]) => total + item[key], 0);
  const total = sum('bytes');
  return (
    <>
      <header className="hero">
        <h1>Free up Gmail space, keep every email</h1>
        <p className="lead">
          Remove the heavy files, keep the emails. Every original stays safe in a local archive on this PC.
        </p>
        <p className="reassure">Keeps the sender, date and conversation. Free, runs on this PC, no account.</p>
        <div className="actions">
          <button className="primary pill" onClick={() => go('Attachments')}>
            Browse attachments
          </button>
          <button
            className="pill"
            onClick={() => document.getElementById('backup')?.scrollIntoView({ behavior: 'smooth' })}
          >
            Back up attachments
          </button>
          <button className="pill" onClick={() => go('Free up space')}>
            Free up space
          </button>
        </div>
      </header>
      {!enabled && (
        <section className="card">
          <h2>Connect your Gmail account</h2>
          <p>Connect in Settings to see how much space your attachments use.</p>
          <button className="primary" onClick={() => go('Settings')}>
            Open Settings
          </button>
        </section>
      )}
      <div id="backup">
        <BackupCard token={token} enabled={enabled} />
      </div>
      {error && (
        <p className="feedback error" role="alert">
          {error}
        </p>
      )}
      {enabled && !totals && !error && (
        <p className="muted" role="status">
          Loading overview…
        </p>
      )}
      {totals && (
        <>
          <div className="stats">
            {(
              [
                ['Attachments', sum('count').toLocaleString()],
                ['Total size', bytes(total)],
                ['Can be removed', bytes(sum('eligible_bytes'))],
                ['In Trash', storage ? bytes(storage.estimated_trash_bytes) : '…'],
              ] as const
            ).map(([label, value]) => (
              <section className="card stat" key={label}>
                <span className="muted">{label}</span>
                <strong>{value}</strong>
              </section>
            ))}
          </div>
          <Collapsible title="Storage by category">
            {total > 0 ? (
              <div
                className="segbar"
                role="img"
                aria-label={`Storage by category: ${list.map(([name, item]) => `${categoryLabel(name)} ${bytes(item.bytes)}`).join(', ')}`}
              >
                {list
                  .filter(([, item]) => item.bytes > 0)
                  .map(([name, item]) => (
                    <span
                      key={name}
                      className={`seg c${Math.max(0, CATEGORIES.indexOf(name as never))}`}
                      style={{ flexGrow: item.bytes }}
                    />
                  ))}
              </div>
            ) : (
              <p className="empty">No attachments found.</p>
            )}
            <ul className="legend">
              {list.map(([name, item]) => (
                <li key={name}>
                  <span className={`swatch c${Math.max(0, CATEGORIES.indexOf(name as never))}`} />
                  <Icon name={name} size={15} />
                  <span>{categoryLabel(name)}</span>
                  <strong>{bytes(item.bytes)}</strong>
                  <span className="muted">
                    {item.count.toLocaleString()} {item.count === 1 ? 'file' : 'files'}
                  </span>
                </li>
              ))}
            </ul>
            {totals && (
              <p className="note" role="status">
                {cursor
                  ? `Based on the ${checked.toLocaleString()} newest emails with attachments checked so far; more exist.`
                  : `Based on all ${checked.toLocaleString()} emails with attachments.`}
                {cursor && (
                  <>
                    {' '}
                    <button type="button" className="link" disabled={scanning} onClick={() => scan(cursor)}>
                      {scanning ? 'Scanning…' : 'Scan more'}
                    </button>
                  </>
                )}
              </p>
            )}
            <p className="note">{storage?.explain || 'Space is freed only after you empty Trash in Gmail.'}</p>
            {storage?.explain && !/empty/i.test(storage.explain) && (
              <p className="note">Space is freed only after you empty Trash in Gmail.</p>
            )}
          </Collapsible>
        </>
      )}
    </>
  );
}

function App() {
  const [section, setSection] = useState<Section>('Overview');
  const [session, setSession] = useState<Session | null>(null);
  const [accounts, setAccounts] = useState<AccountEntry[]>([]);
  const [locked, setLocked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const token = session?.token ?? '';
  const working = useRef(false);

  async function work(action: () => Promise<void>) {
    if (working.current) return; // ignore a second click before the disabled state renders
    working.current = true;
    setBusy(true);
    setError('');
    try {
      await action();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'The request failed.');
    } finally {
      working.current = false;
      setBusy(false);
    }
  }

  useEffect(() => {
    hooks.onLocked = () => setLocked(true);
    void work(async () => {
      let first = await request<Session>('/api/session');
      const list = await request<AccountEntry[]>('/api/accounts', first.token);
      const remembered = window.localStorage.getItem('mailvault.account');
      if (remembered && remembered !== first.account && list.some(item => item.email === remembered)) {
        selected.email = remembered;
        first = await request<Session>('/api/session');
      }
      selected.email = first.account ?? '';
      setAccounts(list);
      setSession(first);
    });
  }, []);

  function signIn() {
    return work(async () => {
      setNotice('A Google sign-in tab opened. Choose your Google account there, then come back to this tab.');
      const result = await signInWithGoogle(token);
      const next = await request<Session>('/api/session');
      setAccounts(await request<AccountEntry[]>('/api/accounts', next.token));
      setSession(next);
      setSection('Overview');
      setNotice(
        `Signed in as ${result.email}. To keep removed attachments in Google Drive, connect Drive in Settings.`,
      );
    });
  }

  function lockNow() {
    return work(async () => {
      await request('/api/logout', token, {});
      setLocked(true);
    });
  }

  function switchAccount(email: string) {
    return work(async () => {
      selected.email = email;
      window.localStorage.setItem('mailvault.account', email);
      const next = await request<Session>('/api/session');
      setAccounts(await request<AccountEntry[]>('/api/accounts', next.token));
      setSession(next);
      setSection('Overview');
      setNotice(`Switched to ${email}.`);
    });
  }

  function go(next: Section) {
    setSection(next);
    setError('');
    setNotice('');
  }

  if (locked) {
    return (
      <main className="locked">
        <section className="card empty">
          <h1>MailVault is locked</h1>
          <p>
            For your safety the session ends after inactivity, after a maximum time, or when you lock it. If MailVault
            was closed or restarted, this tab is out of date: close it and reopen MailVault (Desktop shortcut or
            MailVault.bat) to get a fresh sign-in link. A link that was already used will not work again.
          </p>
        </section>
      </main>
    );
  }

  if (session?.no_accounts) {
    return (
      <main className="locked">
        <section className="card empty welcome">
          <div className="brand">
            <Logo />
            <span>MailVault</span>
          </div>
          <h1>Welcome to MailVault</h1>
          <p>
            Sign in with the Google account whose Gmail you want to clean up. Everything MailVault saves stays on this
            PC.
          </p>
          <div className="actions">
            <button className="primary" disabled={busy} onClick={() => void signIn()}>
              Sign in with Google
            </button>
          </div>
          {error && (
            <p className="feedback error" role="alert">
              {error}
            </p>
          )}
          {notice && (
            <p className="feedback" role="status">
              {notice}
            </p>
          )}
          <details>
            <summary>Google says &ldquo;Google hasn&rsquo;t verified this app&rdquo;?</summary>
            <p>
              That is expected for this small, private tool. Click <strong>Advanced</strong>, then{' '}
              <strong>Go to MailVault (unsafe)</strong>, and allow access. MailVault talks only to Google from this PC;
              nothing goes to any other server.
            </p>
          </details>
        </section>
      </main>
    );
  }

  const enabled = !!session?.connection_saved && !session?.restart_needed;
  const account = session?.account ?? '';
  const page = `${account}`;

  return (
    <>
      <a className="skip" href="#content">
        Skip to content
      </a>
      <header className="topbar">
        <div className="topbar-inner">
          <div className="brand">
            <Logo />
            <span>MailVault</span>
          </div>
          <nav aria-label="Main navigation">
            <ul>
              {sections.map(name => (
                <li key={name}>
                  <button
                    type="button"
                    className="nav-link"
                    aria-current={name === section ? 'page' : undefined}
                    onClick={() => go(name)}
                  >
                    {name}
                  </button>
                </li>
              ))}
            </ul>
          </nav>
          <div className="topbar-right">
            {accounts.length > 0 && (
              <select
                className="account-select"
                aria-label="Account"
                value={account}
                disabled={busy}
                onChange={event => {
                  if (event.target.value === '__add__') go('Settings');
                  else void switchAccount(event.target.value);
                }}
              >
                {accounts.map(item => (
                  <option key={item.email} value={item.email}>
                    {item.email}
                  </option>
                ))}
                <option value="__add__">Add another account…</option>
              </select>
            )}
            <ThemeToggle />
          </div>
        </div>
      </header>
      <main id="content" tabIndex={-1}>
        {session?.restart_needed && (
          <p className="feedback error" role="alert">
            MailVault was updated while it was running, so this window uses old code. Close it and open MailVault.bat
            again.
          </p>
        )}
        <ActivityBar token={token} busy={busy} />
        {session && (
          <div key={page}>
            {section === 'Overview' && <Overview token={token} enabled={enabled} go={go} />}
            {section === 'Attachments' && (
              <Attachments
                token={token}
                account={account}
                enabled={enabled}
                driveConnected={!!session.drive_connected}
              />
            )}
            {section === 'Free up space' && (
              <Cleanup
                token={token}
                busy={busy}
                enabled={enabled}
                driveConnected={!!session.drive_connected}
                account={account}
                work={work}
                setNotice={setNotice}
              />
            )}
            {section === 'Restore' && (
              <Restore
                token={token}
                busy={busy}
                account={account}
                enabled={enabled}
                work={work}
                setNotice={setNotice}
              />
            )}
            {section === 'Tools' && <Tools token={token} busy={busy} work={work} setNotice={setNotice} />}
            {section === 'Settings' && (
              <Settings
                token={token}
                busy={busy}
                session={session}
                accounts={accounts}
                work={work}
                setNotice={setNotice}
                setSession={setSession}
                setAccounts={setAccounts}
                switchAccount={switchAccount}
                lockNow={lockNow}
                signIn={signIn}
              />
            )}
          </div>
        )}
      </main>
      <div className="toasts">
        {error && (
          <Toast kind="problem" onClose={() => setError('')}>
            {error}
          </Toast>
        )}
        {notice && !busy && <Toast onClose={() => setNotice('')}>{notice}</Toast>}
      </div>
    </>
  );
}

class Boundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed ? (
      <main className="locked">
        <section className="card empty">
          <h1>Something went wrong</h1>
          <p>The dashboard hit an unexpected error. Reload this page; if it keeps happening, restart MailVault.</p>
        </section>
      </main>
    ) : (
      this.props.children
    );
  }
}

createRoot(document.getElementById('root')!).render(
  <Boundary>
    <App />
  </Boundary>,
);
