import { useEffect, useMemo, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { download, downloadZip, request } from './api';
import type { AttachmentRow, AttachmentsPage, Preset } from './api';
import { CATEGORIES, FolderField, Icon, Modal, ScanStatus, bytes, categoryLabel, useConfirm } from './ui';

const SIZES: [string, number][] = [
  ['Any size', 0],
  ['100 KB or more', 100_000],
  ['1 MB or more', 1_000_000],
  ['5 MB or more', 5_000_000],
  ['25 MB or more', 25_000_000],
];
const AGES: [string, number][] = [
  ['Any age', 0],
  ['Older than 1 year', 365],
  ['Older than 2 years', 730],
  ['Older than 5 years', 1825],
];
const SORTS: [string, string][] = [
  ['date', 'Date'],
  ['bytes', 'Size'],
  ['name', 'Name'],
  ['sender', 'Sender'],
];
const PAGE = 50;
const CHUNK = 10;
const ZIP_MAX_EMAILS = 25;
const ZIP_MAX_BYTES = 200 * 1024 * 1024;

interface Filters {
  q: string;
  types: string[];
  minBytes: number;
  age: number;
  name: string;
  sender: string;
}
const emptyFilters: Filters = { q: '', types: [], minBytes: 0, age: 0, name: '', sender: '' };

function toPreset(filters: Filters) {
  return {
    q: filters.q,
    types: filters.types,
    min_bytes: filters.minBytes,
    older_than_days: filters.age,
    name_pattern: filters.name,
    sender: filters.sender,
  };
}
function fromPreset(values: Record<string, unknown>): Filters {
  const text = (key: string) => (typeof values[key] === 'string' ? (values[key] as string) : '');
  const number = (key: string) => (typeof values[key] === 'number' ? (values[key] as number) : 0);
  return {
    q: text('q'),
    types: Array.isArray(values.types) ? values.types.map(String) : [],
    minBytes: number('min_bytes'),
    age: number('older_than_days'),
    name: text('name_pattern'),
    sender: text('sender'),
  };
}

interface Props {
  token: string;
  account: string;
  driveConnected: boolean;
  enabled: boolean;
}
interface Summary {
  emails: number;
  failed: string[];
  cancelled: boolean;
}
interface Preview {
  emails: number;
  saved: number;
  plan: Record<string, number>;
  skipped: { id: string; reason: string }[];
}
type Store = 'none' | 'local' | 'drive';

export function Attachments({ token, account, driveConnected, enabled }: Props) {
  const [filters, setFilters] = useState<Filters>(emptyFilters);
  const [applied, setApplied] = useState<Filters>(emptyFilters);
  const [sort, setSort] = useState('date');
  const [direction, setDirection] = useState<'asc' | 'desc'>('desc');
  const [rows, setRows] = useState<AttachmentRow[]>([]);
  const [totals, setTotals] = useState<AttachmentsPage['totals']>({});
  const [cursor, setCursor] = useState<string | null>(null);
  const [state, setState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [error, setError] = useState('');
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [presets, setPresets] = useState<Preset[]>([]);
  const [presetName, setPresetName] = useState('');
  const [chosenPreset, setChosenPreset] = useState('');
  const [store, setStore] = useState<Store>('none');
  const [note, setNote] = useState(true);
  const [label, setLabel] = useState(false);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [progress, setProgress] = useState<{ done: number; total: number } | null>(null);
  const [summary, setSummary] = useState<Summary | null>(null);
  const [message, setMessage] = useState('');
  const [working, setWorking] = useState(false);
  const [zipping, setZipping] = useState(false);
  const [stoppedEarly, setStoppedEarly] = useState(false);
  const generation = useRef(0);
  const cancelled = useRef(false);
  const selectAll = useRef<HTMLInputElement>(null);
  const { ask, dialog } = useConfirm();

  async function load(more: boolean, from: string | null) {
    const mine = ++generation.current;
    setState('loading');
    setError('');
    const params = new URLSearchParams({ sort, direction, limit: String(PAGE) });
    if (applied.q) params.set('q', applied.q);
    if (applied.types.length) params.set('types', applied.types.join(','));
    if (applied.minBytes) params.set('min_bytes', String(applied.minBytes));
    if (applied.age) params.set('older_than_days', String(applied.age));
    if (applied.name) params.set('name_pattern', applied.name);
    if (applied.sender) params.set('sender', applied.sender);
    if (more && from) params.set('cursor', from);
    try {
      const page = await request<AttachmentsPage>(`/api/attachments?${params}`, token);
      if (mine !== generation.current) return;
      setRows(old => (more ? [...old, ...page.attachments] : page.attachments));
      setTotals(page.totals ?? {});
      setCursor(page.next_cursor ?? null);
      setStoppedEarly(!!page.cancelled);
      setState('ready');
    } catch (reason) {
      if (mine !== generation.current) return;
      setError(reason instanceof Error ? reason.message : 'Could not load attachments.');
      setState('error');
    }
  }

  useEffect(() => {
    if (!enabled) return;
    setSelected(new Set());
    void load(false, null);
  }, [applied, sort, direction, enabled]);

  useEffect(() => {
    if (!enabled) return;
    request<{ presets: Preset[] }>('/api/presets', token)
      .then(result => setPresets(result.presets ?? []))
      .catch(() => {});
  }, [enabled]);

  const eligible = useMemo(() => rows.filter(row => row.eligible), [rows]);
  const picked = useMemo(() => rows.filter(row => selected.has(row.id)), [rows, selected]);
  const removable = useMemo(() => picked.filter(row => row.eligible), [picked]);
  const pickedBytes = removable.reduce((sum, row) => sum + row.bytes, 0);
  const zipBytes = picked.reduce((sum, row) => sum + row.bytes, 0);
  const zipEmails = new Set(picked.map(row => row.message_id)).size;
  const zipProblem =
    zipEmails > ZIP_MAX_EMAILS
      ? `Choose at most ${ZIP_MAX_EMAILS} emails per ZIP.`
      : zipBytes > ZIP_MAX_BYTES
        ? 'Choose at most 200 MiB per ZIP.'
        : '';
  const allPicked = eligible.length > 0 && eligible.every(row => selected.has(row.id));
  useEffect(() => {
    if (selectAll.current) selectAll.current.indeterminate = selected.size > 0 && !allPicked;
  }, [selected, allPicked]);

  function change(patch: Partial<Filters>) {
    setFilters(old => ({ ...old, ...patch }));
    setApplied(old => ({ ...old, ...patch }));
  }
  function search(event: FormEvent) {
    event.preventDefault();
    setApplied(filters);
  }
  function toggleType(type: string) {
    change({
      types: filters.types.includes(type) ? filters.types.filter(item => item !== type) : [...filters.types, type],
    });
  }
  function toggleRow(id: string, on: boolean) {
    setSelected(old => {
      const next = new Set(old);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });
  }

  async function savePresets(next: Preset[]) {
    await request('/api/presets', token, { presets: next }, 'PUT');
    setPresets(next);
  }
  async function savePreset() {
    const name = presetName.trim();
    if (!name) return;
    try {
      await savePresets([...presets.filter(item => item.name !== name), { name, filters: toPreset(filters) }]);
      setPresetName('');
      setChosenPreset(name);
      setMessage(`Preset "${name}" saved.`);
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : 'Could not save the preset.');
    }
  }
  async function deletePreset() {
    if (!chosenPreset) return;
    if (
      !(await ask({
        title: `Delete preset "${chosenPreset}"?`,
        body: <p>Only the saved filter set is deleted. No email or attachment is changed.</p>,
        confirm: 'Delete preset',
        danger: true,
      }))
    )
      return;
    try {
      await savePresets(presets.filter(item => item.name !== chosenPreset));
      setMessage(`Preset "${chosenPreset}" deleted.`);
      setChosenPreset('');
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : 'Could not delete the preset.');
    }
  }
  function applyPreset(name: string) {
    setChosenPreset(name);
    const found = presets.find(item => item.name === name);
    if (found) {
      const next = fromPreset(found.filters);
      setFilters(next);
      setApplied(next);
    }
  }

  const items = (source: AttachmentRow[] = removable) => {
    const grouped = new Map<string, { message_id: string; parts: (string | number[])[]; planned_bytes: number }>();
    for (const row of source) {
      const entry = grouped.get(row.message_id) ?? { message_id: row.message_id, parts: [], planned_bytes: 0 };
      entry.parts.push(row.part);
      entry.planned_bytes += row.bytes;
      grouped.set(row.message_id, entry);
    }
    return [...grouped.values()];
  };
  const [linkFolder, setLinkFolder] = useState('');
  const options = () => ({
    store: store === 'drive' && !driveConnected ? 'local' : store,
    note,
    label,
    ...(store === 'local' && linkFolder.trim() ? { folder: linkFolder.trim() } : {}),
  });

  async function requestPreview() {
    setWorking(true);
    setSummary(null);
    setMessage('');
    try {
      const list = items();
      const result = await request<{
        estimated_bytes_saved?: number;
        failed?: boolean;
        results?: { message_id?: string; estimated_bytes_saved?: number; error?: string }[];
        skipped?: { id: string; reason: string }[];
      }>('/api/attachments/remove/preview', token, { items: list, ...options() });
      if (result.failed) {
        // a failed preview must never open the confirmation as if it would work
        const reason = result.results?.find(item => item.error)?.error ?? 'The preview failed.';
        setMessage(
          `Nothing was changed. ${reason}${/folder/i.test(reason) ? ' Choose "No link" under Options, or set up a link folder.' : ''}`,
        );
        return;
      }
      const plan: Record<string, number> = {};
      for (const item of result.results ?? [])
        if (item.message_id && typeof item.estimated_bytes_saved === 'number')
          plan[item.message_id] = item.estimated_bytes_saved;
      setPreview({
        emails: list.length,
        saved: result.estimated_bytes_saved ?? pickedBytes,
        plan,
        skipped: result.skipped ?? [],
      });
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : 'Could not prepare the preview.');
    } finally {
      setWorking(false);
    }
  }

  async function remove() {
    // The guard compares each email's size change with what the preview showed, so send that number
    // (the picked attachments' raw size is smaller than the email's size change and would always be refused).
    const shown = preview?.plan ?? {};
    setPreview(null);
    const list = items().map(entry => ({ ...entry, planned_bytes: shown[entry.message_id] ?? entry.planned_bytes }));
    cancelled.current = false;
    setWorking(true);
    setProgress({ done: 0, total: list.length });
    const failed: string[] = [];
    let done = 0;
    let stopped = false;
    try {
      for (let start = 0; start < list.length; start += CHUNK) {
        if (cancelled.current) {
          stopped = true;
          break;
        }
        const chunk = list.slice(start, start + CHUNK);
        const result = await request<{
          results?: { id?: string; message_id?: string; state?: string; error?: string }[];
        }>('/api/attachments/remove', token, { items: chunk, ...options() });
        const problems = (result.results ?? []).filter(item => item.error || (item.state && item.state !== 'complete'));
        problems.forEach(item =>
          failed.push(`${item.message_id ?? item.id ?? 'message'}: ${item.error ?? item.state}`),
        );
        done += chunk.length - problems.length;
        setProgress({ done: Math.min(start + CHUNK, list.length), total: list.length });
        if (problems.length) break;
      }
    } catch (reason) {
      failed.push(reason instanceof Error ? reason.message : 'The request failed.');
    } finally {
      setProgress(null);
      setWorking(false);
      setSummary({ emails: done, failed, cancelled: stopped });
      setSelected(new Set());
      void load(false, null);
    }
  }

  function cancel() {
    cancelled.current = true;
    request('/api/cleanup/cancel', token, {}).catch(() => {});
  }

  async function downloadSelected() {
    setZipping(true);
    setMessage('');
    try {
      await downloadZip(
        token,
        items(picked).map(({ message_id, parts }) => ({ message_id, parts })),
        'mailvault-attachments.zip',
      );
      setMessage(
        `Saved ${picked.length} attachment${picked.length === 1 ? '' : 's'} as a ZIP. Nothing was changed in Gmail.`,
      );
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : 'Could not download the ZIP.');
    } finally {
      setZipping(false);
    }
  }

  const countTotal = Object.values(totals).reduce((sum, item) => sum + item.count, 0);

  return (
    <>
      <header className="page-header">
        <div>
          <h1>Attachments</h1>
          <p className="lead">
            Find the files that take up space, choose what to remove and keep the emails. Originals are archived locally
            first.
          </p>
        </div>
        <button
          type="button"
          onClick={() =>
            void download('/api/report.csv', token, 'mailvault-report.csv').catch(reason =>
              setMessage(String(reason.message ?? reason)),
            )
          }
        >
          <Icon name="download" size={16} /> Download CSV report
        </button>
      </header>
      {!enabled && (
        <p className="feedback" role="status">
          Connect Gmail in Settings to browse attachments.
        </p>
      )}
      {message && (
        <p className="feedback" role="status">
          {message}
        </p>
      )}

      <form className="card filter-bar" onSubmit={search} aria-label="Attachment filters">
        <div className="field-row">
          <label className="field grow">
            Search
            <input
              type="search"
              placeholder="Gmail search, e.g. from:events"
              value={filters.q}
              onChange={event => setFilters({ ...filters, q: event.target.value })}
            />
          </label>
          <label className="field">
            Size
            <select
              value={filters.minBytes}
              aria-label="Attachment size"
              onChange={event => change({ minBytes: Number(event.target.value) })}
            >
              {SIZES.map(([text, value]) => (
                <option key={value} value={value}>
                  {text}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            Age
            <select
              value={filters.age}
              aria-label="Email age"
              onChange={event => change({ age: Number(event.target.value) })}
            >
              {AGES.map(([text, value]) => (
                <option key={value} value={value}>
                  {text}
                </option>
              ))}
            </select>
          </label>
        </div>
        <div className="field-row">
          <label className="field grow">
            File name pattern
            <input
              placeholder="e.g. *.pdf"
              value={filters.name}
              onChange={event => setFilters({ ...filters, name: event.target.value })}
            />
          </label>
          <label className="field grow">
            Sender
            <input
              placeholder="name@example.com"
              value={filters.sender}
              onChange={event => setFilters({ ...filters, sender: event.target.value })}
            />
          </label>
          <button type="submit" className="primary">
            Search
          </button>
        </div>
        <div className="chips" role="group" aria-label="File types">
          {CATEGORIES.map(type => {
            const info = totals[type];
            return (
              <button
                key={type}
                type="button"
                className="chip"
                aria-pressed={filters.types.includes(type)}
                onClick={() => toggleType(type)}
              >
                <Icon name={type} size={15} />
                {categoryLabel(type)}
                <span className="count">{info ? info.count.toLocaleString() : 0}</span>
              </button>
            );
          })}
        </div>
        <div className="field-row presets">
          <label className="field">
            Presets
            <select value={chosenPreset} onChange={event => applyPreset(event.target.value)}>
              <option value="">Choose a preset</option>
              {presets.map(item => (
                <option key={item.name} value={item.name}>
                  {item.name}
                </option>
              ))}
            </select>
          </label>
          <button type="button" disabled={!chosenPreset} onClick={() => void deletePreset()}>
            Delete preset
          </button>
          <label className="field">
            Save current filters as
            <input
              value={presetName}
              placeholder="Preset name"
              onChange={event => setPresetName(event.target.value)}
              onKeyDown={event => {
                if (event.key === 'Enter') {
                  event.preventDefault();
                  void savePreset();
                }
              }}
            />
          </label>
          <button type="button" disabled={!presetName.trim()} onClick={() => void savePreset()}>
            Save preset
          </button>
        </div>
      </form>

      <section className="card list-card" aria-busy={state === 'loading'}>
        <div className="list-head">
          <label className="check">
            <input
              type="checkbox"
              ref={selectAll}
              checked={allPicked}
              disabled={!eligible.length}
              onChange={event => setSelected(event.target.checked ? new Set(eligible.map(row => row.id)) : new Set())}
            />
            Select all removable ({eligible.length})
          </label>
          <span className="muted">{countTotal.toLocaleString()} matching</span>
          <div className="sorter">
            <label className="field inline">
              Sort by
              <select value={sort} onChange={event => setSort(event.target.value)}>
                {SORTS.map(([value, text]) => (
                  <option key={value} value={value}>
                    {text}
                  </option>
                ))}
              </select>
            </label>
            <button
              type="button"
              aria-label={direction === 'desc' ? 'Descending, switch to ascending' : 'Ascending, switch to descending'}
              onClick={() => setDirection(direction === 'desc' ? 'asc' : 'desc')}
            >
              <Icon name={direction === 'desc' ? 'down' : 'up'} size={16} />
            </button>
          </div>
        </div>
        <p className="muted small">
          Sorting applies to the {rows.length} loaded results; load more to sort further down.
        </p>
        {state === 'error' && (
          <div className="empty" role="alert">
            <p>{error}</p>
            <button type="button" onClick={() => void load(false, null)}>
              Try again
            </button>
          </div>
        )}
        <ScanStatus
          token={token}
          running={state === 'loading' || zipping}
          verb={zipping ? 'Packed' : 'Checked'}
          onCancel={cancel}
        />
        {stoppedEarly && state !== 'loading' && (
          <p className="feedback" role="status">
            Stopped early. These are the attachments found so far{cursor ? '; use Load more to continue.' : '.'}
          </p>
        )}
        {state === 'loading' && !rows.length && (
          <p className="empty" role="status">
            Loading attachments…
          </p>
        )}
        {state === 'ready' && !rows.length && (
          <div className="empty">
            <h2>No attachments match</h2>
            <p>Try fewer filters or a smaller minimum size.</p>
            <button
              type="button"
              onClick={() => {
                setFilters(emptyFilters);
                setApplied(emptyFilters);
                setChosenPreset('');
              }}
            >
              Clear filters
            </button>
          </div>
        )}
        <ul className="rows">
          {rows.map(row => (
            <li key={row.id} className={selected.has(row.id) ? 'row selected' : 'row'}>
              <input
                type="checkbox"
                aria-label={`Select ${row.name || row.type}`}
                checked={selected.has(row.id)}
                onChange={event => toggleRow(row.id, event.target.checked)}
              />
              <span
                className={`cat c${CATEGORIES.indexOf(row.category as never) < 0 ? 6 : CATEGORIES.indexOf(row.category as never)}`}
              >
                <Icon name={row.category} />
              </span>
              <div className="row-main">
                <strong>{row.name || row.type}</strong>
                <span className="muted">
                  {row.subject || '(No subject)'} · {row.sender}
                </span>
                {!row.eligible && (
                  <span className="protected">Protected: {row.protected_reason || 'not eligible for removal'}</span>
                )}
              </div>
              <div className="row-meta">
                <span>{bytes(row.bytes)}</span>
                <span className="muted">{row.date}</span>
              </div>
            </li>
          ))}
        </ul>
        {cursor && (
          <div className="more">
            <button type="button" disabled={state === 'loading'} onClick={() => void load(true, cursor)}>
              Load more
            </button>
          </div>
        )}
      </section>

      {progress && (
        <section className="card" role="status" aria-live="polite">
          <p>
            <progress max={progress.total} value={progress.done} /> {progress.done} of {progress.total} emails
          </p>
          <button type="button" onClick={cancel}>
            Cancel
          </button>
        </section>
      )}
      {summary && (
        <section className="card" role="status">
          <h2>{summary.cancelled ? 'Cancelled' : summary.failed.length ? 'Stopped early' : 'Done'}</h2>
          <p>
            Attachments were removed from <strong>{summary.emails}</strong> email(s).
            {summary.cancelled && ' The rest were left untouched.'} Use Restore to bring originals back.
          </p>
          {summary.failed.map(item => (
            <p className="feedback error" key={item}>
              {item}
            </p>
          ))}
        </section>
      )}

      {picked.length > 0 && (
        <div className="action-bar" role="region" aria-label="Selected attachments">
          <details className="options">
            <summary>Options</summary>
            <fieldset disabled={working}>
              <legend>Keep a link to a saved copy</legend>
              <label className="check">
                <input type="radio" name="store" checked={store === 'none'} onChange={() => setStore('none')} />
                No link
              </label>
              <label className="check">
                <input type="radio" name="store" checked={store === 'local'} onChange={() => setStore('local')} />
                Local folder
              </label>
              <label className="check">
                <input
                  type="radio"
                  name="store"
                  checked={store === 'drive'}
                  disabled={!driveConnected}
                  onChange={() => setStore('drive')}
                />
                Google Drive{!driveConnected && ' (connect in Settings)'}
              </label>
              {store === 'local' && (
                <FolderField
                  token={token}
                  label="Save them in this folder (optional)"
                  value={linkFolder}
                  placeholder="Leave empty to use MailVault's own folder"
                  onChange={setLinkFolder}
                />
              )}
            </fieldset>
            <label className="check">
              <input type="checkbox" checked={note} onChange={event => setNote(event.target.checked)} />
              Add a note listing what was removed
            </label>
            <label className="check">
              <input type="checkbox" checked={label} onChange={event => setLabel(event.target.checked)} />
              Add a Gmail label to changed emails
            </label>
          </details>
          <div className="action-buttons">
            <button type="button" disabled={zipping || working || !!zipProblem} onClick={() => void downloadSelected()}>
              <Icon name="download" size={16} /> Download selected (ZIP)
            </button>
            <button
              type="button"
              className="destructive"
              disabled={working || !removable.length}
              onClick={() => void requestPreview()}
            >
              Remove {removable.length} attachment{removable.length === 1 ? '' : 's'} ({bytes(pickedBytes)})
            </button>
          </div>
          <p className="muted small action-note">
            Download only: nothing is changed in Gmail.{zipProblem && ` ${zipProblem}`}
            {picked.length > removable.length &&
              ` ${picked.length - removable.length} protected file(s) can be downloaded but not removed.`}
          </p>
        </div>
      )}

      {preview && (
        <Modal
          title={`Remove from ${account}?`}
          onClose={() => setPreview(null)}
          footer={
            <>
              <button type="button" data-autofocus onClick={() => setPreview(null)}>
                Cancel
              </button>
              <button type="button" className="destructive" onClick={() => void remove()}>
                Remove attachments
              </button>
            </>
          }
        >
          <p>
            This removes{' '}
            <strong>
              {removable.length} attachment{removable.length === 1 ? '' : 's'}
            </strong>{' '}
            from{' '}
            <strong>
              {preview.emails} email{preview.emails === 1 ? '' : 's'}
            </strong>
            , freeing about <strong>{bytes(preview.saved)}</strong> after you empty Trash.
          </p>
          <p>
            Each original is saved and verified in your local archive first, then kept in Gmail Trash. You can restore
            it later.
          </p>
          {preview.skipped.length > 0 && (
            <p className="muted">
              {preview.skipped.length} will be skipped:{' '}
              {preview.skipped
                .slice(0, 3)
                .map(item => item.reason)
                .join('; ')}
            </p>
          )}
        </Modal>
      )}
      {dialog}
    </>
  );
}
