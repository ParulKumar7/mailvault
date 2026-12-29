import { useRef, useState, useEffect } from 'react';
import { request } from './api';
import { FolderField, ScanStatus, bytes, useConfirm } from './ui';

interface Candidate {
  message_id: string;
  estimated_bytes_saved: number;
  note: boolean;
}
interface Plan {
  candidates: Candidate[];
  skipped: { id: string; reason: string }[];
  estimated_bytes_saved: number;
  nothing_to_remove: number;
  more_available?: boolean;
  by_type?: Record<string, number>;
  cancelled?: boolean;
  checked?: number;
  total?: number;
}
interface Result {
  id: string;
  state?: string;
  error?: string;
}

interface Props {
  token: string;
  busy: boolean;
  enabled: boolean;
  account: string;
  driveConnected?: boolean;
  work: (action: () => Promise<void>) => Promise<void>;
  setNotice: (text: string) => void;
}

const CHUNK = 10;
const KINDS = ['images', 'documents', 'spreadsheets', 'archives', 'video', 'audio', 'other'];
const cap = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);
const SIZES: [string, number][] = [
  ['Any size', 0],
  ['100 KB+', 100_000],
  ['1 MB+', 1_000_000],
  ['5 MB+', 5_000_000],
];
const AGES: [string, number][] = [
  ['Any age', 0],
  ['Older than 1 year', 365],
  ['Older than 2 years', 730],
  ['Older than 5 years', 1825],
];

