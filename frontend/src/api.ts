export interface AccountEntry {
  email: string;
  state: string;
  archive: string;
  connected: boolean;
}
export const selected = { email: '' };
export const hooks = { onLocked: () => {} };
/** The sign-in link redirects to /#session=TOKEN. The fragment never reaches a server, and localStorage belongs to
 * this exact origin (port included), so other services on 127.0.0.1 that may see the cookie never see the token. */
const TOKEN_KEY = 'mailvault.session';
const launch = /^#session=([\w-]+)$/.exec(window.location.hash);
if (launch) {
  window.localStorage.setItem(TOKEN_KEY, launch[1]);
  window.history.replaceState(null, '', window.location.pathname + window.location.search);
}
const sessionToken = (token: string) => token || window.localStorage.getItem(TOKEN_KEY) || '';
/** Forget the stored token, but only if it is the one that failed: another tab may already hold a newer one. */
export function forgetToken(used: string) {
  if (window.localStorage.getItem(TOKEN_KEY) === used) window.localStorage.removeItem(TOKEN_KEY);
}
function ended(status: number, used: string) {
  if (status !== 401) return;
  forgetToken(used);
  hooks.onLocked();
}
const accountHeader = (): Record<string, string> => (selected.email ? { 'X-MailVault-Account': selected.email } : {});
export interface Session {
  token: string;
  account: string;
  connection_saved: boolean;
  connection_state?: string;
  max_connection_days?: number;
  restart_needed?: boolean;
  drive_state?: string;
  drive_connected?: boolean;
  no_accounts?: boolean;
}
export interface SignedIn {
  email: string;
  added: boolean;
  state: string;
  archive: string;
}
/** Opens Google's account chooser in a new tab; MailVault learns the address from Google. */
export async function signInWithGoogle(token: string): Promise<SignedIn> {
  const result = await request<SignedIn>('/api/accounts/google', token, {});
  selected.email = result.email;
  window.localStorage.setItem('mailvault.account', result.email);
  return result;
}
export interface AttachmentRow {
  id: string;
  message_id: string;
  part: string | number[];
  name: string;
  type: string;
  category: string;
  bytes: number;
  eligible: boolean;
  protected_reason?: string | null;
  sender: string;
  subject: string;
  date: string;
  labels: string[];
  thread_id?: string;
  thumb?: string | null;
}
export interface CategoryTotal {
  count: number;
  bytes: number;
  eligible_bytes: number;
}
export interface AttachmentsPage {
  attachments: AttachmentRow[];
  totals: Record<string, CategoryTotal>;
  next_cursor: string | null;
  sorted_scope?: string;
  cancelled?: boolean;
}
export interface ScanProgress {
  active: boolean;
  kind: string;
  done: number;
  total: number;
  cancelling: boolean;
  elapsed: number;
  label?: string;
}
export interface Preset {
  name: string;
  filters: Record<string, unknown>;
}
export interface StorageInfo {
  estimated_trash_bytes: number;
  explain?: string;
}
export interface PermissionScope {
  name: string;
  allows: string[];
  does_not_allow: string[];
}
export interface Permissions {
  scopes: PermissionScope[];
  drive_connected: boolean;
  data_stays_on_this_pc: boolean;
}
export interface ArchiveAttachment {
  path: string;
  filename: string;
  type: string;
}
export interface ArchiveEntry {
  message_id: string;
  sender: string;
  subject: string;
  message_date: string;
  size: number;
  restore_status?: 'restorable' | 'needs_reinsert' | 'in_gmail';
  attachments: ArchiveAttachment[];
}
export interface ArchivedMessage {
  subject: string;
  sender: string;
  text: string;
  sha256: string;
  attachments: ArchiveAttachment[];
}
export interface Operation {
  id: string;
  message_id: string;
  kind: string;
  state: string;
  details: { original_id: string; candidate_id?: string; observed_internal_date?: string };
}

export async function request<T>(path: string, token = '', body?: object, method?: string): Promise<T> {
  const used = sessionToken(token);
  const response = await fetch(path, {
    method: method ?? (body === undefined ? 'GET' : 'POST'),
    headers: {
      'X-MailVault-Session': used,
      ...accountHeader(),
      ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  ended(response.status, used);
  if (path === '/api/logout' && response.ok) forgetToken(used);
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    const detail = Array.isArray(data?.detail)
      ? data.detail
          .map(
            (item: { loc?: unknown[]; msg?: string }) =>
              `${(item.loc ?? []).slice(1).join('.')}: ${item.msg ?? 'invalid'}`,
          )
          .join('; ')
      : data?.detail;
    throw new Error(typeof detail === 'string' && detail ? detail : `Request failed (HTTP ${response.status}).`);
  }
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

function saveBlob(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.download = filename;
  link.href = url;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export async function download(path: string, token: string, filename: string) {
  const used = sessionToken(token);
  const response = await fetch(path, { headers: { 'X-MailVault-Session': used, ...accountHeader() } });
  ended(response.status, used);
  if (!response.ok) throw new Error(`Download failed (HTTP ${response.status}).`);
  saveBlob(await response.blob(), filename);
}

/** Read-only ZIP of chosen attachments: POST with the session header, then save the blob. */
export async function downloadZip(
  token: string,
  items: { message_id: string; parts: (string | number[])[] }[],
  filename: string,
) {
  const used = sessionToken(token);
  const response = await fetch('/api/attachments/download', {
    method: 'POST',
    headers: { 'X-MailVault-Session': used, ...accountHeader(), 'Content-Type': 'application/json' },
    body: JSON.stringify({ items }),
  });
  ended(response.status, used);
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    throw new Error(typeof data?.detail === 'string' ? data.detail : `Download failed (HTTP ${response.status}).`);
  }
  saveBlob(await response.blob(), filename);
}
