import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, test, vi } from 'vitest';
import { MiniApp } from '../src/miniApp';
import { ActionEditor } from '../src/miniEditor';

const entry = { ref: 'e7', title: 'Synthetic appointment', category: 'sample', blocking: true, timing: { start: '2026-12-03T10:00:00+03:00', end: '2026-12-03T11:00:00+03:00' } };
let calls: { path: string; options: RequestInit }[];
let ready: () => void;
const dialogMethods = Object.getOwnPropertyDescriptors(HTMLDialogElement.prototype);
const response = (value: unknown, status = 200) => ({ ok: status < 400, status, json: async () => value }) as Response;
function install(options: { authStatus?: number; expires?: number; privateStatus?: number; requestStatus?: string; pending?: unknown[] } = {}) {
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
    calls.push({ path: url, options: init });
    if (url.endsWith('/auth/telegram')) return response({ token: 'synthetic-memory-token', expires_in: options.expires ?? 60, detail: 'must not be displayed' }, options.authStatus);
    if (options.privateStatus) return response({ detail: 'must not be displayed' }, options.privateStatus);
    if (url.includes('/calendar?')) return response({ entries: [entry], categories: [], routines: [], vacations: [], trips: [], exceptions: [] });
    if (url.includes('/pending?')) return response({ items: options.pending || [] });
    if (url.includes('/requests?')) return response({ items: [{ id: 8, name: 'Synthetic guest', telegram_username: '@sample_guest', comment: 'Synthetic note', start: entry.timing.start, end: entry.timing.end, version: 3, status: options.requestStatus || 'pending', conflict: false }] });
    if (url.endsWith('/sync-status')) return response({ status: 'Synthetic sync idle' });
    if (url.endsWith('/dropbox-link')) return response({ status: 'disconnected' });
    if (url.endsWith('/actions/preview')) return response({ revision: 12, text: 'Cancel synthetic appointment?', requires_confirmation: true });
    return response({ text: 'Synthetic change applied', change_id: 1 });
  }));
}
beforeEach(() => {
  calls = []; ready = vi.fn();
  window.Telegram = { WebApp: { initData: 'synthetic-signed-data', ready } };
  Object.defineProperties(HTMLDialogElement.prototype, {
    showModal: { configurable: true, value(this: HTMLDialogElement) { this.setAttribute('open', ''); } },
    close: { configurable: true, value(this: HTMLDialogElement) { this.removeAttribute('open'); } },
  });
});
afterEach(() => {
  cleanup(); delete window.Telegram; vi.unstubAllGlobals(); vi.useRealTimers();
  for (const key of ['showModal', 'close'] as const) {
    const descriptor = dialogMethods[key];
    if (descriptor) Object.defineProperty(HTMLDialogElement.prototype, key, descriptor);
    else Reflect.deleteProperty(HTMLDialogElement.prototype, key);
  }
});

test('missing signed initData ignores URL and unsafe Telegram data without fetching private data', () => {
  install();
  window.history.replaceState({}, '', '/schedule/mini/?init_data=forged');
  window.Telegram = { WebApp: { initData: '', ready, ...{ initDataUnsafe: { user: { id: 1 } } } } };
  render(<MiniApp />);
  expect(screen.getByRole('status').textContent).toContain('owner Telegram chat');
  expect(calls).toEqual([]);
  expect(screen.queryByText('Synthetic appointment')).toBeNull();
  window.history.replaceState({}, '', '/');
});

test('failed authentication displays no backend detail and never loads owner endpoints', async () => {
  install({ authStatus: 401 }); render(<MiniApp />);
  await screen.findByText(/Access unavailable/);
  expect(calls).toHaveLength(1);
  expect(screen.queryByText('must not be displayed')).toBeNull();
  expect(screen.queryByText('Synthetic appointment')).toBeNull();
});

test('authenticated calendar uses event time, memory Bearer and explicit preview confirmation', async () => {
  install(); render(<MiniApp />);
  await screen.findByText('Synthetic sync idle');
  fireEvent.change(screen.getByLabelText('Date', { exact: true }), { target: { value: '2026-12-03' } });
  await screen.findByRole('button', { name: 'Synthetic appointment' });
  expect(screen.getByText('2026-12-03 10:00–11:00')).not.toBeNull();
  expect(screen.queryByText(/^Busy:/)).toBeNull();
  expect(ready).toHaveBeenCalledOnce();
  const auth = calls.find(call => call.path.endsWith('/auth/telegram'))!;
  expect(JSON.parse(String(auth.options.body))).toEqual({ init_data: 'synthetic-signed-data' });
  for (const call of calls) {
    expect(call.options.credentials).toBe('omit'); expect(call.options.cache).toBe('no-store');
    expect(call.path).not.toContain('synthetic-memory-token');
    if (call !== auth) expect((call.options.headers as Record<string, string>).Authorization).toBe('Bearer synthetic-memory-token');
  }
  fireEvent.click(screen.getByRole('button', { name: 'Cancel occurrence' }));
  const dialog = await screen.findByRole('dialog');
  expect(calls.some(call => call.path.endsWith('/actions/apply'))).toBe(false);
  fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm change' }));
  await screen.findByText('Synthetic change applied');
  const apply = calls.find(call => call.path.endsWith('/actions/apply'))!;
  expect(JSON.parse(String(apply.options.body))).toEqual({ action: { name: 'cancel', ref: 'e7' }, revision: 12 });
  expect(localStorage.getItem('synthetic-memory-token')).toBeNull();
});

