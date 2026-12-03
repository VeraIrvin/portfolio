export const ZONE = 'Europe/Moscow';
export const DAY = 86_400_000;
export type Busy = { start: string; end: string; label: 'Busy'; color: string };
export type CalendarData = { timezone: string; server_now: string; range_start: string; range_end: string; busy: Busy[] };
export type Segment = { start: number; end: number; color: string };
const dateFormatter = new Intl.DateTimeFormat('en-CA', { timeZone: ZONE, year: 'numeric', month: '2-digit', day: '2-digit' });
export const clockFormatter = new Intl.DateTimeFormat('en-GB', { timeZone: ZONE, hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });
export const longDateFormatter = new Intl.DateTimeFormat('en-GB', { timeZone: ZONE, weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });
export const monthFormatter = new Intl.DateTimeFormat('en-GB', { timeZone: ZONE, month: 'long', year: 'numeric' });
const timeFormatter = new Intl.DateTimeFormat('en-GB', { timeZone: ZONE, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
export function dateKey(instant: number): string {
  const parts = dateFormatter.formatToParts(instant);
  return ['year', 'month', 'day'].map(type => parts.find(part => part.type === type)!.value).join('-');
}
export const midnight = (date: string) => Date.parse(`${date}T00:00:00+03:00`);
export const addDays = (date: string, count: number) => dateKey(midnight(date) + count * DAY);
export const monthStart = (date: string) => `${date.slice(0, 7)}-01`;
export function addMonths(date: string, count: number): string {
  const target = new Date(`${monthStart(date)}T12:00:00Z`);
  target.setUTCMonth(target.getUTCMonth() + count);
  const last = new Date(Date.UTC(target.getUTCFullYear(), target.getUTCMonth() + 1, 0)).getUTCDate();
  target.setUTCDate(Math.min(Number(date.slice(8)), last));
  return target.toISOString().slice(0, 10);
}
export function weekStart(date: string): string {
  const weekday = new Date(`${date}T12:00:00Z`).getUTCDay();
  return addDays(date, -((weekday + 6) % 7));
}
export function monthDays(date: string): string[] {
  const first = monthStart(date);
  const start = weekStart(first);
  const count = (midnight(addMonths(first, 1)) - midnight(start)) / DAY;
  return Array.from({ length: Math.ceil(count / 7) * 7 }, (_, index) => addDays(start, index));
}
export function visualDate(date: string, now: number): string {
  return date === dateKey(now) && now < midnight(date) + 3_600_000 ? addDays(date, -1) : date;
}
export function segments(data: CalendarData, start: number, end: number, now: number): Segment[] {
  const lower = Math.max(start, now, Date.parse(data.range_start));
  const upper = Math.min(end, Date.parse(data.range_end));
  return data.busy.map(item => ({ start: Math.max(Date.parse(item.start), lower), end: Math.min(Date.parse(item.end), upper), color: item.color }))
    .filter(item => item.start < item.end).sort((a, b) => a.start - b.start || a.end - b.end);
}
export function timeRange(segment: Segment, endOfDay = false): string {
  return `${timeFormatter.format(segment.start)}–${endOfDay && dateKey(segment.start) !== dateKey(segment.end) ? '24:00' : timeFormatter.format(segment.end)}`;
}
export function layoutOverlaps(items: Segment[]): (Segment & { column: number; columns: number })[] {
  const result: (Segment & { column: number; columns: number })[] = [];
  let group: typeof result = [];
  let ends: number[] = [];
  let groupEnd = -Infinity;
  const flush = () => { for (const item of group) item.columns = ends.length; group = []; ends = []; };
  for (const item of items) {
    if (item.start >= groupEnd) { flush(); groupEnd = -Infinity; }
    let column = ends.findIndex(end => end <= item.start);
    if (column < 0) column = ends.length;
    ends[column] = item.end;
    const placed = { ...item, column, columns: 1 };
    group.push(placed); result.push(placed); groupEnd = Math.max(groupEnd, item.end);
  }
  flush();
  return result;
}
export function publicColor(value: string): string {
  return /^#[0-9a-f]{6}$/i.test(value) ? value : '#dce3e8';
}
