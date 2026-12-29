import { useCallback, useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { request } from './api';
import type { ScanProgress } from './api';

export function bytes(amount: number) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  const unit = Math.min(Math.floor(Math.log(Math.max(amount, 1)) / Math.log(1000)), 4);
  return `${(amount / 1000 ** unit).toLocaleString(undefined, { maximumFractionDigits: 1 })} ${units[unit]}`;
}

export const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? '' : 's'}`;

export const CATEGORIES = ['images', 'documents', 'spreadsheets', 'archives', 'video', 'audio', 'other'] as const;
export const categoryLabel = (name: string) => name.charAt(0).toUpperCase() + name.slice(1);
export const categoryIndex = (name: string) => {
  const index = CATEGORIES.indexOf(name as (typeof CATEGORIES)[number]);
  return index < 0 ? CATEGORIES.length - 1 : index;
};

const PATHS: Record<string, ReactNode> = {
  images: (
    <>
      <rect x="3" y="4" width="18" height="16" rx="2" />
      <circle cx="9" cy="10" r="1.6" />
      <path d="m21 16-5-5-9 9" />
    </>
  ),
  documents: (
    <>
      <path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" />
      <path d="M14 3v5h5M9 13h6M9 17h6" />
    </>
  ),
  spreadsheets: (
    <>
      <rect x="3" y="4" width="18" height="16" rx="2" />
      <path d="M3 10h18M3 15h18M9 4v16" />
    </>
  ),
  archives: (
    <>
      <rect x="3" y="4" width="18" height="5" rx="1" />
      <path d="M5 9v10a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9M10 13h4" />
    </>
  ),
  video: (
    <>
      <rect x="3" y="5" width="18" height="14" rx="2" />
      <path d="m10 9 5 3-5 3z" />
    </>
  ),
  audio: (
    <>
      <path d="M9 18V5l11-2v13" />
      <circle cx="6" cy="18" r="3" />
      <circle cx="17" cy="16" r="3" />
    </>
  ),
  other: (
    <>
      <path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" />
      <path d="M14 3v5h5" />
    </>
  ),
  sun: (
    <>
      <circle cx="12" cy="12" r="4" />
      <path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4" />
    </>
  ),
  moon: <path d="M20 14.5A8 8 0 0 1 9.5 4 8 8 0 1 0 20 14.5z" />,
  system: (
    <>
      <rect x="3" y="4" width="18" height="12" rx="2" />
      <path d="M8 20h8M12 16v4" />
    </>
  ),
  up: <path d="m6 15 6-6 6 6" />,
  down: <path d="m6 9 6 6 6-6" />,
  lock: (
    <>
      <rect x="5" y="11" width="14" height="9" rx="2" />
      <path d="M8 11V8a4 4 0 0 1 8 0v3" />
    </>
  ),
  download: <path d="M12 4v11m-5-4 5 5 5-5M5 20h14" />,
};

export function Icon({ name, size = 18 }: { name: string; size?: number }) {
  return (
    <svg
      className="icon"
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      {PATHS[name] ?? PATHS.other}
    </svg>
  );
}

export function Logo({ size = 28 }: { size?: number }) {
  return (
    <svg
      className="logo"
      width={size}
      height={size}
      viewBox="0 0 32 32"
      fill="none"
      stroke="currentColor"
      strokeWidth="2.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <rect x="4" y="7" width="24" height="19" rx="3" />
      <path d="m4.8 9 11.2 8 11.2-8" />
      <rect x="12" y="19" width="8" height="6" rx="1.2" />
      <path d="M14 19v-1.6a2 2 0 0 1 4 0V19" />
    </svg>
  );
}

export type ThemePref = 'light' | 'dark' | 'system';
const THEME_KEY = 'mailvault.theme';

function applyTheme(pref: ThemePref) {
  const dark = pref === 'dark' || (pref === 'system' && matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  document.documentElement.dataset.themePref = pref;
}

export function ThemeToggle() {
  const [pref, setPref] = useState<ThemePref>(() => {
    const stored = window.localStorage.getItem(THEME_KEY);
    return stored === 'light' || stored === 'dark' ? stored : 'system';
  });
  useEffect(() => {
    applyTheme(pref);
    if (pref !== 'system') return;
    const query = matchMedia('(prefers-color-scheme: dark)');
    const listener = () => applyTheme('system');
    query.addEventListener('change', listener);
    return () => query.removeEventListener('change', listener);
  }, [pref]);
  function choose(next: ThemePref) {
    window.localStorage.setItem(THEME_KEY, next);
    setPref(next);
  }
  return (
    <div className="segmented" role="group" aria-label="Theme">
      {(['light', 'dark', 'system'] as const).map(name => (
        <button
          key={name}
          className="icon-button"
          type="button"
          aria-pressed={pref === name}
          aria-label={categoryLabel(name)}
          title={categoryLabel(name)}
          onClick={() => choose(name)}
        >
          <Icon name={name === 'light' ? 'sun' : name === 'dark' ? 'moon' : 'system'} />
        </button>
      ))}
    </div>
  );
}

const FOCUSABLE =
  'a[href],button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),[tabindex]:not([tabindex="-1"])';

export function Modal({
  title,
  children,
  footer,
  onClose,
}: {
  title: string;
  children: ReactNode;
  footer: ReactNode;
  onClose: () => void;
}) {
  const box = useRef<HTMLDivElement>(null);
  const close = useRef(onClose);
  close.current = onClose;
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    const first = box.current?.querySelector<HTMLElement>('[data-autofocus]') ?? box.current;
    first?.focus();
    function onKey(event: KeyboardEvent) {
      if (event.key === 'Escape') {
        event.stopPropagation();
        close.current();
        return;
      }
      if (event.key !== 'Tab' || !box.current) return;
      const items = [...box.current.querySelectorAll<HTMLElement>(FOCUSABLE)];
      if (!items.length) {
        event.preventDefault();
        return;
      }
      const active = document.activeElement;
      if (event.shiftKey && (active === items[0] || active === box.current)) {
        event.preventDefault();
        items[items.length - 1].focus();
      } else if (!event.shiftKey && active === items[items.length - 1]) {
        event.preventDefault();
        items[0].focus();
      }
    }
    document.addEventListener('keydown', onKey, true);
    return () => {
      document.removeEventListener('keydown', onKey, true);
      previous?.focus();
    };
  }, []);
  return (
    <div
      className="backdrop"
      onMouseDown={event => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div className="dialog" role="dialog" aria-modal="true" aria-labelledby="dialog-title" tabIndex={-1} ref={box}>
        <h2 id="dialog-title">{title}</h2>
        <div className="dialog-body">{children}</div>
        <div className="dialog-footer">{footer}</div>
      </div>
    </div>
  );
}

interface ConfirmOptions {
  title: string;
  body: ReactNode;
  confirm: string;
  danger?: boolean;
}

export function useConfirm() {
  const [state, setState] = useState<(ConfirmOptions & { resolve: (value: boolean) => void }) | null>(null);
  const ask = useCallback(
    (options: ConfirmOptions) => new Promise<boolean>(resolve => setState({ ...options, resolve })),
    [],
  );
  function done(value: boolean) {
    state?.resolve(value);
    setState(null);
  }
  const dialog = state && (
    <Modal
      title={state.title}
      onClose={() => done(false)}
      footer={
        <>
          <button type="button" data-autofocus onClick={() => done(false)}>
            Cancel
          </button>
          <button type="button" className={state.danger ? 'destructive' : 'primary'} onClick={() => done(true)}>
            {state.confirm}
          </button>
        </>
      }
    >
      {state.body}
    </Modal>
  );
  return { ask, dialog };
}

export const SLOW_AFTER_SECONDS = 20;
const slowAfter = () => Number(window.localStorage.getItem('mailvault.slowAfterSeconds')) || SLOW_AFTER_SECONDS; // overridable for tests

/** Live status of a running listing, plan or download: emails checked, elapsed time, Cancel, and a hint when slow. */
export function ScanStatus({
  token,
  running,
  verb = 'Checked',
  onCancel,
}: {
  token: string;
  running: boolean;
  verb?: string;
  onCancel: () => void;
}) {
  const [info, setInfo] = useState<ScanProgress | null>(null);
  const [elapsed, setElapsed] = useState(0);
  const [stopping, setStopping] = useState(false);
  useEffect(() => {
    if (!running) {
      setInfo(null);
      setElapsed(0);
      setStopping(false);
      return;
    }
    const started = Date.now();
    let alive = true;
    const tick = window.setInterval(() => setElapsed(Math.floor((Date.now() - started) / 1000)), 500);
    const poll = () =>
      request<ScanProgress>('/api/progress', token)
        .then(next => {
          if (alive) setInfo(next);
        })
        .catch(() => {});
    void poll();
    const timer = window.setInterval(poll, 1000);
    return () => {
      alive = false;
      window.clearInterval(tick);
      window.clearInterval(timer);
    };
  }, [running, token]);
  if (!running) return null;
  const done = info?.done ?? 0;
  const total = info?.total ?? 0;
  return (
    <div className="scan-status" role="status" aria-live="polite">
      <p>
        {total > 0 ? <progress max={total} value={Math.min(done, total)} /> : <progress />}{' '}
        {info?.label
          ? `${info.label}: ${done.toLocaleString()} of ${total > 0 ? total.toLocaleString() : '…'}`
          : `${verb} ${done.toLocaleString()} of ${total > 0 ? `~${total.toLocaleString()}` : '…'} emails`}{' '}
        · {elapsed} s{(stopping || info?.cancelling) && ' · stopping…'}
      </p>
      {elapsed > slowAfter() && (
        <p className="muted small">
          Still working. A large mailbox can take a minute or two. You can cancel and keep what was found so far.
        </p>
      )}
      <button
        type="button"
        disabled={stopping}
        onClick={() => {
          setStopping(true);
          onCancel();
        }}
      >
        Cancel
      </button>
    </div>
  );
}

const HINTS: Record<string, string> = {
  'Back up your attachments': 'Save a copy of your attachments on this PC',
  'Storage by category': 'See which kinds of files use the most space',
  'Rebuild Google Drive links': 'Fix links to files deleted from Google Drive',
  'Batch optimize': 'Clean up many emails at once',
  'Backup bundles': 'Export, verify or import backups',
  'Archive health': 'Check that every backup is intact',
  'Trash and audit': 'Review Trash and what MailVault changed',
  'Weekly scan': 'Check for new large attachments each week',
  'Archived originals': 'Search, open or restore saved emails',
  History: 'Everything MailVault has done, with Undo',
};

/** A card whose details stay folded until you open it. The title and a one-line hint are always visible. */
export function Collapsible({
  title,
  hint,
  className = '',
  defaultOpen = false,
  children,
}: {
  title: string;
  hint?: string;
  className?: string;
  defaultOpen?: boolean;
  children: ReactNode;
}) {
  const note = hint ?? HINTS[title];
  return (
    <section className={`card collapsible ${className}`.trim()}>
      <details open={defaultOpen}>
        <summary>
          <span className="summary-text">
            <h2>{title}</h2>
            {note && <span className="summary-hint">{note}</span>}
          </span>
          <span className="chevron" aria-hidden="true" />
        </summary>
        <div className="collapsible-body">{children}</div>
      </details>
    </section>
  );
}

/** Always-visible status while MailVault is busy: what it is doing, how far along, elapsed time, and Cancel. */
export function ActivityBar({ token, busy }: { token: string; busy: boolean }) {
  const [info, setInfo] = useState<ScanProgress | null>(null);
  const [elapsed, setElapsed] = useState(0);
  const [stopping, setStopping] = useState(false);
  const [local, setLocal] = useState(false);
  useEffect(() => {
    if (!busy) {
      setInfo(null);
      setElapsed(0);
      setStopping(false);
      setLocal(false);
      return;
    }
    const started = Date.now();
    let alive = true;
    const clock = window.setInterval(() => setElapsed(Math.floor((Date.now() - started) / 1000)), 500);
    const poll = () => {
      setLocal(!!document.querySelector('.scan-status')); // a card already shows its own live progress: do not repeat it
      if (token)
        request<ScanProgress>('/api/progress', token)
          .then(next => {
            if (alive) setInfo(next);
          })
          .catch(() => {});
    };
    poll();
    const timer = window.setInterval(poll, 1000);
    return () => {
      alive = false;
      window.clearInterval(clock);
      window.clearInterval(timer);
    };
  }, [busy, token]);
  useEffect(() => {
    document.title = busy ? 'Working… · MailVault' : 'MailVault'; // visible on the browser tab while you look elsewhere
    return () => {
      document.title = 'MailVault';
    };
  }, [busy]);
  if (!busy || local) return null;
  const active = !!info?.active;
  const done = info?.done ?? 0;
  const total = info?.total ?? 0;
  return (
    <div className="activity-bar" role="status" aria-live="polite">
      {active && total > 0 ? (
        <progress max={total} value={Math.min(done, total)} aria-label="Progress" />
      ) : (
        <progress aria-label="Working" />
      )}
      <span>
        {active && info?.label
          ? `${info.label}${total > 0 ? `: ${done.toLocaleString()} of ${total.toLocaleString()}` : '…'}`
          : 'Working…'}{' '}
        · {elapsed} s{stopping || info?.cancelling ? ' · stopping…' : ''}
      </span>
      {active && (
        <button
          type="button"
          disabled={stopping}
          onClick={() => {
            setStopping(true);
            void request('/api/cleanup/cancel', token, {}).catch(() => {});
          }}
        >
          Cancel
        </button>
      )}
      {elapsed > slowAfter() && (
        <small className="muted">Still working. You can keep this tab open; it will say when it is done.</small>
      )}
    </div>
  );
}

/** A message that stays in view (bottom of the window) until dismissed. Successes fade after a while; problems stay. */
export function Toast({
  kind = 'done',
  children,
  onClose,
}: {
  kind?: 'done' | 'problem';
  children: ReactNode;
  onClose: () => void;
}) {
  useEffect(() => {
    if (kind !== 'done') return;
    const timer = window.setTimeout(onClose, 12000);
    return () => window.clearTimeout(timer);
  }, [kind, children]);
  return (
    <div className={`toast ${kind}`} role={kind === 'problem' ? 'alert' : 'status'}>
      <span className="toast-icon" aria-hidden="true">
        {kind === 'problem' ? '!' : '✓'}
      </span>
      <span className="toast-text">{children}</span>
      <button type="button" className="toast-close" aria-label="Dismiss" onClick={onClose}>
        ×
      </button>
    </div>
  );
}

/** A folder path with a "Choose folder…" button that opens Windows' own folder dialog on this PC. */
export function FolderField({
  token,
  label,
  value,
  onChange,
  placeholder,
  disabled,
}: {
  token: string;
  label: string;
  value: string;
  onChange: (path: string) => void;
  placeholder?: string;
  disabled?: boolean;
}) {
  const [picking, setPicking] = useState(false);
  const [problem, setProblem] = useState('');
  async function choose() {
    setPicking(true);
    setProblem('');
    try {
      const reply = await request<{ folder: string | null }>('/api/pick-folder', token, { title: label });
      if (reply.folder) onChange(reply.folder);
    } catch (reason) {
      setProblem(reason instanceof Error ? reason.message : 'Could not open the folder dialog.');
    } finally {
      setPicking(false);
    }
  }
  return (
    <div className="folder-field">
      <label className="field grow">
        {label}
        <input
          value={value}
          placeholder={placeholder ?? 'C:\\Users\\you\\Documents\\MailVault'}
          disabled={disabled}
          onChange={event => onChange(event.target.value)}
        />
      </label>
      <button type="button" disabled={disabled || picking} onClick={() => void choose()}>
        {picking ? 'Waiting for the dialog…' : 'Choose folder…'}
      </button>
      {problem && (
        <small className="feedback error" role="alert">
          {problem}
        </small>
      )}
    </div>
  );
}
