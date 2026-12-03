import { useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from 'react';
import { dateKey, DAY, midnight, type CalendarData } from './calendar';

type Draft = { name: string; telegram_username: string; date: string; start_time: string; end_time: string; next_day: boolean; comment: string };
const acknowledgement = 'Request sent. This is not a confirmed meeting.';
const initialDraft = (date: string): Draft => ({ name: '', telegram_username: '', date, start_time: '19:00', end_time: '20:00', next_day: false, comment: '' });
const minute = (value: string) => /^([01]\d|2[0-3]):[0-5]\d$/.test(value) ? Number(value.slice(0, 2)) * 60 + Number(value.slice(3)) : NaN;
const clock = (minutes: number) => `${String(Math.floor(minutes / 60) % 24).padStart(2, '0')}:${String(minutes % 60).padStart(2, '0')}`;
const normalized = (draft: Draft): Draft => ({ ...draft, name: draft.name.trim().replace(/\s+/g, ' '), telegram_username: draft.telegram_username.trim().replace(/^@/, '').toLowerCase(), comment: draft.comment.trim() });
function interval(draft: Draft) {
  const start = minute(draft.start_time), end = minute(draft.end_time) + (draft.next_day ? 1440 : 0);
  return { start, end, from: midnight(draft.date) + start * 60_000, to: midnight(draft.date) + end * 60_000 };
}
function validation(draft: Draft, data: CalendarData | null, now: number): string {
  if (!data) return 'Schedule unavailable. Please try again later.';
  if (!draft.name || !/^[a-z][a-z0-9_]{4,31}$/i.test(draft.telegram_username)) return 'Enter your name and a valid Telegram username (5–32 letters, digits or underscores, starting with a letter).';
  const { start, end, from, to } = interval(draft);
  if (draft.name.length > 100 || draft.comment.length > 2000 || /[\u0000-\u001f\u007f]/.test(draft.name) || /[\u0000-\u0008\u000b-\u001f\u007f]/.test(draft.comment)) return 'Check the name and comment length and remove unsupported control characters.';
  if (!/^\d{4}-\d{2}-\d{2}$/.test(draft.date) || !Number.isFinite(from) || dateKey(midnight(draft.date)) !== draft.date || !Number.isFinite(to) || end <= start) return 'Enter a valid date and end time after the start. For midnight, select “End on the next day”.';
  if (!((start < 60 && end <= 60) || (start >= 540 && end <= 1500))) return 'Meetings must stay within 09:00–01:00 Moscow time (or 00:00–01:00 on the selected date).';
  if (from < Math.max(now, Date.parse(data.range_start)) || to > Date.parse(data.range_end)) return 'Choose a future interval within the published calendar.';
  if (data.busy.some(item => from < Date.parse(item.end) && to > Date.parse(item.start))) return 'This interval overlaps Busy time. Choose another interval.';
  return '';
}
function freeIntervals(date: string, data: CalendarData | null, now: number) {
  if (!data || !Number.isFinite(midnight(date))) return [];
  const base = midnight(date), result: { from: number; to: number }[] = [];
  const busy = data.busy.map(item => ({ from: Math.floor(Date.parse(item.start) / 60_000) * 60_000, to: Math.ceil(Date.parse(item.end) / 60_000) * 60_000 })).sort((a, b) => a.from - b.from);
  for (const [start, end] of [[0, 60], [540, 1500]]) {
    let cursor = Math.ceil(Math.max(base + start * 60_000, now, Date.parse(data.range_start)) / 60_000) * 60_000;
    const upper = Math.floor(Math.min(base + end * 60_000, Date.parse(data.range_end)) / 60_000) * 60_000;
    for (const item of busy) {
      if (item.to <= cursor || item.from >= upper) continue;
      if (item.from > cursor) result.push({ from: cursor, to: item.from });
      cursor = Math.max(cursor, item.to);
    }
    if (cursor < upper) result.push({ from: cursor, to: upper });
  }
  return result;
}
const safeErrors: Record<number, string> = {
  409: 'This interval is no longer available, or this request conflicts with an earlier attempt. Review the calendar and choose another interval.',
  422: 'Check the request details and duration. The server could not accept this interval.',
  503: 'Requests are temporarily unavailable. Please retry with the same details.',
};

export function MeetingRequest({ open, selected, data, now, onClose, onConflict }: { open: boolean; selected: string; data: CalendarData | null; now: number; onClose: () => void; onConflict: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const firstField = useRef<HTMLInputElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const [draft, setDraft] = useState(() => initialDraft(selected));
  const [error, setError] = useState('');
  const [success, setSuccess] = useState(false);
  const [sending, setSending] = useState(false);
  const attempt = useRef<{ fingerprint: string; key: string } | null>(null);
  const inFlight = useRef(false);
  const opener = useRef<HTMLElement | null>(null);
  useEffect(() => {
    if (open && !dialog.current?.open) {
      opener.current = document.activeElement as HTMLElement | null;
      setDraft(previous => ({ ...previous, date: selected }));
      setError('');
      dialog.current?.showModal();
      firstField.current?.focus();
    } else if (!open && dialog.current?.open) {
      dialog.current.close();
      opener.current?.focus();
    }
  }, [open, selected]);
  useEffect(() => {
    if (success) closeButton.current?.focus();
  }, [success]);
  function keepFocus(event: KeyboardEvent<HTMLDialogElement>) {
    if (event.key !== 'Tab') return;
    const controls = event.currentTarget.querySelectorAll<HTMLElement>('button:enabled,input:enabled,select:enabled,textarea:enabled');
    const first = controls[0], last = controls[controls.length - 1];
    if (first && last && event.target === (event.shiftKey ? first : last)) {
      event.preventDefault();
      (event.shiftKey ? last : first).focus();
    }
  }
  function close() {
    if (inFlight.current) return;
    if (success) { setSuccess(false); setDraft(initialDraft(selected)); attempt.current = null; }
    onClose();
  }
  function update<K extends keyof Draft>(key: K, value: Draft[K]) { setDraft(previous => ({ ...previous, [key]: value })); setError(''); }
  function duration(minutes: number) {
    const start = minute(draft.start_time);
    if (!Number.isFinite(start)) { setError('Enter a start time first.'); return; }
    const end = start + minutes;
    setDraft(previous => ({ ...previous, end_time: clock(end), next_day: end >= 1440 })); setError('');
  }
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current || success) return;
    const payload = normalized(draft), invalid = validation(payload, data, now);
    if (invalid) { setError(invalid); return; }
    const body = JSON.stringify(payload);
    inFlight.current = true; setSending(true); setError('');
    const timeout = new AbortController();
    const timer = window.setTimeout(() => timeout.abort(), 15_000);
    try {
      if (!attempt.current || attempt.current.fingerprint !== body) attempt.current = { fingerprint: body, key: crypto.randomUUID() };
      const response = await fetch('/schedule/api/public/meeting-requests', { method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': attempt.current.key }, body, signal: timeout.signal });
      if (response.status === 201 || response.status === 200) {
        const reply: unknown = await response.json();
        if (typeof reply !== 'object' || reply === null || !('message' in reply) || reply.message !== acknowledgement) throw new Error('Unconfirmed submission');
        setSuccess(true);
      }
      else {
        setError(safeErrors[response.status] ?? 'The request could not be sent. Please try again later.');
        if (response.status === 409) onConflict();
      }
    } catch { setError('Could not confirm delivery. Retry with the same details to avoid a duplicate request.'); }
    finally { clearTimeout(timer); inFlight.current = false; setSending(false); }
  }
  const free = open ? freeIntervals(draft.date, data, now) : [];
  return <dialog ref={dialog} className="meeting-dialog" aria-labelledby="meeting-title" aria-describedby="meeting-help" onKeyDown={keepFocus} onCancel={event => { event.preventDefault(); close(); }}>
    <div className="meeting-heading"><h2 id="meeting-title">Propose a meeting</h2><button ref={closeButton} type="button" aria-label="Close meeting form" disabled={sending} onClick={close}>Close</button></div>
    <p id="meeting-help">All dates and times are Moscow · UTC+3. This is a request, not a reservation. The server checks availability again.</p>
    {success ? <p role="status" className="request-success">{acknowledgement}</p> : <form onSubmit={submit}>
      <fieldset disabled={sending} className="meeting-fields">
        <label>Name<input ref={firstField} required autoComplete="off" maxLength={100} value={draft.name} onChange={event => update('name', event.target.value)} /></label>
        <label>Telegram username<input required autoComplete="off" autoCapitalize="none" spellCheck={false} maxLength={33} value={draft.telegram_username} onChange={event => update('telegram_username', event.target.value)} aria-describedby="username-help" /></label>
        <p id="username-help" className="field-help">With or without @. This username is not verified. No automatic message will be sent to you.</p>
        <label>Date<input type="date" required min={data ? dateKey(Math.max(now, Date.parse(data.range_start))) : undefined} max={data ? dateKey(Date.parse(data.range_end) - 1) : undefined} value={draft.date} onChange={event => update('date', event.target.value)} /></label>
        <label>Available intervals<select value="" onChange={event => {
          const slot = free[Number(event.target.value)];
          if (!slot) return;
          const base = midnight(draft.date);
          setDraft(previous => ({ ...previous, start_time: clock((slot.from - base) / 60_000), end_time: clock((slot.to - base) / 60_000), next_day: slot.to >= base + DAY })); setError('');
        }}><option value="">Choose free time or enter exact times</option>{free.map((slot, index) => <option key={index} value={index}>{clock((slot.from - midnight(draft.date)) / 60_000)}–{clock((slot.to - midnight(draft.date)) / 60_000)}{slot.to >= midnight(draft.date) + DAY ? ' (+1 day)' : ''}</option>)}</select></label>
        <div className="time-fields"><label>Start time<input type="time" step="60" required value={draft.start_time} onChange={event => update('start_time', event.target.value)} /></label><label>End time<input type="time" step="60" required value={draft.end_time} onChange={event => update('end_time', event.target.value)} /></label></div>
        <div role="group" aria-label="Meeting duration" className="duration-controls">{[30, 60, 90, 120].map(value => <button key={value} type="button" onClick={() => duration(value)}>{value} min</button>)}</div>
        <p className="field-help">Enter exact minutes, or adjust by 5 minutes.</p>
        <div className="duration-controls" role="group" aria-label="Adjust start time">{[-5, 5].map(value => <button key={value} type="button" disabled={!Number.isFinite(minute(draft.start_time)) || minute(draft.start_time) + value < 0 || minute(draft.start_time) + value >= 1440} onClick={() => update('start_time', clock(minute(draft.start_time) + value))}>Start {value > 0 ? '+' : '−'}5 min</button>)}</div>
        <div className="duration-controls" role="group" aria-label="Adjust end time">{[-5, 5].map(value => {
          const end = minute(draft.end_time) + (draft.next_day ? 1440 : 0) + value;
          return <button key={value} type="button" disabled={!Number.isFinite(end) || end < 0 || end > 1500} onClick={() => { setDraft(previous => ({ ...previous, end_time: clock(end), next_day: end >= 1440 })); setError(''); }}>End {value > 0 ? '+' : '−'}5 min</button>;
        })}</div>
        <label className="next-day"><input type="checkbox" checked={draft.next_day} onChange={event => update('next_day', event.target.checked)} />End on the next day (00:00–01:00)</label>
        <label>Comment / meeting purpose (optional)<textarea rows={3} maxLength={2000} value={draft.comment} onChange={event => update('comment', event.target.value)} /></label>
      </fieldset>
      {error && <p role="alert" className="request-error">{error}</p>}
      <button className="send-request" type="submit" disabled={sending || !data}>{sending ? 'Sending…' : 'Send request'}</button>
      <p className="field-help">Contact details are used only for this request and are not saved in browser storage.</p>
    </form>}
  </dialog>;
}
