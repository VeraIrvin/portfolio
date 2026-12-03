import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, test, vi } from 'vitest';
import { App } from '../src/App';
import type { CalendarData } from '../src/calendar';

const now = '2028-02-28T12:00:00+03:00';
const calendar: CalendarData = { timezone: 'Europe/Moscow', server_now: now, range_start: now, range_end: '2028-05-01T00:00:00+03:00', busy: [{ start: '2028-02-29T10:15:00+03:00', end: '2028-02-29T11:00:00+03:00', label: 'Busy', color: '#dddddd' }] };
let requests: { body: Record<string, unknown>; key: string }[];
let responses: (number | 'network')[];
const dialogMethods = Object.getOwnPropertyDescriptors(HTMLDialogElement.prototype);
beforeEach(() => {
  vi.useFakeTimers(); vi.setSystemTime(new Date(now)); localStorage.clear(); requests = []; responses = [];
  Object.defineProperties(HTMLDialogElement.prototype, {
    showModal: { configurable: true, value(this: HTMLDialogElement) { this.setAttribute('open', ''); } },
    close: { configurable: true, value(this: HTMLDialogElement) { this.removeAttribute('open'); } },
  });
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/calendar')) return { ok: true, json: async () => calendar };
    requests.push({ body: JSON.parse(init!.body as string), key: (init!.headers as Record<string, string>)['Idempotency-Key'] });
    const status = responses.shift() ?? 201;
    if (status === 'network') throw new TypeError('Synthetic disconnect');
    return { status, json: async () => status === 201 || status === 200
      ? { message: 'Request sent. This is not a confirmed meeting.' }
      : { detail: 'SYNTHETIC-PRIVATE-DETAIL' } };
  }));
});
afterEach(() => {
  cleanup(); vi.useRealTimers(); vi.unstubAllGlobals();
  for (const key of ['showModal', 'close'] as const) {
    const descriptor = dialogMethods[key];
    if (descriptor) Object.defineProperty(HTMLDialogElement.prototype, key, descriptor);
    else Reflect.deleteProperty(HTMLDialogElement.prototype, key);
  }
});
async function openForm(view: 'Month' | 'Week' = 'Month') {
  render(<App />); await act(async () => {});
  fireEvent.click(screen.getByRole('button', { name: 'Select Tuesday, 29 February 2028' }));
  if (view === 'Week') { fireEvent.click(screen.getByRole('button', { name: /^Week$/ })); await act(async () => {}); }
  screen.getByRole('button', { name: 'Propose a meeting' }).focus();
  fireEvent.click(screen.getByRole('button', { name: 'Propose a meeting' }));
  fireEvent.change(screen.getByLabelText('Name', { exact: true }), { target: { value: '  Synthetic   Guest  ' } });
  fireEvent.change(screen.getByLabelText('Telegram username'), { target: { value: '@Synthetic_Guest' } });
}
function change(label: string, value: string) { fireEvent.change(screen.getByLabelText(label, { exact: true }), { target: { value } }); }
async function send() { fireEvent.click(screen.getByRole('button', { name: 'Send request' })); await act(async () => {}); }

test('Week offers keyboard-friendly free intervals, exact minute entry and explicit next-day duration', async () => {
  await openForm('Week');
  expect((screen.getByLabelText('Date') as HTMLInputElement).value).toBe('2028-02-29');
  fireEvent.change(screen.getByLabelText('Available intervals'), { target: { value: '1' } });
  expect((screen.getByLabelText('Start time') as HTMLInputElement).value).toBe('09:00');
  expect((screen.getByLabelText('End time') as HTMLInputElement).value).toBe('10:15');
  change('Start time', '23:17');
  fireEvent.click(screen.getByRole('button', { name: /^90 min$/ }));
  expect((screen.getByLabelText('End time') as HTMLInputElement).value).toBe('00:47');
  expect((screen.getByLabelText('End on the next day (00:00–01:00)') as HTMLInputElement).checked).toBe(true);
  await send();
  expect(requests[0].body).toMatchObject({ name: 'Synthetic Guest', telegram_username: 'synthetic_guest', date: '2028-02-29', start_time: '23:17', end_time: '00:47', next_day: true });
  expect(screen.getByRole('status').textContent).toBe('Request sent. This is not a confirmed meeting.');
  expect(JSON.stringify(localStorage)).not.toContain('Synthetic');
});