test('month navigation retains the selected day and day clicks seed event creation', async () => {
  install(); render(<MiniApp />);
  await screen.findByText('Synthetic sync idle');
  const calendar = within(screen.getByRole('region', { name: 'Private calendar' }));
  expect(calendar.queryByRole('button', { name: 'Week' })).toBeNull();
  fireEvent.change(screen.getByLabelText('Date', { exact: true }), { target: { value: '2028-01-31' } });
  await calendar.findByRole('button', { name: '2028-01-31', pressed: true });
  fireEvent.click(calendar.getByRole('button', { name: 'Next month' }));
  await calendar.findByRole('heading', { name: 'February 2028' });
  await calendar.findByRole('button', { name: '2028-02-29', pressed: true });
  expect((screen.getByLabelText('Date', { exact: true }) as HTMLInputElement).value).toBe('2028-02-29');
  fireEvent.click(calendar.getByRole('button', { name: '2028-02-15' }));
  await calendar.findByRole('button', { name: '2028-02-15', pressed: true });
  screen.getByRole('region', { name: 'Edit schedule' }).parentElement!.scrollIntoView = vi.fn();
  fireEvent.click(calendar.getByRole('button', { name: 'Add event' }));
  expect((screen.getByLabelText('Event start') as HTMLInputElement).value).toBe('2028-02-15T09:00');
  fireEvent.click(calendar.getByRole('button', { name: 'Previous month' }));
  await calendar.findByRole('heading', { name: 'January 2028' });
  await calendar.findByRole('button', { name: '2028-01-15', pressed: true });
  fireEvent.click(calendar.getByRole('button', { name: 'Today' }));
  await waitFor(() => expect((screen.getByLabelText('Date', { exact: true }) as HTMLInputElement).value)
    .toBe(new Intl.DateTimeFormat('en-CA', { timeZone: 'Europe/Moscow', year: 'numeric', month: '2-digit', day: '2-digit' }).format(Date.now())));
  expect(calls.filter(call => call.path.includes('/calendar?')).every(call => !call.path.includes('view='))).toBe(true);
});

test('owner authorization failure removes already rendered private workspace', async () => {
  install({ privateStatus: 401 }); render(<MiniApp />);
  await screen.findByText(/Session expired/);
  expect(screen.queryByRole('heading', { name: 'Meeting requests' })).toBeNull();
  expect(screen.queryByText('must not be displayed')).toBeNull();
});

test('session expiry clears private data without another request', async () => {
  vi.useFakeTimers(); install({ expires: 1 });
  await act(async () => { render(<MiniApp />); });
  expect(screen.getByRole('heading', { name: 'Meeting requests' })).not.toBeNull();
  const count = calls.length;
  await act(async () => { vi.advanceTimersByTime(1001); });
  expect(screen.getByRole('status').textContent).toContain('Session expired');
  expect(screen.queryByText('Synthetic guest')).toBeNull();
  expect(calls).toHaveLength(count);
});

test('PDF upload remains protected raw application/pdf and requires review', async () => {
  install(); render(<MiniApp />); await screen.findByText('Synthetic sync idle');
  const file = new File(['%PDF-1.7 synthetic'], 'synthetic.pdf', { type: 'application/pdf' });
  fireEvent.change(screen.getByLabelText('Planner PDF'), { target: { files: [file] } });
  const uploadButton = screen.getByRole('button', { name: 'Review PDF upload' }) as HTMLButtonElement;
  expect(uploadButton.disabled).toBe(false);
  fireEvent.submit(uploadButton.form!);
  expect(calls.some(call => call.path.endsWith('/import'))).toBe(false);
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Confirm change' }));
  await waitFor(() => expect(calls.some(call => call.path.endsWith('/import'))).toBe(true));
  const upload = calls.find(call => call.path.endsWith('/import'))!;
  expect(upload.options.body).toBe(file);
  expect(upload.options.headers).toEqual({ Authorization: 'Bearer synthetic-memory-token', 'Content-Type': 'application/pdf' });
});