export function Cleanup({ token, busy, enabled, account, driveConnected = false, work, setNotice }: Props) {
  const [note, setNote] = useState(true);
  const [links, setLinks] = useState(false);
  const [store, setStore] = useState<'local' | 'drive'>(driveConnected ? 'drive' : 'local'); // Drive when it is connected: its links open in Gmail on the web
  useEffect(() => {
    if (driveConnected) setStore('drive');
  }, [driveConnected]);
  const [folder, setFolder] = useState('');
  const useDrive = links && store === 'drive' && driveConnected;
  const storeValue = useDrive ? 'drive' : 'local';
  const [kinds, setKinds] = useState<string[]>(KINDS);
  const [minBytes, setMinBytes] = useState(0);
  const [age, setAge] = useState(0);
  const [plan, setPlan] = useState<Plan | null>(null);
  const [progress, setProgress] = useState<{ done: number; total: number } | null>(null);
  const [planning, setPlanning] = useState(false);
  const stop = useRef(false);
  const { ask, dialog } = useConfirm();
  const [summary, setSummary] = useState<{ completed: number; failed: Result[] } | null>(null);

  function findAttachments() {
    return work(async () => {
      setSummary(null);
      setPlanning(true);
      try {
        setPlan(
          await request<Plan>('/api/cleanup/plan', token, {
            limit: 200,
            note,
            links,
            store: storeValue,
            ...(!useDrive && links && folder.trim() ? { folder: folder.trim() } : {}),
            min_bytes: minBytes,
            older_than_days: age,
            kinds: kinds.length === KINDS.length ? null : kinds,
          }),
        );
      } finally {
        setPlanning(false);
      }
    });
  }

  async function run() {
    if (!plan || !plan.candidates.length) return;
    const items = plan.candidates.map(item => ({
      id: item.message_id,
      note: item.note,
      planned_bytes: item.estimated_bytes_saved,
    }));
    const ok = await ask({
      title: `Remove attachments from ${account}?`,
      confirm: 'Remove attachments',
      danger: true,
      body: (
        <>
          <p>
            Remove the attachments from <strong>{items.length} email(s)</strong> in {account} and keep the emails?
          </p>
          <p>Each original is saved to your local archive first and then kept in Gmail Trash, so you can restore it.</p>
          {links && !useDrive && (
            <p>
              <strong>Links go to a folder on this PC</strong> (file:// addresses). Gmail on the web cannot open them;
              they work in desktop mail apps and Explorer. Choose Google Drive for links that open from Gmail.
            </p>
          )}
          {links && useDrive && (
            <p>
              The attachments are uploaded to the "MailVault attachments" folder in your Google Drive (private to you)
              and linked in each email. If an upload fails, nothing is removed and the run stops.
            </p>
          )}
        </>
      ),
    });
    if (!ok) return;
    stop.current = false;
    return work(async () => {
      let completed = 0;
      const failed: Result[] = [];
      setProgress({ done: 0, total: items.length });
      try {
        for (let start = 0; start < items.length; start += CHUNK) {
          if (stop.current) break;
          const chunk = items.slice(start, start + CHUNK);
          const { results } = await request<{ results: Result[] }>('/api/cleanup/run', token, {
            items: chunk,
            links,
            store: storeValue,
            ...(!useDrive && links && folder.trim() ? { folder: folder.trim() } : {}),
            min_bytes: minBytes,
            kinds: kinds.length === KINDS.length ? null : kinds,
          });
          completed += results.filter(item => item.state === 'complete').length;
          const problems = results.filter(item => item.error || (item.state && item.state !== 'complete'));
          failed.push(...problems);
          setProgress({ done: Math.min(start + CHUNK, items.length), total: items.length });
          if (problems.length) break; // stop at the first problem; nothing else is touched
        }
      } catch (reason) {
        // Show the reason right here, next to the "0 cleaned" line, not only in the page banner.
        failed.push({ id: 'The run', error: reason instanceof Error ? reason.message : String(reason) } as Result);
        throw reason;
      } finally {
        // Also on a network error: drop the stale plan so finished emails are not re-submitted.
        setProgress(null);
        setPlan(null);
        setSummary({ completed, failed });
      }
      setNotice(
        failed.length
          ? `Stopped early after ${completed} email(s). See details below.`
          : `Done. Attachments removed from ${completed} email(s).`,
      );
    });
  }

  return (
    <>
      <header className="page-header">
        <div>
          <h1>Free up space</h1>
          <p className="lead">
            Remove attachments from your emails and keep the emails themselves. Account: <strong>{account}</strong>.
          </p>
          <p className="reassure">Keeps the sender, date and conversation. Free, runs on this PC, no account.</p>
        </div>
      </header>
      <section className="card">
        <p>
          Every original is saved locally first and kept in Trash, and protected mail (legal, financial, signed or on
          your exclusion list) is never touched.
        </p>
        {!enabled && <p className="muted">Connect Gmail in Settings first.</p>}
        <div className="stack">
          <label className="check">
            <input
              type="checkbox"
              checked={note}
              disabled={busy}
              onChange={event => {
                setNote(event.target.checked);
                setPlan(null);
              }}
            />
            Leave a note in each email listing what was removed
          </label>
          <label className="check">
            <input
              type="checkbox"
              checked={links}
              disabled={busy}
              onChange={event => {
                setLinks(event.target.checked);
                setPlan(null);
              }}
            />
            Save attachments to a linked folder and link them in the email
          </label>
          {links && (
            <fieldset className="store-choice" disabled={busy}>
              <legend>Where to keep them</legend>
              <label className="check">
                <input
                  type="radio"
                  name="store"
                  checked={!useDrive}
                  onChange={() => {
                    setStore('local');
                    setPlan(null);
                  }}
                />{' '}
                Local folder
              </label>
              <label className="check">
                <input
                  type="radio"
                  name="store"
                  checked={useDrive}
                  disabled={!driveConnected}
                  onChange={() => {
                    setStore('drive');
                    setPlan(null);
                  }}
                />{' '}
                Google Drive
              </label>
              {!driveConnected && <small className="muted">Connect Google Drive in Settings to use this option.</small>}
              {!useDrive && (
                <FolderField
                  token={token}
                  label="Save them in this folder (optional)"
                  value={folder}
                  disabled={busy}
                  placeholder="Leave empty to use MailVault's own folder"
                  onChange={value => {
                    setFolder(value);
                    setPlan(null);
                  }}
                />
              )}
            </fieldset>
          )}
          <small className="muted">
            Local folder links open in Explorer and desktop mail apps (Gmail on the web may not open them). Google Drive
            links are private to you. Drive shares your 15 GB with Gmail, so Drive copies keep using that space; choose
            a local folder, or no links, to actually free space.
          </small>
        </div>
        <div className="field-row filters">
          <fieldset disabled={busy}>
            <legend>Remove these types</legend>
            {KINDS.map(kind => (
              <label className="check" key={kind}>
                <input
                  type="checkbox"
                  checked={kinds.includes(kind)}
                  onChange={event => {
                    setKinds(event.target.checked ? [...kinds, kind] : kinds.filter(item => item !== kind));
                    setPlan(null);
                  }}
                />
                {kind}
              </label>
            ))}
          </fieldset>
          <label className="field">
            Attachment size{' '}
            <select
              value={minBytes}
              disabled={busy}
              onChange={event => {
                setMinBytes(Number(event.target.value));
                setPlan(null);
              }}
            >
              {SIZES.map(([label, value]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            Email age{' '}
            <select
              value={age}
              disabled={busy}
              onChange={event => {
                setAge(Number(event.target.value));
                setPlan(null);
              }}
            >
              {AGES.map(([label, value]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </label>
        </div>
        <div className="actions">
          <button
            className="primary"
            disabled={busy || !enabled || !kinds.length}
            onClick={() => void findAttachments()}
          >
            {plan ? 'Check again' : 'Find what can be removed'}
          </button>
        </div>

        <ScanStatus
          token={token}
          running={planning}
          onCancel={() => {
            request('/api/cleanup/cancel', token, {}).catch(() => {});
          }}
        />

        {plan && (
          <div className="cleanup-plan">
            {plan.cancelled && (
              <p className="feedback" role="status">
                Stopped after checking {plan.checked ?? 0} of {plan.total ?? '?'} emails. The result below covers only
                those; run it again to check the rest.
              </p>
            )}
            {plan.candidates.length ? (
              <p>
                <strong>{plan.candidates.length} email(s)</strong> have attachments that can be removed, freeing about{' '}
                <strong>{bytes(plan.estimated_bytes_saved)}</strong>.
                {plan.skipped.length > 0 &&
                  ` ${plan.skipped.length} protected or unsupported email(s) will be skipped.`}
                {plan.more_available && ' More emails remain; run it again afterwards.'}
              </p>
            ) : (
              <p>
                Nothing to remove right now.{' '}
                {plan.skipped.length > 0 && `${plan.skipped.length} email(s) were skipped as protected or unsupported.`}
              </p>
            )}
            {plan.by_type && Object.keys(plan.by_type).length > 0 && (
              <ul className="by-type">
                {Object.entries(plan.by_type)
                  .sort((a, b) => b[1] - a[1])
                  .map(([kind, size]) => (
                    <li key={kind}>
                      {cap(kind)}: {bytes(size)}
                    </li>
                  ))}
              </ul>
            )}
            {plan.candidates.length > 0 && (
              <div className="actions">
                <button disabled={busy} onClick={() => setPlan(null)}>
                  Cancel
                </button>
                <button className="destructive" disabled={busy} onClick={() => void run()}>
                  Remove attachments from {plan.candidates.length} email(s)
                </button>
              </div>
            )}
            {plan.skipped.length > 0 && (
              <details>
                <summary>Why were some skipped?</summary>
                {plan.skipped.slice(0, 20).map(item => (
                  <p className="muted" key={item.id}>
                    {item.id}: {item.reason}
                  </p>
                ))}
              </details>
            )}
          </div>
        )}

        {progress && (
          <div role="status">
            <p>
              <progress max={progress.total} value={progress.done} /> {progress.done} of {progress.total} emails
            </p>
            <button
              onClick={() => {
                stop.current = true;
                request('/api/cleanup/cancel', token, {}).catch(() => {});
              }}
            >
              Cancel
            </button>
          </div>
        )}

        {summary && (
          <div className="cleanup-plan">
            <p>
              <strong>{summary.completed}</strong> email(s) cleaned. Use Restore to undo.
            </p>
            {summary.failed.map(item => (
              <p className="feedback error" key={item.id}>
                {item.id}: {item.error ?? item.state}
              </p>
            ))}
          </div>
        )}
      </section>
      {dialog}
    </>
  );
}