test.each([
  ['10:14', '10:16', 'overlaps Busy'],
  ['00:45', '01:01', '09:00–01:00'],
  ['08:59', '09:30', '09:00–01:00'],
  ['20:00', '19:00', 'end time after'],
])('rejects invalid interval %s–%s without a POST', async (start, end, message) => {
  await openForm(); change('Start time', start); change('End time', end); await send();
  expect(screen.getByRole('alert').textContent).toContain(message); expect(requests).toEqual([]);
});

test('half-open adjacency and configured minimum remain authoritative on the server', async () => {
  await openForm(); change('Start time', '11:00'); change('End time', '11:01'); responses.push(422); await send();
  expect(requests).toHaveLength(1);
  expect(screen.getByRole('alert').textContent).toContain('duration');
  expect(screen.queryByText('SYNTHETIC-PRIVATE-DETAIL')).toBeNull();
});

test('past and unpublished dates cannot submit', async () => {
  await openForm(); change('Date', '2028-02-27');
  fireEvent.submit(screen.getByRole('button', { name: 'Send request' }).closest('form')!); await act(async () => {});
  expect(screen.getByRole('alert').textContent).toContain('future interval');
  change('Date', '2028-05-01');
  fireEvent.submit(screen.getByRole('button', { name: 'Send request' }).closest('form')!); await act(async () => {});
  expect(screen.getByRole('alert').textContent).toContain('published calendar'); expect(requests).toEqual([]);
});

test('network and unavailable retries retain UUID; normalized changes rotate it', async () => {
  await openForm(); responses.push('network', 503, 409, 200);
  await send(); const first = requests[0].key;
  expect(first).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i);
  change('Name', 'Synthetic Guest '); await send(); expect(requests[1].key).toBe(first);
  change('Comment / meeting purpose (optional)', 'Synthetic purpose'); await send(); expect(requests[2].key).not.toBe(first);
  expect(screen.getByRole('alert').textContent).toContain('no longer available');
  await send(); expect(requests[3].key).toBe(requests[2].key);
  expect(screen.getByRole('status').textContent).toBe('Request sent. This is not a confirmed meeting.');
});

test('Escape closes the labelled modal and restores the opener', async () => {
  await openForm();
  const dialog = screen.getByRole('dialog', { name: 'Propose a meeting' });
  // In a browser the native dialog traps focus and dispatches cancel on Escape.
  fireEvent(dialog, new Event('cancel', { cancelable: true }));
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Propose a meeting' }));
});

test('a pending submission blocks repeated clicks and Escape until it settles', async () => {
  await openForm();
  let resolve!: (response: Response) => void;
  vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>(done => { resolve = done; }));
  const form = screen.getByRole('button', { name: 'Send request' }).closest('form')!;
  fireEvent.submit(form); fireEvent.submit(form);
  expect(vi.mocked(fetch).mock.calls.filter(([url]) => url === '/schedule/api/public/meeting-requests')).toHaveLength(1);
  expect((screen.getByRole('button', { name: 'Sending…' }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent(screen.getByRole('dialog'), new Event('cancel', { cancelable: true }));
  expect(screen.getByRole('dialog')).not.toBeNull();
  await act(async () => { resolve(new Response(JSON.stringify({ message: 'Request sent. This is not a confirmed meeting.' }), { status: 201 })); });
  expect(screen.getByRole('status').textContent).toBe('Request sent. This is not a confirmed meeting.');
});

test('a different successful HTTP response does not claim the request was saved', async () => {
  await openForm();
  vi.mocked(fetch).mockResolvedValueOnce(new Response(JSON.stringify({ message: 'Unexpected response' }), { status: 200 }));
  await send();
  expect(screen.getByRole('alert').textContent).toContain('Could not confirm');
  expect((screen.getByRole('button', { name: 'Send request' }) as HTMLButtonElement).disabled).toBe(false);
});