test('meeting counterproposal carries optimistic version and contact is ordinary Telegram chat', async () => {
  install(); render(<MiniApp />); await screen.findByText('Synthetic sync idle');
  expect(screen.getByRole('link', { name: 'Contact @sample_guest' }).getAttribute('href')).toBe('https://t.me/sample_guest');
  fireEvent.change(screen.getByLabelText('Counterproposal start'), { target: { value: '2026-12-04T12:00' } });
  fireEvent.change(screen.getByLabelText('Counterproposal end'), { target: { value: '2026-12-04T13:00' } });
  fireEvent.click(screen.getByRole('button', { name: 'Review counterproposal' }));
  expect(calls.some(call => call.path.endsWith('/requests/8/decision'))).toBe(false);
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Confirm change' }));
  await waitFor(() => expect(calls.some(call => call.path.endsWith('/requests/8/decision'))).toBe(true));
  expect(JSON.parse(String(calls.find(call => call.path.endsWith('/requests/8/decision'))!.options.body))).toEqual({ action: 'counter', version: 3, start: '2026-12-04T12:00:00+03:00', end: '2026-12-04T13:00:00+03:00' });
  await waitFor(() => expect((screen.getByLabelText('Counterproposal message (copy and send manually)') as HTMLTextAreaElement).value).toContain('2026-12-04 12:00–13:00'));
});

test('pending review only exposes server-approved decisions', async () => {
  install({ pending: [{ id: 2, kind: 'synthetic ambiguity', proposal: { reason: 'Needs clarification', allowed_actions: ['dismiss'] } }] });
  render(<MiniApp />); await screen.findByText('Synthetic sync idle');
  const queue = screen.getByRole('region', { name: 'Pending review' });
  expect(within(queue).queryByRole('button', { name: /^approve$/ })).toBeNull();
  expect(within(queue).queryByRole('button', { name: /^delete$/ })).toBeNull();
  fireEvent.click(within(queue).getByRole('button', { name: /^dismiss$/ }));
  expect(document.activeElement).toBe(within(screen.getByRole('dialog')).getByRole('button', { name: 'Back' }));
});

test('counterproposed request can be explicitly accepted with the current version', async () => {
  install({ requestStatus: 'counterproposed' }); render(<MiniApp />); await screen.findByText('Synthetic sync idle');
  fireEvent.click(screen.getByRole('button', { name: /^Accept$/ }));
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Confirm change' }));
  await waitFor(() => expect(calls.some(call => call.path.endsWith('/requests/8/decision'))).toBe(true));
  expect(JSON.parse(String(calls.find(call => call.path.endsWith('/requests/8/decision'))!.options.body))).toEqual({ action: 'accept', version: 3 });
});

test('transfer routine preserves empty weekdays rather than creating a Monday rule', () => {
  const preview = vi.fn();
  render(<ActionEditor seed={{ name: 'routine', key: 'synthetic-transfer', category: 'sample', weekdays: '', clock_start: '10:00', clock_end: '11:00', mode: 'transfer' }} onPreview={preview} disabled={false} />);
  fireEvent.click(screen.getByRole('button', { name: 'Preview change' }));
  expect(preview).toHaveBeenCalledWith(expect.objectContaining({ name: 'routine', rule: expect.objectContaining({ weekdays: [], mode: 'transfer' }) }));
});

test('editing a category drops legacy travel margins from its submission', () => {
  const preview = vi.fn();
  render(<ActionEditor seed={{ name: 'category', key: 'sample', label: 'Synthetic category', color: '#C6CBD3', before: 30, after: 45 }} onPreview={preview} disabled={false} />);
  expect(screen.queryByLabelText(/Travel/)).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Preview change' }));
  expect(preview).toHaveBeenCalledWith({ name: 'category', draft: { key: 'sample', name: 'Synthetic category', color: '#c6cbd3', aliases: [], duration: null, blocking: true }, apply_existing: false });
});

test('editing an event submits only its actual interval despite legacy seed margins', () => {
  const preview = vi.fn();
  render(<ActionEditor seed={{ name: 'move', ref: 'e7', title: 'Synthetic appointment', start: '2026-12-03T10:00', end: '2026-12-03T11:00', busy_start: '2026-12-03T09:00', busy_end: '2026-12-03T12:00' }} onPreview={preview} disabled={false} />);
  expect(screen.queryByLabelText(/Busy/)).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Preview change' }));
  expect(preview).toHaveBeenCalledWith({ name: 'move', ref: 'e7', title: 'Synthetic appointment', category: null, times: { start: '2026-12-03T10:00:00+03:00', end: '2026-12-03T11:00:00+03:00' } });
});

test('trip editing retains departure and return as the actual away interval', () => {
  const preview = vi.fn();
  render(<ActionEditor seed={{ name: 'trip', ref: 't7', start: '2026-12-03T10:00', end: '2026-12-04T11:00' }} onPreview={preview} disabled={false} />);
  expect(screen.getByLabelText('Departure')).toHaveProperty('value', '2026-12-03T10:00');
  expect(screen.getByLabelText('Return')).toHaveProperty('value', '2026-12-04T11:00');
  fireEvent.click(screen.getByRole('button', { name: 'Preview change' }));
  expect(preview).toHaveBeenCalledWith({ name: 'trip', ref: 't7', category: null, away: { start: '2026-12-03T10:00:00+03:00', end: '2026-12-04T11:00:00+03:00' } });
});
