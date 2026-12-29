import assert from 'node:assert/strict';
import { mkdir, readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';

const origin = 'http://127.0.0.1:8765';
const dist = new URL('../dist/', import.meta.url);
const screenshots = new URL('../../docs/screenshots/', import.meta.url); // used in the README
const results = new URL('../test-results/', import.meta.url);

const date = '2026-10-12';
const rowsPage1 = [
  {
    id: 'a1',
    message_id: 'm1',
    part: '1',
    name: 'workshop-recording.mp4',
    type: 'video/mp4',
    category: 'video',
    bytes: 31_200_000,
    eligible: true,
    protected_reason: null,
    sender: 'events@example.test',
    subject: 'Workshop materials and recording',
    date,
    labels: ['INBOX'],
    thread_id: 't1',
    thumb: null,
  },
  {
    id: 'a2',
    message_id: 'm2',
    part: '1',
    name: 'handover.pdf',
    type: 'application/pdf',
    category: 'documents',
    bytes: 9_800_000,
    eligible: true,
    protected_reason: null,
    sender: 'projects@example.test',
    subject: 'October project handover',
    date,
    labels: ['INBOX'],
    thread_id: 't2',
    thumb: null,
  },
  {
    id: 'a3',
    message_id: 'm3',
    part: '1',
    name: 'signed-contract.png',
    type: 'image/png',
    category: 'images',
    bytes: 5_100_000,
    eligible: false,
    protected_reason: 'A legal or financial subject matched.',
    sender: 'legal@example.test',
    subject: 'Signed contract, scanned',
    date,
    labels: ['TRASH'],
    thread_id: 't3',
    thumb: null,
  },
];
const rowsPage2 = [
  {
    id: 'a4',
    message_id: 'm4',
    part: '2',
    name: 'notes.xlsx',
    type: 'application/vnd.ms-excel',
    category: 'spreadsheets',
    bytes: 1_200_000,
    eligible: true,
    protected_reason: null,
    sender: 'projects@example.test',
    subject: 'Budget notes',
    date,
    labels: ['INBOX'],
    thread_id: 't4',
    thumb: null,
  },
];
const totals = {
  video: { count: 1, bytes: 31_200_000, eligible_bytes: 31_200_000 },
  documents: { count: 1, bytes: 9_800_000, eligible_bytes: 9_800_000 },
  images: { count: 1, bytes: 5_100_000, eligible_bytes: 0 },
  spreadsheets: { count: 1, bytes: 1_200_000, eligible_bytes: 1_200_000 },
};
const archive = [
  {
    message_id: 'm1',
    sender: 'events@example.test',
    subject: 'Workshop materials and recording',
    message_date: date,
    size: 38_500_000,
    restore_status: 'restorable',
    attachments: [{ path: '1', filename: 'workshop-recording.mp4', type: 'video/mp4' }],
  },
  {
    message_id: 'm9',
    sender: 'old@example.test',
    subject: 'Deleted from Gmail',
    message_date: date,
    size: 2_000_000,
    restore_status: 'needs_reinsert',
    attachments: [],
  },
];
const optimized = {
  id: 'o1',
  message_id: 'm1',
  kind: 'optimize',
  state: 'complete',
  details: { original_id: 'm1', candidate_id: 'replacement1' },
};
const requests = [];
const attachmentQueries = [];
const removeBodies = [];
const planBodies = [];
const downloadBodies = [];
let holdPlan = null;
let cancelCalls = 0;
const errors = [];
const sessionAccounts = [];
let presets = [];
let reinserted = false;
const removed = [];
let lobby = false;
let driveOn = false;
let relinked = false;
const relinkBodies = [];
const googleSignIns = [];
const backups = [];
const accountList = [
  { email: 'mailvault@example.test', state: 'C:\\Fixture\\one', archive: 'C:\\Fixture\\one\\archive', connected: true },
  { email: 'second@example.test', state: 'C:\\Fixture\\two', archive: 'C:\\Fixture\\two\\archive', connected: false },
];

const browser = await chromium.launch({ channel: process.env.MAILVAULT_TEST_BROWSER || 'msedge' });
try {
  const context = await browser.newContext({
    viewport: { width: 1440, height: 1000 },
    acceptDownloads: true,
    colorScheme: 'light',
  });
  // Cards start folded for people; the flow tests open them as they appear (a flag keeps one page folded to test that).
  await context.addInitScript(() => {
    new MutationObserver(() => {
      if (window.__keepFolded) return;
      document.querySelectorAll('.collapsible > details:not([open])').forEach(item => item.setAttribute('open', ''));
    }).observe(document, { childList: true, subtree: true });
  });
  await context.route('**/*', async route => {
    const request = route.request();
    const url = new URL(request.url());
    assert.equal(url.origin, origin);
    const pathname = url.pathname;
    if (!pathname.startsWith('/api/')) {
      const file = pathname === '/' ? 'index.html' : pathname.slice(1);
      const contentType = file.endsWith('.css')
        ? 'text/css'
        : file.endsWith('.js')
          ? 'application/javascript'
          : 'text/html';
      await route.fulfill({ body: await readFile(new URL(file, dist)), contentType });
      return;
    }
    if (pathname !== '/api/session') assert.equal(request.headers()['x-mailvault-session'], 'fixture-token');
    const data = request.method() === 'GET' ? null : request.postDataJSON();
    if (pathname === '/api/session') {
      const account = request.headers()['x-mailvault-account'] || 'mailvault@example.test';
      sessionAccounts.push(account);
      if (lobby)
        return route.fulfill({
          json: { token: 'fixture-token', account: null, no_accounts: true, connection_saved: false },
        });
      return route.fulfill({
        json: { token: 'fixture-token', account, connection_saved: true, drive_connected: driveOn },
      });
    }
    if (pathname === '/api/relink/scan') {
      const link = {
        name: 'report.pdf',
        size: '4.0 KB',
        status: relinked ? 'ok' : 'gone',
        exact: true,
        match: null,
        reason: '',
      };
      const all = [
        { copy_id: 'c1', subject: 'Quarterly report', sender: 'boss@example.test', date: '', links: [link] },
        {
          copy_id: 'c2',
          subject: 'Fine mail',
          sender: 'a@example.test',
          date: '',
          links: [{ ...link, name: 'ok.pdf', status: 'ok' }],
        },
      ];
      return route.fulfill({
        json: { emails: data?.copy_ids ? all.filter(item => data.copy_ids.includes(item.copy_id)) : all },
      });
    }
    if (pathname === '/api/pick-files')
      return route.fulfill({ json: { files: ['C:/Downloads/3f9a1c0b7e2d-report.pdf'] } });
    if (pathname === '/api/relink/fix') {
      relinkBodies.push(data);
      const row = {
        name: 'report.pdf',
        size: '4.0 KB',
        status: 'gone',
        exact: true,
        match: '3f9a1c0b7e2d-report.pdf',
        reason: '',
      };
      if (!data.apply) return route.fulfill({ json: { files: 1, results: [{ copy_id: 'c1', links: [row] }] } });
      relinked = true;
      return route.fulfill({
        json: {
          files: 1,
          results: [{ copy_id: 'c1', links: [row], relinked: 1, missing: 0, restored_from_drive_trash: 0 }],
        },
      });
    }
    if (pathname === '/api/accounts/google') {
      googleSignIns.push(true);
      lobby = false;
      accountList.push({
        email: 'fourth@example.test',
        state: 'C:\Fixture\four',
        archive: 'C:\Fixture\four\archive',
        connected: true,
      });
      return route.fulfill({
        json: {
          email: 'fourth@example.test',
          added: true,
          state: 'C:\Fixture\four',
          archive: 'C:\Fixture\four\archive',
        },
      });
    }
    if (pathname === '/api/accounts' && lobby) return route.fulfill({ json: [] });
    if (pathname === '/api/accounts') {
      if (data) {
        assert.equal(data.email, 'third@example.test');
        accountList.push({
          email: data.email,
          state: 'C:\\Fixture\\third',
          archive: 'C:\\Fixture\\third\\archive',
          connected: false,
        });
        return route.fulfill({ json: accountList.at(-1) });
      }
      return route.fulfill({ json: accountList });
    }
    if (pathname === '/api/connect') return route.fulfill({ json: { connected: true } });
    if (pathname === '/api/accounts/remove') {
      removed.push(data.email);
      const at = accountList.findIndex(item => item.email === data.email);
      if (at >= 0) accountList.splice(at, 1);
      return route.fulfill({ json: { email: data.email, folders_deleted: true, kept_folder: null } });
    }
    if (pathname === '/api/pick-folder') return route.fulfill({ json: { folder: 'C:/Picked/Folder' } });
    if (pathname === '/api/backup/attachments') {
      backups.push(data);
      return route.fulfill({
        json: { files: 3, bytes: 3000, emails: 2, cancelled: false, folder: data.folder, output_count: 1, outputs: [] },
      });
    }
    if (pathname === '/api/attachments') {
      const params = Object.fromEntries(url.searchParams);
      attachmentQueries.push(params);
      if (params.cursor === 'c2')
        return route.fulfill({
          json: { attachments: rowsPage2, totals, next_cursor: null, messages_fetched: 2, sorted_scope: 'page' },
        });
      const list = params.types ? rowsPage1.filter(row => params.types.split(',').includes(row.category)) : rowsPage1;
      return route.fulfill({
        json: {
          attachments: list,
          totals,
          next_cursor: params.types ? null : 'c2',
          messages_fetched: 4,
          sorted_scope: 'page',
        },
      });
    }
    if (pathname === '/api/storage')
      return route.fulfill({
        json: { estimated_trash_bytes: 7_100_000, explain: 'Gmail still counts Trash toward your storage.' },
      });
    if (pathname === '/api/permissions') {
      return route.fulfill({
        json: {
          drive_connected: false,
          data_stays_on_this_pc: true,
          scopes: [
            {
              name: 'Gmail (modify)',
              allows: ['Read and label mail', 'Insert stripped copies'],
              does_not_allow: ['Permanently delete mail'],
            },
          ],
        },
      });
    }
    if (pathname === '/api/presets') {
      if (data) {
        presets = data.presets;
        return route.fulfill({ json: { presets } });
      }
      return route.fulfill({ json: { presets } });
    }
    if (pathname === '/api/attachments/remove/preview') {
      return route.fulfill({ json: { estimated_bytes_saved: 41_000_000, skipped: [] } });
    }
    if (pathname === '/api/attachments/remove') {
      removeBodies.push(data);
      return route.fulfill({
        json: { results: data.items.map(item => ({ message_id: item.message_id, state: 'complete' })) },
      });
    }
    if (pathname === '/api/cleanup/cancel') {
      cancelCalls++;
      holdPlan?.release();
      return route.fulfill({ json: { cancelled: true } });
    }
    if (pathname === '/api/progress')
      return route.fulfill({
        json: { active: true, kind: 'plan', done: 12, total: 40, cancelling: false, elapsed: 3 },
      });
    if (pathname === '/api/attachments/download') {
      downloadBodies.push(data);
      return route.fulfill({
        body: 'PK-fixture',
        contentType: 'application/zip',
        headers: { 'content-disposition': 'attachment; filename="mailvault-attachments.zip"' },
      });
    }
    if (pathname === '/api/report.csv') return route.fulfill({ body: 'name,bytes\n', contentType: 'text/csv' });
    if (pathname === '/api/cleanup/plan' && holdPlan) {
      await holdPlan.promise; // a slow scan that the user cancels: partial results are kept
      return route.fulfill({
        json: {
          candidates: [{ message_id: 'c1', estimated_bytes_saved: 5_000_000, note: true }],
          skipped: [],
          estimated_bytes_saved: 5_000_000,
          nothing_to_remove: 0,
          cancelled: true,
          checked: 12,
          total: 40,
        },
      });
    }
    if (pathname === '/api/cleanup/plan') {
      planBodies.push(data);
      return route.fulfill({
        json: {
          candidates: [
            { message_id: 'c1', estimated_bytes_saved: 5_000_000, note: true },
            { message_id: 'c2', estimated_bytes_saved: 2_000_000, note: false },
          ],
          skipped: [{ id: 'p1', reason: 'A legal or financial subject matched.' }],
          estimated_bytes_saved: 7_000_000,
          nothing_to_remove: 3,
        },
      });
    }
    if (pathname === '/api/cleanup/run') {
      assert.deepEqual(data.items, [
        { id: 'c1', note: true, planned_bytes: 5_000_000 },
        { id: 'c2', note: false, planned_bytes: 2_000_000 },
      ]);
      return route.fulfill({
        json: { results: data.items.map(item => ({ id: item.id, operation: 'x', state: 'complete' })) },
      });
    }
    if (pathname === '/api/operations') return route.fulfill({ json: [optimized] });
    if (pathname === '/api/rules') {
      if (data) assert.deepEqual(data.domains, ['records.example.test']);
      return route.fulfill({ json: data || { senders: [], domains: [], subjects: [], labels: [] } });
    }
    if (pathname === '/api/archive') {
      assert.equal(url.searchParams.get('status'), 'true');
      return route.fulfill({ json: archive });
    }
    if (pathname === '/api/archive/m1')
      return route.fulfill({ json: { ...archive[0], text: 'Sample message body.', sha256: 'fixture' } });
    if (pathname === '/api/archive/m1/eml')
      return route.fulfill({ body: 'Offline fixture', contentType: 'message/rfc822' });
    if (pathname === '/api/messages/reinsert') {
      assert.equal(data.original_id, 'm9');
      if (data.apply) reinserted = true;
      return route.fulfill({ json: { original_eml_bytes: 2_000_000, state: 'complete' } });
    }
    if (pathname === '/api/messages/replacement1/restore') {
      requests.push(data.apply);
      return route.fulfill({
        json: data.apply
          ? { id: 'o2', message_id: 'replacement1', kind: 'restore', state: 'complete', details: { original_id: 'm1' } }
          : { original_eml_bytes: 38_500_000 },
      });
    }
    throw new Error(`Unexpected dashboard route ${pathname}`);
  });
  const page = await context.newPage();
  page.on('pageerror', error => errors.push(error.message));
  const nav = name => page.getByRole('navigation').getByRole('button', { name, exact: true }).click();
  const theme = () => page.evaluate(() => document.documentElement.dataset.theme);
  // The sign-in link lands on /#session=TOKEN: the page keeps the token for this origin and removes it from the address bar.
  await page.goto(`${origin}/#session=fixture-token`);
  assert.equal(await page.evaluate(() => window.location.hash), '');
  assert.equal(await page.evaluate(() => localStorage.getItem('mailvault.session')), 'fixture-token');

  // Theme toggle: persisted and applied before paint.
  await page.getByRole('heading', { name: 'Free up Gmail space, keep every email' }).waitFor();
  assert.equal(await theme(), 'light');
  await page.getByRole('button', { name: 'Dark', exact: true }).click();
  assert.equal(await theme(), 'dark');
  assert.equal(await page.evaluate(() => localStorage.getItem('mailvault.theme')), 'dark');
  await page.reload();
  assert.equal(await theme(), 'dark');

  // Overview: stat cards, storage bar and the Trash note.
  await page.getByText('47.3 MB', { exact: true }).first().waitFor();
  await page.getByText('Space is freed only after you empty Trash in Gmail.').waitFor();
  await page.getByText('Keeps the sender, date and conversation. Free, runs on this PC, no account.').waitFor();
  await mkdir(screenshots, { recursive: true });
  await mkdir(results, { recursive: true });
  await page.screenshot({ path: fileURLToPath(new URL('overview.png', results)), fullPage: true });
  await page.getByRole('button', { name: 'Light', exact: true }).click();
  assert.equal(await theme(), 'light');
  assert.equal(await page.evaluate(() => localStorage.getItem('mailvault.theme')), 'light');
  await page.screenshot({ path: fileURLToPath(new URL('overview-light.png', results)) });

  // Attachments: filter, select, preview, remove.
  await nav('Attachments');
  await page.getByText('workshop-recording.mp4').waitFor();
  await page.getByText('Protected: A legal or financial subject matched.').waitFor();
  assert.equal(await page.getByLabel('Select signed-contract.png').isDisabled(), false); // protected rows can be downloaded
  await page.getByRole('button', { name: /^Images/ }).click();
  await page.getByText('workshop-recording.mp4').waitFor({ state: 'detached' });
  assert.equal(attachmentQueries.at(-1).types, 'images');
  await page.getByRole('button', { name: /^Images/ }).click();
  await page.getByText('workshop-recording.mp4').waitFor();
  await page.getByLabel('Attachment size').selectOption('1000000');
  await page.getByRole('textbox', { name: 'Sender' }).fill('projects@example.test');
  await page.getByRole('button', { name: 'Search', exact: true }).click();
  await page.waitForFunction(() => true);
  assert.equal(attachmentQueries.at(-1).min_bytes, '1000000');
  assert.equal(attachmentQueries.at(-1).sender, 'projects@example.test');
  await page.getByRole('textbox', { name: 'Sender' }).fill('');
  await page.getByLabel('Attachment size').selectOption('0');
  await page.getByRole('button', { name: 'Search', exact: true }).click();
  await page.getByLabel('Select handover.pdf').waitFor();
  await page.getByLabel('Sort by').selectOption('bytes');
  await page.getByLabel('Select handover.pdf').waitFor();
  assert.equal(attachmentQueries.at(-1).sort, 'bytes');

  // Presets
  await page.getByLabel('Save current filters as').fill('Big files');
  await page.getByRole('button', { name: 'Save preset' }).click();
  await page.getByText('Preset "Big files" saved.').waitFor();
  assert.equal(presets[0].name, 'Big files');
  await page.getByLabel('Presets').selectOption('Big files');
  await page.getByRole('button', { name: 'Delete preset' }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Delete preset' }).click();
  await page.getByText('Preset "Big files" deleted.').waitFor();
  assert.deepEqual(presets, []);

  // Protected row: download is allowed, removal is not offered for it.
  await page.getByLabel('Select signed-contract.png').check();
  await page.getByRole('button', { name: 'Remove 0 attachments (0 B)' }).waitFor();
  assert.equal(await page.getByRole('button', { name: /^Remove 0 attachments/ }).isDisabled(), true);
  await page.getByText('1 protected file can be downloaded but not removed.').waitFor();
  await page.getByLabel('Select signed-contract.png').uncheck();
  await page.getByLabel('Select all removable (2)').check();
  await page.getByRole('button', { name: 'Remove 2 attachments (41 MB)' }).waitFor();
  await page.getByText('Download only: nothing is changed in Gmail.').waitFor();
  const zip = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download selected (ZIP)' }).click();
  assert.equal((await zip).suggestedFilename(), 'mailvault-attachments.zip');
  assert.deepEqual(downloadBodies[0], {
    items: [
      { message_id: 'm1', parts: ['1'] },
      { message_id: 'm2', parts: ['1'] },
    ],
  });
  await page.getByText('Nothing was changed in Gmail.').waitFor();
  await page.screenshot({ path: fileURLToPath(new URL('attachments.png', results)) });
  await page.screenshot({
    path: fileURLToPath(new URL('readme-pick.png', screenshots)),
    clip: { x: 130, y: 469, width: 1180, height: 520 }, // README pair: keep both the same size
  });
  await page.getByRole('button', { name: 'Remove 2 attachments (41 MB)' }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByRole('heading', { name: 'Remove from mailvault@example.test?' }).waitFor();
  assert.equal(await dialog.getAttribute('aria-modal'), 'true');
  for (let i = 0; i < 5; i++) await page.keyboard.press('Tab'); // focus trap: Tab never leaves the dialog
  assert.equal(await page.evaluate(() => !!document.activeElement?.closest('[role="dialog"]')), true);
  await page.keyboard.press('Escape');
  await dialog.waitFor({ state: 'detached' });
  await page.getByRole('button', { name: 'Remove 2 attachments (41 MB)' }).click();
  await dialog.getByRole('button', { name: 'Remove attachments' }).click();
  await page.getByText('Attachments were removed from').waitFor();
  assert.deepEqual(removeBodies[0].items, [
    { message_id: 'm1', parts: ['1'], planned_bytes: 31_200_000 },
    { message_id: 'm2', parts: ['1'], planned_bytes: 9_800_000 },
  ]);
  assert.equal(removeBodies[0].store, 'none');
  assert.equal(removeBodies[0].note, true);
  await page.getByRole('button', { name: 'Load more' }).click();
  await page.getByText('notes.xlsx').waitFor();
  assert.equal(attachmentQueries.at(-1).cursor, 'c2');
  const csv = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download CSV report' }).click();
  assert.equal((await csv).suggestedFilename(), 'mailvault-report.csv');

  // Free up space
  await nav('Free up space');
  await page.getByText('Keeps the sender, date and conversation. Free, runs on this PC, no account.').waitFor();
  // A slow scan shows progress, elapsed time and a hint; Cancel stops it and keeps the partial plan.
  await page.evaluate(() => localStorage.setItem('mailvault.slowAfterSeconds', '1'));
  let releasePlan;
  holdPlan = {
    promise: new Promise(resolve => {
      releasePlan = resolve;
    }),
    release: () => releasePlan(),
  };
  await page.getByRole('button', { name: 'Find what can be removed' }).click();
  await page.getByText(/Checked 12 of ~40 emails/).waitFor();
  await page.getByText(/Still working/).waitFor();
  await page.screenshot({ path: fileURLToPath(new URL('progress.png', results)) });
  await page.locator('.scan-status').getByRole('button', { name: 'Cancel' }).click();
  await page.getByText('Stopped after checking 12 of 40 emails.').waitFor();
  assert.equal(cancelCalls, 1);
  holdPlan = null;
  await page.evaluate(() => localStorage.removeItem('mailvault.slowAfterSeconds'));
  await nav('Overview');
  await nav('Free up space');
  await page.getByLabel('video', { exact: true }).uncheck();
  await page.getByLabel('Attachment size').selectOption('1000000');
  await page.getByRole('button', { name: 'Find what can be removed' }).click();
  await page.getByText('freeing about').waitFor();
  assert.deepEqual(planBodies[0].kinds, ['images', 'documents', 'spreadsheets', 'archives', 'audio', 'other']);
  assert.equal(planBodies[0].min_bytes, 1_000_000);
  await page.screenshot({ path: fileURLToPath(new URL('cleanup-plan.png', results)) });
  await page.screenshot({
    path: fileURLToPath(new URL('readme-preview.png', screenshots)),
    clip: { x: 130, y: 214, width: 1180, height: 520 }, // README pair: keep both the same size
  });
  await page.getByRole('button', { name: 'Remove attachments from 2 emails' }).click();
  await page.getByRole('dialog').waitFor();
  await page.screenshot({ path: fileURLToPath(new URL('confirm.png', results)) });
  await page.getByRole('dialog').getByRole('button', { name: 'Cancel' }).click();
  await page.getByRole('button', { name: 'Remove attachments from 2 emails' }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Remove attachments' }).click();
  await page.getByText('Done. Attachments removed from 2 emails.').first().waitFor();

  // Restore
  await nav('Restore');
  await page.getByText('Needs re-insert', { exact: true }).waitFor();
  await page.getByText('Restorable', { exact: true }).waitFor();
  await page.getByRole('button', { name: 'Restore original' }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Restore original' }).click();
  await page.getByText('Restoration verified. Stripped copy moved to Trash.').waitFor();
  assert.deepEqual(requests, [false, true]);
  await page.getByRole('button', { name: 'Re-insert from archive' }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Re-insert from archive' }).click();
  await page.getByText('Original re-inserted from the archive.').waitFor();
  assert.equal(reinserted, true);
  await page.waitForTimeout(700); // let the toast finish fading in
  await page.screenshot({ path: fileURLToPath(new URL('restore.png', results)), fullPage: true });
  await page.getByRole('button', { name: 'Open backup' }).first().click();
  await page.getByText('Sample message body.').waitFor();
  const download = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download original EML' }).click();
  assert.equal((await download).suggestedFilename(), 'm1.eml');
  await page.keyboard.press('Escape');

  // Settings
  await nav('Settings');
  await page.getByText('Permanently delete mail').waitFor();
  await page.getByLabel('Sender domains').fill('records.example.test');
  await page.getByRole('button', { name: 'Save exclusions' }).click();
  await page.getByText('Exclusions saved for this Gmail account.').waitFor();
  await page.getByText('Add by address, with your own folders').click();
  await page.getByLabel('Gmail address').fill('third@example.test');
  await page.getByRole('button', { name: 'Add and sign in', exact: true }).click();
  await page.getByText('Signed in and switched to third@example.test.').waitFor();
  assert.equal(sessionAccounts.at(-1), 'third@example.test');
  await page.getByLabel('Account', { exact: true }).selectOption('second@example.test');
  await page.getByText('Switched to second@example.test.').waitFor();
  assert.equal(sessionAccounts.at(-1), 'second@example.test');

  await nav('Settings');
  await page.getByRole('button', { name: 'Remove account' }).last().click();
  await page.getByRole('button', { name: 'Remove account' }).last().click();
  await page.getByText('third@example.test removed.').waitFor();
  assert.deepEqual(removed, ['third@example.test']);

  // Home page backup with the folder picker
  await nav('Overview');
  await page.getByRole('button', { name: 'Choose folder…' }).click();
  await page.getByLabel('Save to this folder').waitFor();
  await page.waitForFunction(() => document.querySelector('.backup-card input')?.value === 'C:/Picked/Folder');
  await page.getByRole('button', { name: 'Download audio attachments' }).click();
  await page.getByText(/Saved 3 files/).waitFor();
  assert.deepEqual(backups.at(-1), { folder: 'C:/Picked/Folder', zip: true, kinds: ['audio'] });

  // Tools: rebuild Drive links from picked files
  await nav('Tools');
  await page.getByRole('button', { name: 'Check Drive links' }).click();
  await page.getByText("2 emails with Drive links: 1 working, 0 in Drive's Trash, 1 deleted.").waitFor();
  await page.getByText('report.pdf (4.0 KB): Deleted from Drive').waitFor();
  await page.getByRole('button', { name: 'Choose files…' }).click();
  await page.getByText('will use 3f9a1c0b7e2d-report.pdf').waitFor();
  assert.deepEqual(relinkBodies.at(-1), {
    files: ['C:/Downloads/3f9a1c0b7e2d-report.pdf'],
    apply: false,
    copy_ids: ['c1'],
  });
  await page.getByRole('button', { name: 'Rebuild 1 link' }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Rebuild links' }).click();
  await page.getByText('Rebuilt 1 link.').waitFor();
  await page.getByText("2 emails with Drive links: 2 working, 0 in Drive's Trash, 0 deleted.").waitFor();
  assert.equal(relinkBodies.at(-1).apply, true);
  await page.waitForTimeout(700);
  await page.screenshot({ path: fileURLToPath(new URL('relink.png', results)), fullPage: false });

  // With Drive connected, linked attachments go to Drive by default
  driveOn = true;
  const drive = await context.newPage();
  await drive.addInitScript(() => localStorage.setItem('mailvault.account', 'mailvault@example.test'));
  await drive.goto(origin);
  await drive.getByRole('navigation').getByRole('button', { name: 'Free up space' }).click();
  await drive.getByLabel('Save attachments to a linked folder and link them in the email').check();
  assert.equal(await drive.getByRole('radio', { name: 'Google Drive' }).isChecked(), true);
  await drive.screenshot({ path: fileURLToPath(new URL('drive.png', results)) });
  await drive.close();
  driveOn = false;

  // Cards are folded until clicked
  const folded = await context.newPage();
  await folded.addInitScript(() => {
    window.__keepFolded = true;
  });
  await folded.goto(origin);
  await folded.getByText('Back up your attachments').first().waitFor();
  assert.equal(await folded.getByLabel('Save to this folder').isVisible(), false);
  await folded.getByText('Back up your attachments').first().click();
  await folded.getByLabel('Save to this folder').waitFor();
  await folded.close();

  // First run: no accounts yet, the welcome screen signs in with Google (no typed address)
  lobby = true;
  const fresh = await context.newPage();
  await fresh.goto(origin);
  await fresh.getByRole('heading', { name: 'Welcome to MailVault' }).waitFor();
  await fresh.getByText('Google says').click();
  await fresh.getByText('Go to MailVault (unsafe)').waitFor();
  await fresh.getByRole('button', { name: 'Sign in with Google' }).click();
  await fresh.getByText('Signed in as fourth@example.test.', { exact: false }).waitFor();
  await fresh.getByRole('navigation').waitFor();
  assert.equal(sessionAccounts.at(-1), 'fourth@example.test');
  assert.equal(googleSignIns.length, 1);
  await fresh.close();

  // Mobile
  await page.setViewportSize({ width: 375, height: 812 });
  await nav('Attachments');
  await page.getByText('workshop-recording.mp4').waitFor();
  await page.getByLabel('Select handover.pdf').check();
  await page.getByRole('button', { name: /^Remove 1 attachment/ }).waitFor();
  assert.ok((await page.evaluate(() => document.documentElement.scrollWidth)) <= 375);
  await page.screenshot({ path: fileURLToPath(new URL('mobile.png', results)) });
  await nav('Overview');
  await page.getByText('47.3 MB', { exact: true }).first().waitFor();
  assert.ok((await page.evaluate(() => document.documentElement.scrollWidth)) <= 375);
  assert.deepEqual(errors, []);
  console.log('Desktop and mobile dashboard flows passed. Screenshots use synthetic data.');
} finally {
  await browser.close();
}
