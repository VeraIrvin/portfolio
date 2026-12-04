import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { addDays, addMonths, dateKey, longDateFormatter, midnight, monthDays, monthFormatter, timeRange, weekStart } from './calendar';
import { exchange, MiniSession } from './miniApi';
import { ActionEditor, localInput, type Action, type EditorSeed } from './miniEditor';

type Span = { start: string; end: string };
type Entry = { ref: string; title: string; category: string; blocking: boolean; timing: { event: Span; busy: Span } };
type Category = { key: string; name: string; color: string; aliases: string[]; duration: number | null; before: number | null; after: number | null; blocking: boolean };
type Routine = { key: string; category: string; weekdays: number[]; start: string; end: string; mode: string; skip_vacation: boolean; trip_policy: string; valid_from: string | null; valid_through: string | null };
type Calendar = { entries: Entry[]; categories: Category[]; routines: Routine[]; trips?: Entry[]; vacations?: string[]; exceptions?: { routine: string; original_day: string; manual: boolean; title: string | null; replacement: { event: Span; busy: Span } | null }[] };
type Pending = { id: number; kind: string; proposal: Record<string, unknown> & { allowed_actions: string[] } };
type Request = { id: number; name: string; telegram_username: string; comment: string; start: string; end: string; status: string; version: number; conflict: boolean };
type Confirmation = { text: string; apply: () => Promise<unknown> };
const interval = (span: Span) => `${dateKey(Date.parse(span.start))} ${timeRange({ start: Date.parse(span.start), end: Date.parse(span.end), color: '' })}${dateKey(Date.parse(span.start)) !== dateKey(Date.parse(span.end)) ? ` (ends ${dateKey(Date.parse(span.end))})` : ''}`;
const scalar = (value: unknown) => typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean' ? String(value) : '';

