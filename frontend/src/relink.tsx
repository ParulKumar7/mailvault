import { useState } from 'react';
import { request } from './api';
import { Collapsible, useConfirm } from './ui';

interface LinkRow {
  name: string;
  size: string;
  status: 'ok' | 'trashed' | 'gone';
  exact: boolean;
  match: string | null;
  reason: string;
}
interface EmailLinks {
  copy_id: string;
  subject: string;
  sender: string;
  date: string;
  links: LinkRow[];
}
interface FixResult {
  copy_id: string;
  links?: LinkRow[];
  error?: string;
  relinked?: number;
  missing?: number;
  restored_from_drive_trash?: number;
  operation?: { details?: { candidate_id?: string } } | null;
}
interface FixReply {
  files: number;
  results: FixResult[];
}

interface Props {
  token: string;
  busy: boolean;
  work: (action: () => Promise<void>) => Promise<void>;
  setNotice: (text: string) => void;
}

const statusText = { ok: 'Works', trashed: 'In Drive Trash', gone: 'Deleted from Drive' } as const;
const fileName = (path: string) => path.split(/[\\/]/).pop() ?? path;

export function RelinkCard({ token, busy, work, setNotice }: Props) {
  const { ask, dialog } = useConfirm();
  const [emails, setEmails] = useState<EmailLinks[] | null>(null);
  const [files, setFiles] = useState<string[]>([]);
  const [preview, setPreview] = useState<FixReply | null>(null);
  const [done, setDone] = useState<FixReply | null>(null);

  const broken = (emails ?? []).filter(email => email.links.some(link => link.status !== 'ok'));
  const count = (status: LinkRow['status']) =>
    (emails ?? []).reduce((sum, email) => sum + email.links.filter(link => link.status === status).length, 0);
  const planned = (preview?.results ?? []).reduce(
    (sum, item) => sum + (item.links ?? []).filter(link => link.status === 'gone' && link.match).length,
    0,
  );
  const fromTrash = (preview?.results ?? []).reduce(
    (sum, item) => sum + (item.links ?? []).filter(link => link.status === 'trashed').length,
    0,
  );

  function check(full = false) {
    return work(async () => {
      const reply = await request<{ emails: EmailLinks[] }>('/api/relink/scan', token, full ? { full: true } : {});
      setEmails(reply.emails);
      setPreview(null);
      setDone(null);
    });
  }

  function previewWith(paths: string[]) {
    return work(async () => {
      setFiles(paths);
      setDone(null);
      setPreview(
        paths.length
          ? await request<FixReply>('/api/relink/fix', token, {
              files: paths,
              apply: false,
              copy_ids: broken.map(email => email.copy_id),
            })
          : null,
      );
    });
  }

  async function choose() {
    let picked: string[] = [];
    await work(async () => {
      picked = (
        await request<{ files: string[] }>('/api/pick-files', token, {
          title: 'Choose the files you downloaded from Google Drive',
        })
      ).files;
    });
    if (picked.length) await previewWith([...new Set([...files, ...picked])]);
  }

  async function fix() {
    const parts = [
      planned &&
        `upload ${planned} file${planned === 1 ? '' : 's'} to the "MailVault attachments" folder in Drive and put in new email copies with working links`,
      fromTrash && `take ${fromTrash} file${fromTrash === 1 ? '' : 's'} out of Drive's Trash`,
    ].filter(Boolean);
    if (
      !(await ask({
        title: 'Rebuild Drive links?',
        confirm: 'Rebuild links',
        body: (
          <p>
            MailVault will {parts.join(' and ')}. Each old copy goes to Gmail's Trash; it can be undone from Tools, Undo
            everything.
          </p>
        ),
      }))
    )
      return;
    return work(async () => {
      const reply = await request<FixReply>('/api/relink/fix', token, {
        files,
        apply: true,
        copy_ids: broken.map(email => email.copy_id),
      });
      setDone(reply);
      setPreview(null);
      setFiles([]);
      const relinked = reply.results.reduce((sum, item) => sum + (item.relinked ?? 0), 0);
      const restored = reply.results.reduce((sum, item) => sum + (item.restored_from_drive_trash ?? 0), 0);
      const failed = reply.results.filter(item => item.error).length;
      setNotice(
        `Rebuilt ${relinked} link${relinked === 1 ? '' : 's'}${restored ? `, restored ${restored} from Drive's Trash` : ''}${failed ? `; ${failed} email(s) could not be fixed (see below)` : ''}.`,
      );
      // Re-check only the emails just touched (new copies included), not the whole mailbox again.
      const touched = reply.results.map(item => item.operation?.details?.candidate_id ?? item.copy_id);
      const fresh = (await request<{ emails: EmailLinks[] }>('/api/relink/scan', token, { copy_ids: touched })).emails;
      setEmails(old => [
        ...(old ?? []).filter(email => !reply.results.some(item => item.copy_id === email.copy_id)),
        ...fresh,
      ]);
    });
  }

  return (
    <Collapsible title="Rebuild Google Drive links" className="relink-card">
      <p>
        If you deleted attachments from the "MailVault attachments" folder in Google Drive, their links in your emails
        stop working. Choose the files you downloaded from Drive and MailVault puts them back and fixes the links. It
        uses only the files you pick and the emails in Gmail, not the backups on this PC.
      </p>
      <div className="actions">
        <button className="primary" disabled={busy} onClick={() => void check()}>
          Check Drive links
        </button>
        <button
          type="button"
          className="link-button"
          disabled={busy}
          title="Look through every email again, in case some were not found. Slower."
          onClick={() => void check(true)}
        >
          Search whole mailbox again
        </button>
        {emails && broken.length > 0 && (
          <button disabled={busy} onClick={() => void choose()}>
            Choose files…
          </button>
        )}
      </div>
      {emails && (
        <p role="status">
          {emails.length === 0
            ? 'No emails with Google Drive links yet.'
            : `${emails.length} email(s) with Drive links: ${count('ok')} link(s) work, ${count('trashed')} in Drive's Trash, ${count('gone')} deleted.`}
        </p>
      )}
      {emails && broken.length > 0 && !preview && (
        <ul className="relink-list">
          {broken.map(email => (
            <li key={email.copy_id}>
              <strong>{email.subject || '(no subject)'}</strong> <small>{email.sender}</small>
              <ul>
                {email.links
                  .filter(link => link.status !== 'ok')
                  .map(link => (
                    <li key={link.name + link.size}>
                      {link.name} ({link.size}): {statusText[link.status]}
                    </li>
                  ))}
              </ul>
            </li>
          ))}
        </ul>
      )}
      {files.length > 0 && (
        <p className="muted">
          {files.length} file(s) chosen: {files.slice(0, 5).map(fileName).join(', ')}
          {files.length > 5 ? ', …' : ''}{' '}
          <button
            type="button"
            className="link-button"
            disabled={busy}
            onClick={() => {
              setFiles([]);
              setPreview(null);
            }}
          >
            Clear
          </button>
        </p>
      )}
      {preview && (
        <>
          <ul className="relink-list">
            {preview.results.map(item => (
              <li key={item.copy_id}>
                {item.error ? (
                  <span className="error-text">{item.error}</span>
                ) : (
                  <ul>
                    {(item.links ?? [])
                      .filter(link => link.status !== 'ok')
                      .map(link => (
                        <li key={link.name + link.size}>
                          {link.name} ({link.size}):{' '}
                          {link.status === 'trashed'
                            ? "will be taken out of Drive's Trash"
                            : link.match
                              ? `will use ${link.match}`
                              : `not fixed: ${link.reason}`}
                        </li>
                      ))}
                  </ul>
                )}
              </li>
            ))}
          </ul>
          <div className="actions">
            <button className="primary" disabled={busy || planned + fromTrash === 0} onClick={() => void fix()}>
              Rebuild {planned + fromTrash} link{planned + fromTrash === 1 ? '' : 's'}
            </button>
          </div>
        </>
      )}
      {done && done.results.some(item => item.error) && (
        <ul className="relink-list">
          {done.results
            .filter(item => item.error)
            .map(item => (
              <li key={item.copy_id} className="error-text">
                {item.error}
              </li>
            ))}
        </ul>
      )}
      {dialog}
    </Collapsible>
  );
}
