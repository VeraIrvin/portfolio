import { useCallback, useEffect, useRef, useState } from 'react';
import { addDays, addMonths, clockFormatter, dateKey, longDateFormatter, midnight, monthDays, monthFormatter, monthStart, publicColor, segments, timeRange, type CalendarData } from './calendar';
import { MeetingRequest } from './MeetingRequest';

const weekdays = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
function readCalendar(value: unknown): CalendarData {
  const data = value as CalendarData;
  if (data.timezone !== 'Europe/Moscow' || ![data.server_now, data.range_start, data.range_end].every(value => Number.isFinite(Date.parse(value))) || !Array.isArray(data.busy)) throw new Error('Unavailable');
  return {
    timezone: data.timezone, server_now: data.server_now, range_start: data.range_start, range_end: data.range_end,
    busy: data.busy.map(item => {
      if (item.label !== 'Busy' || !Number.isFinite(Date.parse(item.start)) || !Number.isFinite(Date.parse(item.end)) || typeof item.color !== 'string') throw new Error('Unavailable');
      return { start: item.start, end: item.end, label: 'Busy', color: publicColor(item.color) };
    }),
  };
}
export function App() {
  const [data, setData] = useState<CalendarData | null>(null);
  const [now, setNow] = useState(Date.now);
  const [selected, setSelected] = useState(() => dateKey(Date.now()));
  const [meetingOpen, setMeetingOpen] = useState(false);
  const offset = useRef(0);
  const controller = useRef<AbortController | null>(null);
  const currentDate = useRef(dateKey(Date.now()));
  const refresh = useCallback(async () => {
    controller.current?.abort();
    const request = new AbortController();
    controller.current = request;
    try {
      const response = await fetch('/schedule/api/public/calendar', { cache: 'no-store', signal: request.signal });
      if (!response.ok) throw new Error('Unavailable');
      const result = readCalendar(await response.json());
      if (request.signal.aborted) return;
      offset.current = Date.parse(result.server_now) - Date.now();
      const instant = Date.now() + offset.current;
      currentDate.current = dateKey(instant);
      setNow(instant);
      setSelected(date => date < dateKey(instant) || midnight(date) >= Date.parse(result.range_end) ? dateKey(instant) : date);
      setData(result);
    } catch {
      if (!request.signal.aborted) setData(null);
    }
  }, []);
  useEffect(() => {
    void refresh();
    const clock = window.setInterval(() => {
      const instant = Date.now() + offset.current;
      setNow(instant);
      const date = dateKey(instant);
      if (date !== currentDate.current) {
        const monthChanged = date.slice(0, 7) !== currentDate.current.slice(0, 7);
        currentDate.current = date;
        if (monthChanged) setData(null);
        setSelected(selected => selected < date ? date : selected);
        void refresh();
      }
    }, 1000);
    const polling = window.setInterval(() => { if (!document.hidden) void refresh(); }, 60_000);
    const onFocus = () => { setNow(Date.now() + offset.current); void refresh(); };
    const onVisibility = () => { if (!document.hidden) onFocus(); };
    window.addEventListener('focus', onFocus);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      clearInterval(clock); clearInterval(polling); controller.current?.abort();
      window.removeEventListener('focus', onFocus);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [refresh]);
  const today = dateKey(now);
  const lower = data ? Math.max(now, Date.parse(data.range_start)) : now;
  const upper = data ? Date.parse(data.range_end) : now;
  const available = data !== null && lower < upper;
  const start = monthStart(selected);
  const earliest = monthStart(dateKey(lower));
  const latest = monthStart(dateKey(upper - 1));
  const move = (direction: number) => {
    const date = addMonths(selected, direction);
    setSelected(date < today ? today : midnight(date) >= upper ? dateKey(upper - 1) : date);
    void refresh();
  };
  return (
    <main className="schedule">
      <header className="page-header">
        <h1>Schedule</h1>
        <div className="moscow-clock">
          <span>{longDateFormatter.format(now)}</span>
          <span><time dateTime={new Date(now).toISOString()}>{clockFormatter.format(now)}</time> <span className="zone">Moscow · UTC+3</span></span>
        </div>
      </header>
      {!available ? <p className="unavailable" role="status">Schedule unavailable</p> : <>
        <div className="toolbar">
          <h2>{monthFormatter.format(midnight(start))}</h2>
          <nav aria-label="Calendar navigation">
            <button aria-label="Previous" disabled={start <= earliest} onClick={() => move(-1)}>←</button>
            <button onClick={() => { setSelected(today); void refresh(); }}>Today</button>
            <button aria-label="Next" disabled={start >= latest} onClick={() => move(1)}>→</button>
          </nav>
        </div>
        <section className="meeting-entry" aria-label="Meeting requests">
          <div><p>Selected: {longDateFormatter.format(midnight(selected))}</p><p className="field-help">Choose free time in the form — no dragging required.</p></div>
          <button type="button" onClick={() => setMeetingOpen(true)}>Propose a meeting</button>
        </section>
        <div className="month-grid" aria-label="Month calendar">
          {weekdays.map(day => <div key={day} className="weekday"><abbr title={day}>{day.slice(0, 3)}</abbr></div>)}
          {monthDays(selected).map(date => {
            const active = date.startsWith(start.slice(0, 7)) && midnight(addDays(date, 1)) > lower && midnight(date) < upper;
            const items = active ? segments(data, midnight(date), midnight(addDays(date, 1)), now) : [];
            return <div key={date} className={`month-day${active ? '' : ' inactive'}${date === selected ? ' selected' : ''}`} aria-label={active ? longDateFormatter.format(midnight(date)) : undefined}>
              {active && <><button className="day-number" aria-label={`Select ${longDateFormatter.format(midnight(date))}`} aria-pressed={selected === date} onClick={() => setSelected(date)}>{Number(date.slice(8))}{date === today && <span className="today-mark">Today</span>}</button>
                <ol className="month-ranges">{items.map((item, index) => <li key={index} style={{ backgroundColor: item.color }}><span>Busy</span> <time>{timeRange(item, true)}</time></li>)}</ol>
              </>}
            </div>;
          })}
        </div>
      </>}
      <MeetingRequest open={meetingOpen} selected={selected} data={data} now={now} onClose={() => setMeetingOpen(false)} onConflict={() => { void refresh(); }} />
    </main>
  );
}