export function MiniApp() {
  const [session, setSession] = useState<MiniSession | null>(null);
  const [status, setStatus] = useState('Opening private schedule…');
  useEffect(() => {
    const controller = new AbortController(); let client: MiniSession | null = null; let timer: ReturnType<typeof setTimeout>;
    const expire = () => { client?.close(); setSession(null); setStatus('Session expired. Close and reopen this Mini App in Telegram.'); };
    const app = window.Telegram?.WebApp;
    if (!app || typeof app.initData !== 'string' || !app.initData) { setStatus('Open this Mini App from the owner Telegram chat.'); return; }
    app.ready();
    void exchange(app.initData, controller.signal).then(result => {
      if (controller.signal.aborted) return;
      client = new MiniSession(result.token, result.expires_in, expire); setSession(client);
      timer = setTimeout(expire, Math.min(result.expires_in * 1000, 2147483647));
    }).catch(() => { if (!controller.signal.aborted) setStatus('Access unavailable. Close and reopen this Mini App in Telegram.'); });
    return () => { controller.abort(); client?.close(); clearTimeout(timer); };
  }, []);
  return session ? <OwnerWorkspace session={session} /> : <main className="schedule mini"><h1>Private schedule</h1><p role="status">{status}</p></main>;
}
function Confirm({ confirmation, busy, onClose, onConfirm }: { confirmation: Confirmation; busy: boolean; onClose: () => void; onConfirm: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const back = useRef<HTMLButtonElement>(null);
  useEffect(() => { const element = dialog.current!; element.showModal(); back.current?.focus(); return () => element.close(); }, []);
  return <dialog ref={dialog} className="meeting-dialog mini-confirm" aria-labelledby="confirm-heading" onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}>
    <h2 id="confirm-heading">Review change</h2><p className="mini-preview">{confirmation.text}</p><p>No change is made until you confirm.</p>
    <div className="mini-actions"><button ref={back} onClick={onClose} disabled={busy}>Back</button><button onClick={onConfirm} disabled={busy}>Confirm change</button></div>
  </dialog>;
}
function OwnerWorkspace({ session }: { session: MiniSession }) {
  const [view, setView] = useState<'month' | 'week'>('month');
  const [date, setDate] = useState(() => dateKey(Date.now()));
  const [calendar, setCalendar] = useState<Calendar | null>(null);
  const [pending, setPending] = useState<Pending[]>([]);
  const [requests, setRequests] = useState<Request[]>([]);
  const [pendingPage, setPendingPage] = useState(0);
  const [requestsPage, setRequestsPage] = useState(0);
  const [sync, setSync] = useState('');
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [counterMessage, setCounterMessage] = useState('');
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  const [seed, setSeed] = useState<EditorSeed>({});
  const [editorId, setEditorId] = useState(0);
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null);
  const editor = useRef<HTMLDivElement>(null);
  const [pdf, setPdf] = useState<File | null>(null);
  useEffect(() => {
    let active = true; setLoading(true); setCalendar(null); setPending([]); setRequests([]); setSync(''); setError('');
    void Promise.all([
      session.request<Calendar>(`/calendar?view=${view}&date=${date}`),
      session.request<{ items: Pending[] }>(`/pending?page=${pendingPage}`),
      session.request<{ items: Request[] }>(`/requests?page=${requestsPage}`),
      session.request<{ status: unknown }>('/sync-status'),
    ]).then(([data, queue, meetings, state]) => {
      if (!active) return;
      setCalendar(data); setPending(queue.items); setRequests(meetings.items);
      setSync(typeof state.status === 'string' ? state.status : JSON.stringify(state.status, null, 2));
    }).catch(() => { if (active) setError('Private schedule unavailable. Refresh to try again.'); }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [session, date, view, pendingPage, requestsPage, revision]);
  useEffect(() => {
    const refresh = () => setRevision(value => value + 1);
    window.addEventListener('focus', refresh); return () => window.removeEventListener('focus', refresh);
  }, []);
  const run = useCallback(async (operation: () => Promise<unknown>, refresh = true) => {
    if (busy) return;
    setBusy(true); setError(''); setMessage(''); setCounterMessage('');
    try {
      const result = await operation() as { text?: string; mode?: string } | undefined;
      setMessage(result?.text || (result?.mode === 'review' ? 'Import ready for review.' : 'Operation completed.'));
      if (refresh) setRevision(value => value + 1);
    } catch { setError('Operation unavailable. Refresh and review your input before trying again.'); }
    finally { setBusy(false); }
  }, [busy]);
  const preview = (action: Action) => { void run(async () => {
    const result = await session.request<{ revision: number; text: string }>('/actions/preview', { action });
    setConfirmation({ text: result.text, apply: () => session.request('/actions/apply', { action, revision: result.revision }) });
  }, false); };
  const edit = (value: EditorSeed) => {
    setSeed(value); setEditorId(id => id + 1);
    editor.current?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    editor.current?.focus();
  };
  const editEntry = (entry: Entry) => edit({ name: 'move', ref: entry.ref, title: entry.title, category: entry.category, start: localInput(entry.timing.event.start), end: localInput(entry.timing.event.end), busy_start: localInput(entry.timing.busy.start), busy_end: localInput(entry.timing.busy.end) });
  const days = view === 'month' ? monthDays(date) : Array.from({ length: 7 }, (_, index) => addDays(weekStart(date), index));
  const navigate = (direction: number) => setDate(value => view === 'month' ? addMonths(value, direction) : addDays(value, direction * 7));
  return <main className="schedule mini"><header className="page-header"><h1>Private schedule</h1><span>Owner · Moscow UTC+3</span></header>
    <div className="mini-actions"><button onClick={() => setRevision(value => value + 1)} disabled={busy || loading}>Refresh</button><button onClick={() => setConfirmation({ text: 'Undo the latest owner change. Review the refreshed calendar afterwards.', apply: () => session.request('/actions/undo', {}) })} disabled={busy}>Undo latest change</button></div>
    {message && <p role="status">{message}</p>}{error && <p role="alert" className="request-error">{error}</p>}{loading && <p role="status">Loading private schedule…</p>}
    {counterMessage && <label>Counterproposal message (copy and send manually)<textarea readOnly value={counterMessage} rows={4} /></label>}
    <section aria-label="Private calendar"><div className="toolbar"><div className="view-switch"><button aria-pressed={view === 'month'} onClick={() => setView('month')}>Month</button><button aria-pressed={view === 'week'} onClick={() => setView('week')}>Week</button></div><h2>{view === 'month' ? monthFormatter.format(midnight(date)) : `Week of ${weekStart(date)}`}</h2><nav aria-label="Calendar dates"><button aria-label="Previous period" onClick={() => navigate(-1)}>←</button><button onClick={() => setDate(dateKey(Date.now()))}>Today</button><button aria-label="Next period" onClick={() => navigate(1)}>→</button></nav><label>Date<input type="date" value={date} onChange={event => { if (event.target.value) setDate(event.target.value); }} /></label></div>
      {calendar && <><div className={`mini-calendar ${view}`}>
        {days.map(day => <section key={day} className="mini-day" aria-label={longDateFormatter.format(midnight(day))}><h3><button onClick={() => { setDate(day); setView('week'); }}>{day}</button></h3>
          {calendar.vacations?.includes(day) && <p>Vacation</p>}
          {calendar.entries.filter(entry => Date.parse(entry.timing.busy.start) < midnight(addDays(day, 1)) && Date.parse(entry.timing.busy.end) > midnight(day) || Date.parse(entry.timing.event.start) < midnight(addDays(day, 1)) && Date.parse(entry.timing.event.end) > midnight(day)).map(entry => <article className="mini-event" key={entry.ref}><button onClick={() => editEntry(entry)}>{entry.title}</button><p>{entry.category} · {entry.blocking ? 'Blocking' : 'Informational'}</p><p>Actual: {interval(entry.timing.event)}</p><p>Busy: {interval(entry.timing.busy)}</p><button onClick={() => preview({ name: 'cancel', ref: entry.ref })} disabled={busy}>Cancel occurrence</button></article>)}
        </section>)}
      </div><button onClick={() => edit({ name: 'add', start: `${date}T09:00` })}>Add event</button></>}
    </section>
    <div ref={editor} tabIndex={-1}><ActionEditor key={editorId} seed={seed} onPreview={preview} disabled={busy} /></div>
    {calendar && <section aria-labelledby="rules-heading"><h2 id="rules-heading">Categories, routines and exceptions</h2>
      <h3>Categories</h3><ul>{calendar.categories.map(category => <li key={category.key}><button onClick={() => edit({ ...category, name: 'category', label: category.name, aliases: category.aliases.join(', ') })}>{category.name} ({category.key})</button></li>)}</ul>
      <h3>Routines</h3><ul>{calendar.routines.map(rule => <li key={rule.key}>{rule.key} · {rule.start}–{rule.end}<div className="mini-actions"><button onClick={() => edit({ ...rule, name: 'routine', weekdays: rule.weekdays.join(','), clock_start: rule.start, clock_end: rule.end })}>Edit routine {rule.key}</button><button onClick={() => edit({ name: 'cancel_routine', key: rule.key, from_day: date })}>Cancel routine {rule.key}</button></div></li>)}</ul>
      <h3>Trips</h3><ul>{calendar.trips?.map(trip => <li key={trip.ref}>{trip.title} · {interval(trip.timing.event)}<button onClick={() => edit({ name: 'trip', ref: trip.ref, category: trip.category, start: localInput(trip.timing.event.start), end: localInput(trip.timing.event.end) })}>Edit trip</button><button disabled={busy} onClick={() => preview({ name: 'cancel', ref: trip.ref })}>Cancel trip</button></li>)}</ul>
      <h3>Vacation dates</h3><p>{calendar.vacations?.join(', ') || 'None in this period'}</p><button onClick={() => edit({ name: 'vacation', date_start: date, date_end: date })}>Edit vacation</button>
      <h3>Occurrence exceptions</h3><ul>{calendar.exceptions?.map(exception => <li key={`${exception.routine}:${exception.original_day}`}>{exception.routine} · {exception.original_day} · {exception.replacement ? `Moved: ${interval(exception.replacement.event)}` : 'Cancelled'}{exception.title ? ` · ${exception.title}` : ''}<button onClick={() => edit({ name: 'move', ref: `r:${exception.routine}:${exception.original_day}`, title: exception.title || '', ...(exception.replacement ? { start: localInput(exception.replacement.event.start), end: localInput(exception.replacement.event.end), busy_start: localInput(exception.replacement.busy.start), busy_end: localInput(exception.replacement.busy.end) } : {}) })}>Edit occurrence</button></li>)}</ul>
    </section>}
    <section aria-labelledby="pending-heading"><h2 id="pending-heading">Pending review</h2>{!loading && !pending.length && <p>No items on this page.</p>}
      {pending.map(item => <article key={item.id} className="mini-card"><h3>{item.kind}</h3><dl>{Object.entries(item.proposal).filter(([key]) => key !== 'allowed_actions').map(([key, value]) => <div key={key}><dt>{key}</dt><dd className="mini-preview">{typeof value === 'object' ? JSON.stringify(value, null, 2) : scalar(value)}</dd></div>)}</dl><div className="mini-actions">{item.proposal.allowed_actions.map(decision => <button key={decision} disabled={busy} onClick={() => setConfirmation({ text: `${decision}\n${JSON.stringify(item.proposal, null, 2)}`, apply: () => session.request(`/pending/${item.id}/decision`, { decision }) })}>{decision}</button>)}</div></article>)}
      <PageControls page={pendingPage} setPage={setPendingPage} empty={!pending.length} disabled={loading || busy} label="Pending" />
    </section>
    <section aria-labelledby="requests-heading"><h2 id="requests-heading">Meeting requests</h2>{!loading && !requests.length && <p>No requests on this page.</p>}
      {requests.map(request => <RequestCard key={`${request.id}:${request.version}`} request={request} disabled={busy} onDecision={(action, start, end) => setConfirmation({ text: `${action} request from ${request.name}: ${interval({ start: start || request.start, end: end || request.end })}. ${request.conflict ? 'Conflicts are present; the server will recheck availability.' : 'The server will recheck availability.'} No automatic message is sent.`, apply: async () => { const result = await session.request(`/requests/${request.id}/decision`, { action, version: request.version, ...(start ? { start, end } : {}) }); if (action === 'counter') setCounterMessage(`I can offer ${interval({ start: start!, end: end! })} Moscow (UTC+3). Please let me know whether this time works for you. This is not yet a confirmed booking.`); return result; } })} />)}
      <PageControls page={requestsPage} setPage={setRequestsPage} empty={!requests.length} disabled={loading || busy} label="Requests" />
    </section>
    <section aria-labelledby="sync-heading"><h2 id="sync-heading">Import and sync</h2><pre className="mini-preview">{sync || 'Status unavailable'}</pre><button disabled={busy} onClick={() => setConfirmation({ text: 'Reprocess the current planner snapshot using the shared importer. Ambiguities remain pending for review.', apply: () => session.request('/sync-reprocess', {}) })}>Reprocess snapshot</button>
      <form onSubmit={event => { event.preventDefault(); if (pdf) { const file = pdf; setConfirmation({ text: `Import PDF (${Math.ceil(file.size / 1024)} KB). Review results and pending decisions before making further changes.`, apply: () => session.request('/import', file, true) }); } }}><label className="mini-upload">Planner PDF<input type="file" accept="application/pdf,.pdf" required disabled={busy} onChange={event => setPdf(event.target.files?.[0] || null)} /></label><button type="submit" disabled={busy || !pdf}>Review PDF upload</button></form>
      <DropboxEnrollment session={session} revision={revision} />
    </section>
    {confirmation && <Confirm confirmation={confirmation} busy={busy} onClose={() => setConfirmation(null)} onConfirm={() => { const value = confirmation; void run(async () => { try { return await value.apply(); } finally { setConfirmation(null); } }); }} />}
  </main>;
}
type DropboxLink = { status: 'disconnected' | 'awaiting_code' | 'queued' | 'connected' | 'not_found' | 'failed' | 'expired'; id?: string; authorization_url?: string; expires_at?: number };
function DropboxEnrollment({ session, revision }: { session: MiniSession; revision: number }) {
  const [link, setLink] = useState<DropboxLink | null>(null);
  const [appKey, setAppKey] = useState('');
  const [path, setPath] = useState('');
  const [code, setCode] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = link?.status === 'awaiting_code' || link?.status === 'queued';
  useEffect(() => {
    let active = true;
    const refresh = () => { void session.request<DropboxLink>('/dropbox-link').then(value => {
      if (active) { setLink(value); if (value.status !== 'awaiting_code') setCode(''); }
    }).catch(() => { if (active) setError('Dropbox status unavailable. Refresh to try again.'); }); };
    refresh();
    const timer = pending ? setInterval(refresh, 3000) : undefined;
    return () => { active = false; clearInterval(timer); };
  }, [session, revision, pending]);
  const submit = async (endpoint: string, body: Record<string, string>) => {
    if (busy) return;
    setBusy(true); setError('');
    try { setLink(await session.request<DropboxLink>(endpoint, body)); }
    catch { setError('Dropbox operation unavailable. Refresh and review your input; an existing request must expire before restarting.'); }
    finally { setBusy(false); }
  };
  const labels = { disconnected: 'Not connected.', awaiting_code: 'Authorize in Dropbox, then enter its one-time code here within 10 minutes.', queued: 'Code submitted. Waiting for the private worker.', connected: 'Connected. The worker will sync only the selected PDF.', not_found: 'The exact PDF path was not found. Check it and reconnect.', failed: 'Connection failed. Check the App key, access and code, then reconnect.', expired: 'Connection expired. Start again.' };
  const authorizationUrl = (() => {
    if (!link?.authorization_url) return null;
    try { const url = new URL(link.authorization_url); return url.origin === 'https://www.dropbox.com' && url.pathname === '/oauth2/authorize' ? url.href : null; }
    catch { return null; }
  })();
  return <section aria-labelledby="dropbox-heading"><h2 id="dropbox-heading">Dropbox</h2>
    <p>Connect one exact Dropbox PDF path. Dropbox shows a one-time authorization code: enter it only in this private Mini App, never in chat. No password or App secret is needed.</p>
    <p role="status">{link ? labels[link.status] : 'Loading Dropbox status…'}</p>
    {error && <p role="alert">{error}</p>}
    <form autoComplete="off" onSubmit={event => { event.preventDefault(); void submit('/dropbox-link/start', { app_key: appKey, path }); }}>
      <label>App key<input required maxLength={128} pattern="[A-Za-z0-9]+" autoComplete="off" value={appKey} disabled={!link || pending || busy} onChange={event => setAppKey(event.target.value)} /></label>
      <label>Exact Dropbox path<input required maxLength={1024} placeholder="/folder/planner.pdf" autoComplete="off" value={path} disabled={!link || pending || busy} onChange={event => setPath(event.target.value)} /></label>
      <button disabled={!link || pending || busy} type="submit">Connect Dropbox</button>
    </form>
    {link?.status === 'awaiting_code' && <>
      {authorizationUrl && <p><a href={authorizationUrl} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer" onClick={event => {
        const app = window.Telegram?.WebApp as { openLink?: (url: string) => void } | undefined;
        if (app?.openLink) { event.preventDefault(); app.openLink(authorizationUrl); }
      }}>Authorize with Dropbox</a></p>}
      <form autoComplete="off" onSubmit={event => { event.preventDefault(); const value = code; setCode(''); void submit('/dropbox-link/code', { id: link.id!, code: value }); }}>
        <label>One-time authorization code<input type="password" autoComplete="off" required maxLength={2048} value={code} disabled={busy} onChange={event => setCode(event.target.value)} /></label>
        <button type="submit" disabled={busy || !code}>Submit code privately</button>
      </form>
    </>}
  </section>;
}
function PageControls({ page, setPage, empty, disabled, label }: { page: number; setPage: (page: number) => void; empty: boolean; disabled: boolean; label: string }) {
  return <nav aria-label={`${label} pages`}><button disabled={disabled || page === 0} onClick={() => setPage(page - 1)}>Previous page</button><span>Page {page + 1}</span><button disabled={disabled || empty} onClick={() => setPage(page + 1)}>Next page</button></nav>;
}
function RequestCard({ request, disabled, onDecision }: { request: Request; disabled: boolean; onDecision: (action: string, start?: string, end?: string) => void }) {
  const username = request.telegram_username.replace(/^@/, '');
  const validContact = /^[A-Za-z][A-Za-z0-9_]{4,31}$/.test(username);
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault(); const data = new FormData(event.currentTarget);
    onDecision('counter', `${data.get('start')}:00+03:00`, `${data.get('end')}:00+03:00`);
  };
  return <article className="mini-card"><h3>{request.name}</h3><p>{request.status} · {interval(request)}{request.conflict ? ' · Conflict' : ''}</p><p>{request.comment}</p>{validContact && <a href={`https://t.me/${username}`} target="_blank" rel="noreferrer">Contact @{username}</a>}
    <div className="mini-actions"><button disabled={disabled || !['pending', 'counterproposed'].includes(request.status)} onClick={() => onDecision('accept')}>Accept</button><button disabled={disabled || !['pending', 'counterproposed'].includes(request.status)} onClick={() => onDecision('decline')}>Decline</button></div>
    <form onSubmit={submit}><fieldset className="meeting-fields" disabled={disabled || !['pending', 'counterproposed'].includes(request.status)}><legend>Offer another time (Moscow)</legend><label>Counterproposal start<input name="start" type="datetime-local" required defaultValue={localInput(request.start)} /></label><label>Counterproposal end<input name="end" type="datetime-local" required defaultValue={localInput(request.end)} /></label><button>Review counterproposal</button></fieldset></form>
  </article>;
}
