import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, test, vi } from 'vitest';
import { App } from '../src/App';
import { addDays, addMonths, clockFormatter, dateKey, midnight, monthDays, segments, timeRange, weekStart, type CalendarData } from '../src/calendar';

const initial = '2028-02-28T20:30:00+03:00';
function calendar(now = initial): CalendarData {
  return { timezone: 'Europe/Moscow', server_now: now, range_start: now, range_end: '2028-05-01T00:00:00+03:00', busy: [
    { start: '2028-02-29T23:30:00+03:00', end: '2028-03-01T00:30:00+03:00', label: 'Busy', color: '#ceddeb' },
    { start: '2028-02-29T10:15:00+03:00', end: '2028-02-29T11:00:00+03:00', label: 'Busy', color: '#e5d9ce' },
    { start: '2028-02-29T10:30:00+03:00', end: '2028-02-29T11:15:00+03:00', label: 'Busy', color: '#ded8e8' },
  ] };
}
async function mount(data = calendar()) {
  vi.stubGlobal('fetch', vi.fn().mockImplementation(async () => ({ ok: true, json: async () => data })));
  render(<App />);
  await act(async () => {});
}
beforeEach(() => { localStorage.clear(); vi.useFakeTimers(); vi.setSystemTime(new Date(initial)); });
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); });

