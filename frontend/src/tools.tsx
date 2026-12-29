import { useState } from 'react';
import { request } from './api';
import { RelinkCard } from './relink';
import { Collapsible, FolderField, bytes, plural, useConfirm } from './ui';

interface Candidate {
  message_id: string;
  estimated_bytes_saved: number;
}
interface Plan {
  candidates: Candidate[];
  skipped: { id: string; reason: string }[];
  estimated_bytes_saved: number;
}
interface Applied {
  plan: Plan;
  results: { id: string; state?: string; error?: string }[];
}
interface DuplicateGroup {
  sha256: string;
  copies: number;
  bytes_each: number;
  wasted_bytes: number;
  items: { message: string; filename: string }[];
}
interface AuditRow {
  operation: string;
  kind: string;
  state: string;
  trashed_message: string;
  replacement?: string;
}
interface TrashReport {
  trashed_by_mailvault_bytes: number;
  messages: { id: string; bytes: number }[];
  mailbox_messages_total: number;
  note: string;
}

interface Props {
  token: string;
  busy: boolean;
  work: (action: () => Promise<void>) => Promise<void>;
  setNotice: (text: string) => void;
}

export function Tools({ token, busy, work, setNotice }: Props) {
  const { ask, dialog } = useConfirm();
  const [query, setQuery] = useState('has:attachment larger:5M');
  const [limit, setLimit] = useState(25);
  const [minKb, setMinKb] = useState(0);
  const [note, setNote] = useState(true);
  const [threadId, setThreadId] = useState('');
  const [plan, setPlan] = useState<{ source: 'batch' | 'thread'; plan: Plan } | null>(null);
  const [outcome, setOutcome] = useState<Applied | null>(null);
  const [folder, setFolder] = useState('');
  const [encrypt, setEncrypt] = useState(false);
  const [duplicates, setDuplicates] = useState<DuplicateGroup[] | null>(null);
  const [audit, setAudit] = useState<AuditRow[] | null>(null);
  const [trash, setTrash] = useState<TrashReport | null>(null);
  const [reportDir, setReportDir] = useState('');
  const [command, setCommand] = useState('');
  const [undoPlan, setUndoPlan] = useState<{ operation: string; result?: unknown; error?: string }[] | null>(null);
  const [undoPending, setUndoPending] = useState(false);

  const minBytes = Math.max(0, Math.round(minKb * 1000));
  const body = (source: 'batch' | 'thread', apply: boolean, ids?: string[]) =>
    source === 'batch'
      ? { query, limit, min_bytes: minBytes, note, apply, ids }
      : { thread_id: threadId.trim(), min_bytes: minBytes, note, apply };

  function preview(source: 'batch' | 'thread') {
    return work(async () => {
      const result = await request<Plan>(`/api/tools/${source}`, token, body(source, false));
      setOutcome(null);
      setPlan({ source, plan: result });
    });
  }

  async function apply() {
    if (!plan) return;
    const { source } = plan;
    const ids = plan.plan.candidates.map(item => item.message_id);
    if (
      !(await ask({
        title: `Optimize ${plural(ids.length, 'message')}?`,
        body: <p>Each original is backed up, replaced, verified, then moved to Trash.</p>,
        confirm: 'Optimize',
        danger: true,
      }))
    )
      return;
    return work(async () => {
      const result = await request<Applied>(`/api/tools/${source}`, token, body(source, true, ids));
      setOutcome(result);
      setPlan(null);
      const failed = result.results.filter(item => item.error || item.state === 'not attempted').length;
      setNotice(
        failed
          ? `Stopped early: ${plural(failed, 'message')} not completed.`
          : `Optimized ${plural(result.results.length, 'message')}.`,
      );
    });
  }

  const folderBody = { directory: folder.trim(), encrypt };

  return (
    <>
      <header className="page-header">
        <div>
          <h1>Tools</h1>
          <p className="lead">Batch jobs, backup bundles and archive health checks.</p>
        </div>
      </header>
      <RelinkCard token={token} busy={busy} work={work} setNotice={setNotice} />
      <Collapsible title="Batch optimize">
        <p>
          Preview every message matching a Gmail search, then apply them one at a time through the journal. The run
          stops at the first problem.
        </p>
        <form
          className="field-row"
          onSubmit={event => {
            event.preventDefault();
            void preview('batch');
          }}
        >
          <label className="field grow">
            Gmail search
            <input value={query} onChange={event => setQuery(event.target.value)} />
          </label>
          <label className="field">
            Limit
            <input
              type="number"
              min={1}
              max={100}
              value={limit}
              onChange={event => setLimit(Number(event.target.value))}
            />
          </label>
          <label className="field">
            Keep under (KB)
            <input type="number" min={0} value={minKb} onChange={event => setMinKb(Number(event.target.value))} />
          </label>
          <label className="check">
            <input type="checkbox" checked={note} onChange={event => setNote(event.target.checked)} />
            Add a note listing removed files
          </label>
          <button disabled={busy}>Preview batch</button>
        </form>
        <form
          className="field-row"
          onSubmit={event => {
            event.preventDefault();
            if (threadId.trim()) void preview('thread');
          }}
        >
          <label className="field">
            Whole conversation (thread ID)
            <input value={threadId} onChange={event => setThreadId(event.target.value)} />
          </label>
          <button disabled={busy || !threadId.trim()}>Preview thread</button>
        </form>
        {plan && (
          <div>
            <p>
              <strong>{plural(plan.plan.candidates.length, 'message')}</strong> eligible · estimated savings{' '}
              <strong>{bytes(plan.plan.estimated_bytes_saved)}</strong>
            </p>
            {plan.plan.candidates.map(item => (
              <div className="list-row" key={item.message_id}>
                <div>
                  <strong>{item.message_id}</strong>
                </div>
                <span>{bytes(item.estimated_bytes_saved)}</span>
              </div>
            ))}
            {plan.plan.skipped.map(item => (
              <div className="list-row" key={item.id}>
                <div>
                  <strong>Skipped {item.id}</strong>
                  <small>{item.reason}</small>
                </div>
              </div>
            ))}
            <div className="actions">
              <button onClick={() => setPlan(null)} disabled={busy}>
                Cancel
              </button>
              <button className="primary" disabled={busy || !plan.plan.candidates.length} onClick={() => void apply()}>
                Apply to {plan.plan.candidates.length}
              </button>
            </div>
          </div>
        )}
        {outcome && (
          <div>
            {outcome.results.map(item => (
              <div className="list-row" key={item.id}>
                <div>
                  <strong>{item.id}</strong>
                  <small>{item.error ?? ''}</small>
                </div>
                <span className="state">{item.state ?? (item.error ? 'error' : '')}</span>
              </div>
            ))}
          </div>
        )}
      </Collapsible>

      <Collapsible title="Backup bundles">
        <p>
          Copy the archive and its search index to a drive with a checksum list. Encrypted bundles open only for this
          Windows user. Import never overwrites existing local files and needs an unencrypted bundle.
        </p>
        <div className="field-row">
          <FolderField
            token={token}
            label="Bundle folder (to save to, or restore from)"
            value={folder}
            placeholder="E:\MailVaultBundle"
            onChange={setFolder}
          />
          <label className="check">
            <input type="checkbox" checked={encrypt} onChange={event => setEncrypt(event.target.checked)} />
            Encrypt (export only)
          </label>
        </div>
        <div className="actions">
          <button
            disabled={busy || !folder.trim()}
            onClick={() =>
              void work(async () => {
                const result = await request<{ files: number }>('/api/tools/bundle/export', token, folderBody);
                setNotice(`Exported ${result.files} files.`);
              })
            }
          >
            Export bundle
          </button>
          <button
            disabled={busy || !folder.trim()}
            onClick={() =>
              void work(async () => {
                const result = await request<{ ok: boolean; files: number; failed: string[] }>(
                  '/api/tools/bundle/verify',
                  token,
                  folderBody,
                );
                setNotice(
                  result.ok
                    ? `Bundle verified: ${result.files} files match.`
                    : `Bundle problem: ${plural(result.failed.length, 'file')} failed.`,
                );
              })
            }
          >
            Verify bundle
          </button>
          <button
            disabled={busy || !folder.trim()}
            onClick={() => {
              void ask({
                title: 'Import this bundle?',
                body: <p>It is copied into the local archive. Existing files are never replaced.</p>,
                confirm: 'Import bundle',
              }).then(ok => {
                if (ok)
                  void work(async () => {
                    const result = await request<{ copied: number; already_present: number }>(
                      '/api/tools/bundle/import',
                      token,
                      folderBody,
                    );
                    setNotice(`Imported ${result.copied} files (${result.already_present} already present).`);
                  });
              });
            }}
          >
            Import bundle
          </button>
        </div>
      </Collapsible>

      <Collapsible title="Archive health">
        <div className="actions">
          <button
            disabled={busy}
            onClick={() =>
              void work(async () => {
                const result = await request<{ checked: number; ok: number; failed: { id: string }[] }>(
                  '/api/tools/verify-all',
                  token,
                );
                setNotice(
                  result.failed.length
                    ? `${result.failed.length} of ${result.checked} backups failed verification.`
                    : `All ${result.checked} backups verified.`,
                );
              })
            }
          >
            Verify all backups
          </button>
          <button
            disabled={busy}
            onClick={() =>
              void work(async () => setDuplicates(await request<DuplicateGroup[]>('/api/tools/duplicates', token)))
            }
          >
            Find duplicate attachments
          </button>
        </div>
        {duplicates &&
          (duplicates.length ? (
            duplicates.map(group => (
              <div className="list-row" key={group.sha256}>
                <div>
                  <strong>
                    {group.items[0].filename || 'attachment'} × {group.copies}
                  </strong>
                  <small>{group.items.map(item => item.message).join(', ')}</small>
                </div>
                <span>{bytes(group.wasted_bytes)} wasted</span>
              </div>
            ))
          ) : (
            <p>No duplicate attachments in the archive.</p>
          ))}
      </Collapsible>

      <Collapsible title="Trash and audit">
        <p>Previous copies in Trash still count toward Gmail storage until you empty Trash in Gmail.</p>
        <div className="actions">
          <button
            disabled={busy}
            onClick={() =>
              void work(async () => setTrash(await request<TrashReport>('/api/tools/trash-report', token)))
            }
          >
            Trash report
          </button>
          <button
            disabled={busy}
            onClick={() => void work(async () => setAudit(await request<AuditRow[]>('/api/tools/audit', token)))}
          >
            Show audit log
          </button>
          <button
            disabled={busy}
            onClick={() =>
              void work(async () => {
                const rows = await request<{ operation: string; result?: unknown; error?: string }[]>(
                  '/api/tools/undo-all',
                  token,
                  { apply: false },
                );
                setUndoPlan(rows);
                setUndoPending(rows.length > 0);
              })
            }
          >
            Check undo all
          </button>
          <button
            disabled={busy || !undoPending}
            onClick={() => {
              void ask({
                title: `Undo ${plural(undoPlan?.length ?? 0, 'operation')}?`,
                danger: true,
                confirm: 'Undo all',
                body: (
                  <p>
                    Latest first. Prior copies are recovered from Trash and the replacement emails are moved to Trash.
                  </p>
                ),
              }).then(ok => {
                if (ok)
                  void work(async () => {
                    setUndoPending(false);
                    setUndoPlan(
                      await request('/api/tools/undo-all', token, {
                        apply: true,
                        confirm_count: undoPlan?.length ?? -1,
                      }),
                    );
                    setNotice('Undo finished. Check the results below.');
                  });
              });
            }}
          >
            Undo all
          </button>
        </div>
        {trash && (
          <p>
            <strong>{bytes(trash.trashed_by_mailvault_bytes)}</strong> in Trash from{' '}
            {plural(trash.messages.length, 'MailVault message')} · {trash.mailbox_messages_total} messages in mailbox.
          </p>
        )}
        {audit &&
          (audit.length ? (
            audit.map(row => (
              <div className="list-row" key={row.operation}>
                <div>
                  <strong className="capitalize">{row.kind}</strong>
                  <small>
                    Trashed {row.trashed_message}
                    {row.replacement ? ` · replacement ${row.replacement}` : ''}
                  </small>
                </div>
                <span className="state">{row.state.replaceAll('_', ' ')}</span>
              </div>
            ))
          ) : (
            <p>No operations recorded.</p>
          ))}
        {undoPlan &&
          undoPlan.map(row => (
            <div className="list-row" key={row.operation}>
              <div>
                <strong>
                  {row.error
                    ? 'Cannot undo'
                    : (row.result as { can_undo?: boolean } | undefined)?.can_undo === false
                      ? 'Cannot undo'
                      : undoPending
                        ? 'Can be undone'
                        : 'Undo finished'}
                </strong>
                <small>
                  {row.error ??
                    (typeof row.result === 'object' && row.result && 'source_id' in row.result
                      ? `Brings back the earlier copy (${(row.result as { source_id: string }).source_id}) and moves the changed copy to Trash.`
                      : '')}
                </small>
              </div>
              <span className="state">{row.error ? 'error' : undoPending ? 'ready' : 'done'}</span>
            </div>
          ))}
      </Collapsible>

      <Collapsible title="Weekly scan">
        <p>
          Prints a Windows Task Scheduler command that saves a read-only scan report each Sunday. MailVault does not
          install it; run it yourself.
        </p>
        <div className="field-row">
          <label className="field">
            Report folder
            <input
              value={reportDir}
              placeholder="C:\MailVaultReports"
              onChange={event => setReportDir(event.target.value)}
            />
          </label>
          <button
            disabled={busy || !reportDir.trim()}
            onClick={() =>
              void work(async () => {
                const result = await request<{ command: string }>(
                  `/api/tools/schedule-command?${new URLSearchParams({ report_dir: reportDir.trim() })}`,
                  token,
                );
                setCommand(result.command);
              })
            }
          >
            Show command
          </button>
        </div>
        {command && <pre>{command}</pre>}
      </Collapsible>
      {dialog}
    </>
  );
}
