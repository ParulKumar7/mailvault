import { useEffect, useState } from 'react';
import { download, request } from './api';
import type { ArchivedMessage, ArchiveEntry, Operation } from './api';
import { Collapsible, FolderField, Modal, bytes, useConfirm } from './ui';

interface Props {
  token: string;
  busy: boolean;
  account: string;
  enabled: boolean;
  work: (action: () => Promise<void>) => Promise<void>;
  setNotice: (text: string) => void;
}

const STATUS: Record<string, [string, string]> = {
  restorable: ['Restorable', 'The stripped copy is still in Gmail, so the original can be restored from your archive.'],
  needs_reinsert: [
    'Needs re-insert',
    'Gmail no longer has this email. Re-insert it from your archive as a new message.',
  ],
  in_gmail: ['In Gmail', 'The original is still in Gmail.'],
};
const initial = { sender: '', subject: '', date: '', attachment: '' };
const closed = ['complete', 'cancelled', 'undone'];

export function Restore({ token, busy, account, enabled, work, setNotice }: Props) {
  const [filters, setFilters] = useState(initial);
  const [entries, setEntries] = useState<ArchiveEntry[] | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [operations, setOperations] = useState<Operation[]>([]);
  const [opened, setOpened] = useState<{ id: string; data: ArchivedMessage } | null>(null);
  const { ask, dialog } = useConfirm();
  const [exporting, setExporting] = useState<ArchiveEntry | null>(null);
  const [exportFolder, setExportFolder] = useState('');

  const PAGE = 100; // Gmail is asked about each listed email, so the list is shown a page at a time
  async function load(values = filters, more = false) {
    const params = new URLSearchParams({
      status: 'true',
      limit: String(PAGE),
      offset: String(more ? (entries?.length ?? 0) : 0),
    });
    Object.entries(values).forEach(([key, value]) => {
      if (value) params.set(key, value);
    });
    const page = await request<ArchiveEntry[]>(`/api/archive?${params}`, token);
    setEntries(more ? [...(entries ?? []), ...page] : page);
    setHasMore(page.length === PAGE);
    setOperations(await request<Operation[]>('/api/operations', token));
  }
  useEffect(() => {
    void work(() => load(initial));
  }, []);

  const restored = new Set(
    operations.filter(item => item.kind === 'restore' && item.state === 'complete').map(item => item.message_id),
  );
  const recoverable = (id: string) =>
    operations.find(
      item =>
        item.kind === 'optimize' &&
        item.state === 'complete' &&
        item.message_id === id &&
        item.details.candidate_id &&
        !restored.has(item.details.candidate_id),
    );

  function restore(operation: Operation) {
    const candidate = operation.details.candidate_id!;
    return work(async () => {
      const result = await request<{ original_eml_bytes: number }>(`/api/messages/${candidate}/restore`, token, {
        apply: false,
        original_id: operation.message_id,
      });
      if (
        !(await ask({
          title: `Restore original in ${account}?`,
          confirm: 'Restore original',
          body: (
            <p>
              Bring back the original email ({bytes(result.original_eml_bytes)}) from your local backup and move the
              stripped copy to Trash? Nothing is deleted permanently.
            </p>
          ),
        }))
      )
        return;
      const done = await request<Operation>(`/api/messages/${candidate}/restore`, token, {
        apply: true,
        original_id: operation.message_id,
      });
      setNotice(
        done.state === 'complete'
          ? 'Restoration verified. Stripped copy moved to Trash.'
          : 'Operation saved in the queue.',
      );
      await load();
    });
  }

  function reinsert(entry: ArchiveEntry) {
    return work(async () => {
      const result = await request<{ original_eml_bytes?: number }>('/api/messages/reinsert', token, {
        original_id: entry.message_id,
        apply: false,
      });
      if (
        !(await ask({
          title: `Re-insert into ${account}?`,
          confirm: 'Re-insert from archive',
          body: (
            <p>
              Insert the archived original "{entry.subject || entry.message_id}"
              {result.original_eml_bytes ? ` (${bytes(result.original_eml_bytes)})` : ''} into Gmail as a new message.
              Gmail storage will grow by that amount.
            </p>
          ),
        }))
      )
        return;
      await request('/api/messages/reinsert', token, { original_id: entry.message_id, apply: true });
      setNotice('Original re-inserted from the archive.');
      await load();
    });
  }

  async function resumeOrUndo(item: Operation, undo: boolean) {
    const ok = await ask({
      title: undo ? `Undo in ${account}?` : `Resume in ${account}?`,
      danger: undo,
      confirm: undo ? 'Undo' : 'Resume',
      body: (
        <p>
          {undo
            ? 'Recover the prior message from Trash and retire this replacement?'
            : 'Resume this pending mailbox operation?'}
        </p>
      ),
    });
    if (!ok) return;
    return work(async () => {
      if (undo) {
        await request(`/api/operations/${item.id}/undo`, token, { apply: true });
        setNotice('Prior copy verified and recovered from Trash.');
      } else {
        const resumed = await request<Operation>(`/api/operations/${item.id}/resume`, token, { apply: true });
        setNotice(resumed.state === 'complete' ? 'Operation verified and completed.' : 'Operation is still pending.');
      }
      await load();
    });
  }

  return (
    <>
      <header className="page-header">
        <div>
          <h1>Restore</h1>
          <p className="lead">
            Every original is kept in your local archive. Restore it, or re-insert it if Gmail no longer has it.
          </p>
        </div>
      </header>
      <form
        className="card field-row"
        onSubmit={event => {
          event.preventDefault();
          void work(() => load());
        }}
        aria-label="Archive search"
      >
        {Object.entries(filters).map(([field, value]) => (
          <label className="field grow" key={field}>
            {field.charAt(0).toUpperCase() + field.slice(1)}
            <input
              value={value}
              placeholder={field === 'date' ? 'YYYY-MM' : undefined}
              onChange={event => setFilters(old => ({ ...old, [field]: event.target.value }))}
            />
          </label>
        ))}
        <button disabled={busy}>Search archive</button>
        <button
          type="button"
          disabled={busy}
          onClick={() =>
            void work(async () => {
              const result = await request<{ indexed: number; failures: unknown[] }>('/api/archive/rebuild', token, {});
              if (result.failures.length)
                throw new Error('Some backups failed verification. The previous index is still available.');
              setNotice(`Indexed ${result.indexed} verified backups.`);
              await load();
            })
          }
        >
          Rebuild index
        </button>
      </form>

      {exporting && (
        <Modal
          title="Save this backup to a folder"
          onClose={() => setExporting(null)}
          footer={
            <>
              <button onClick={() => setExporting(null)}>Cancel</button>
              <button
                className="primary"
                disabled={busy || !exportFolder.trim()}
                onClick={() =>
                  void work(async () => {
                    const result = await request<{ folder: string; attachments: number }>(
                      `/api/archive/${exporting.message_id}/export`,
                      token,
                      { folder: exportFolder.trim() },
                    );
                    setExporting(null);
                    setNotice(
                      `Saved to ${result.folder} (${result.attachments} attachment${result.attachments === 1 ? '' : 's'}).`,
                    );
                  })
                }
              >
                Save
              </button>
            </>
          }
        >
          <p>
            Copies "{exporting.subject || exporting.message_id}" (the original email and its attachments) into a new
            sub-folder of the folder you choose. Nothing in Gmail changes.
          </p>
          <FolderField token={token} label="Folder" value={exportFolder} onChange={setExportFolder} />
        </Modal>
      )}

      <Collapsible title="Archived originals">
        {entries?.map(entry => {
          const [text, hint] = STATUS[entry.restore_status ?? ''] ?? ['Archived', 'Saved in your local archive.'];
          const operation = recoverable(entry.message_id);
          return (
            <div className="list-row" key={entry.message_id}>
              <div>
                <strong>{entry.subject || '(No subject)'}</strong>
                <small>
                  {entry.sender} · {entry.message_date} · {bytes(entry.size)}
                </small>
                <small>{hint}</small>
              </div>
              <span className={`badge ${entry.restore_status ?? ''}`}>{text}</span>
              <div className="row-actions">
                <button
                  disabled={busy}
                  onClick={() => {
                    setExporting(entry);
                    setExportFolder('');
                  }}
                >
                  Save to folder…
                </button>
                <button
                  disabled={busy}
                  onClick={() =>
                    void work(async () =>
                      setOpened({
                        id: entry.message_id,
                        data: await request<ArchivedMessage>(`/api/archive/${entry.message_id}`, token),
                      }),
                    )
                  }
                >
                  Open backup
                </button>
                {entry.restore_status === 'needs_reinsert' && (
                  <button className="primary" disabled={busy || !enabled} onClick={() => void reinsert(entry)}>
                    Re-insert from archive
                  </button>
                )}
                {operation && (
                  <button disabled={busy || !enabled} onClick={() => void restore(operation)}>
                    Restore original
                  </button>
                )}
              </div>
            </div>
          );
        })}
        {entries && !entries.length && <p className="empty">No indexed backups match these filters.</p>}
        {!entries && (
          <p className="empty" role="status">
            Loading archive…
          </p>
        )}
        {hasMore && (
          <div className="more">
            <button type="button" disabled={busy} onClick={() => void work(() => load(filters, true))}>
              Show more
            </button>
          </div>
        )}
      </Collapsible>

      <Collapsible title="History">
        {operations.map(item => (
          <div className="list-row" key={item.id}>
            <div>
              <strong className="capitalize">{item.kind}</strong>
              <small>{item.message_id}</small>
            </div>
            <span className="badge">{item.state.replaceAll('_', ' ')}</span>
            {!closed.includes(item.state) && (
              <button disabled={busy} onClick={() => void resumeOrUndo(item, false)}>
                Reconcile and resume
              </button>
            )}
            {item.state === 'complete' &&
              item.details.candidate_id &&
              !operations.some(
                later =>
                  later.message_id === item.details.candidate_id && !['cancelled', 'undone'].includes(later.state),
              ) && (
                <button disabled={busy} onClick={() => void resumeOrUndo(item, true)}>
                  Undo
                </button>
              )}
          </div>
        ))}
        {!operations.length && <p className="empty">No operations yet.</p>}
      </Collapsible>

      {opened && (
        <Modal
          title={opened.data.subject || 'Backup'}
          onClose={() => setOpened(null)}
          footer={
            <>
              <button data-autofocus onClick={() => setOpened(null)}>
                Close
              </button>
            </>
          }
        >
          <p className="muted">{opened.data.sender}</p>
          <pre>{opened.data.text || 'No plain-text body in this backup.'}</pre>
          <div className="actions">
            <button
              disabled={busy}
              onClick={() => void work(() => download(`/api/archive/${opened.id}/eml`, token, `${opened.id}.eml`))}
            >
              Download original EML
            </button>
            {opened.data.attachments.map(part => (
              <button
                key={part.path}
                disabled={busy}
                onClick={() =>
                  void work(() =>
                    download(
                      `/api/archive/${opened.id}/attachment/${part.path}`,
                      token,
                      part.filename || 'attachment.bin',
                    ),
                  )
                }
              >
                {part.filename || 'Download attachment'}
              </button>
            ))}
          </div>
        </Modal>
      )}
      {dialog}
    </>
  );
}