test('Monday-first grids use four to six rows with leap and year boundaries', () => {
  expect(monthDays('2021-02-01')).toHaveLength(28);
  expect(monthDays('2028-02-29')).toHaveLength(35);
  expect(monthDays('2027-05-01')).toHaveLength(42);
  expect(monthDays('2028-02-29')).toContain('2028-02-29');
  expect(weekStart('2028-01-01')).toBe('2027-12-27');
  expect(addMonths('2028-01-31', 1)).toBe('2028-02-29');
  expect(addDays('2028-02-29', 1)).toBe('2028-03-01');
});
test('Moscow instants and midnight splitting do not use the device timezone', () => {
  const instant = Date.parse('2027-12-31T21:00:01Z');
  expect(dateKey(instant)).toBe('2028-01-01');
  expect(clockFormatter.format(instant)).toBe('00:00:01');
  const data = calendar();
  const first = segments(data, midnight('2028-02-29'), midnight('2028-03-01'), midnight('2028-02-28'));
  expect(first.map(item => timeRange(item, true))).toEqual(['10:15–11:00', '10:30–11:15', '23:30–24:00']);
  const second = segments(data, midnight('2028-03-01'), midnight('2028-03-02'), midnight('2028-02-28'));
  expect(second.map(item => timeRange(item, true))).toEqual(['00:00–00:30']);
});
test('true instants clip early-hour boundary segments and exclude the horizon end', () => {
  const data = {
    ...calendar('2028-03-01T00:15:00+03:00'),
    range_end: '2028-04-01T00:00:00+03:00',
    busy: [
      { start: '2028-02-29T23:30:00+03:00', end: '2028-03-01T00:45:00+03:00', label: 'Busy' as const, color: '#ceddeb' },
      { start: '2028-03-31T23:45:00+03:00', end: '2028-04-01T00:30:00+03:00', label: 'Busy' as const, color: '#ceddeb' },
      { start: '2028-04-01T00:00:00+03:00', end: '2028-04-01T00:30:00+03:00', label: 'Busy' as const, color: '#ceddeb' },
    ],
  };
  const early = segments(data, midnight('2028-03-01'), midnight('2028-03-02'), Date.parse(data.server_now));
  expect(early.map(item => timeRange(item))).toEqual(['00:15–00:45']);
  const last = segments(data, midnight('2028-03-31'), midnight('2028-04-01'), Date.parse(data.server_now));
  expect(last.map(item => timeRange(item, true))).toEqual(['23:45–24:00']);
});
test('old week preference cannot replace month selection or month navigation', async () => {
  localStorage.setItem('schedule-view', 'week');
  await mount();
  expect(screen.getByLabelText('Month calendar')).not.toBeNull();
  expect(screen.queryByRole('button', { name: 'Week' })).toBeNull();
  expect(screen.queryByRole('region', { name: /Week calendar/ })).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Select Tuesday, 29 February 2028' }));
  fireEvent.click(screen.getByRole('button', { name: 'Next' })); await act(async () => {});
  expect(screen.getByRole('heading', { name: 'March 2028' })).not.toBeNull();
  expect(screen.getByRole('button', { name: 'Select Wednesday, 29 March 2028', pressed: true })).not.toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Previous' })); await act(async () => {});
  expect(screen.getByRole('button', { name: 'Select Tuesday, 29 February 2028', pressed: true })).not.toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Today' })); await act(async () => {});
  expect(screen.getByRole('button', { name: 'Select Monday, 28 February 2028', pressed: true })).not.toBeNull();
});
test('navigation boundaries, inactive dates, Today and chronological month ranges', async () => {
  await mount();
  expect((screen.getByRole('button', { name: 'Previous' }) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.queryByRole('button', { name: 'Select Sunday, 27 February 2028' })).toBeNull();
  const day = screen.getByRole('button', { name: 'Select Tuesday, 29 February 2028' }).parentElement!;
  expect(within(day).getAllByRole('listitem').map(item => item.textContent)).toEqual(['Busy 10:15–11:00', 'Busy 10:30–11:15', 'Busy 23:30–24:00']);
  fireEvent.click(screen.getByRole('button', { name: 'Next' })); await act(async () => {});
  fireEvent.click(screen.getByRole('button', { name: 'Next' })); await act(async () => {});
  expect((screen.getByRole('button', { name: 'Next' }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(screen.getByRole('button', { name: 'Today' })); await act(async () => {});
  expect(screen.getByRole('heading', { name: 'February 2028' })).not.toBeNull();
});
test('clock seconds do not poll; minute, focus and visibility refresh fail closed', async () => {
  await mount();
  const fetcher = vi.mocked(fetch);
  await act(async () => { vi.advanceTimersByTime(2000); });
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(screen.getByText('20:30:02')).not.toBeNull();
  await act(async () => { vi.advanceTimersByTime(58_000); });
  expect(fetcher).toHaveBeenCalledTimes(2);
  fetcher.mockRejectedValue(new Error('Synthetic failure'));
  await act(async () => { window.dispatchEvent(new Event('focus')); });
  expect(screen.getByRole('status').textContent).toBe('Schedule unavailable');
  expect(screen.queryByLabelText('Month calendar')).toBeNull();
  await act(async () => { document.dispatchEvent(new Event('visibilitychange')); });
  expect(fetcher).toHaveBeenCalledTimes(4);
});
test('server offset and month midnight expand the horizon without clock polling', async () => {
  vi.setSystemTime(new Date('2028-02-01T10:00:00Z'));
  let response = calendar('2028-02-29T23:59:59+03:00');
  vi.stubGlobal('fetch', vi.fn().mockImplementation(async () => ({ ok: true, json: async () => response })));
  render(<App />); await act(async () => {});
  expect(screen.getByText('23:59:59')).not.toBeNull();
  response = { ...calendar('2028-03-01T00:00:00+03:00'), range_end: '2028-06-01T00:00:00+03:00' };
  await act(async () => { vi.advanceTimersByTime(1000); });
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(screen.getByRole('heading', { name: 'March 2028' })).not.toBeNull();
  expect(screen.getByText('00:00:00')).not.toBeNull();
});
test('early Monday busy time stays on its actual month date at range start', async () => {
  const data = { ...calendar('2028-02-28T00:15:00+03:00'), busy: [{ start: '2028-02-28T00:15:00+03:00', end: '2028-02-28T00:45:00+03:00', label: 'Busy' as const, color: '#ceddeb' }] };
  await mount(data);
  const day = screen.getByRole('button', { name: 'Select Monday, 28 February 2028', pressed: true }).parentElement!;
  expect(within(day).getByText('00:15–00:45')).not.toBeNull();
  expect((screen.getByRole('button', { name: 'Previous' }) as HTMLButtonElement).disabled).toBe(true);
});
