import { useCallback, useEffect, useRef, useState } from 'react';
import { addDays, addMonths, clockFormatter, dateKey, DAY, layoutOverlaps, longDateFormatter, midnight, monthDays, monthFormatter, monthStart, publicColor, segments, timeRange, visualDate, weekStart, type CalendarData } from './calendar';
import { MeetingRequest } from './MeetingRequest';

type View = 'month' | 'week';
const weekdays = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
function savedView(): View {
  try { return localStorage.getItem('schedule-view') === 'week' ? 'week' : 'month'; } catch { return 'month'; }
}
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
  const [view, setView] = useState<View>(savedView);
  const [data, setData] = useState<CalendarData | null>(null);
  const [now, setNow] = useState(Date.now);
  const [selected, setSelected] = useState(() => dateKey(Date.now()));
  const [weekAnchor, setWeekAnchor] = useState<string | null>(null);
  const [meetingOpen, setMeetingOpen] = useState(false);
  const weekScroller = useRef<HTMLDivElement>(null);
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
      const firstWeek = weekStart(visualDate(dateKey(instant), instant));
      const lastWeek = weekStart(dateKey(Date.parse(result.range_end) - 1));
      setWeekAnchor(anchor => anchor === null ? null : anchor < firstWeek ? firstWeek : anchor > lastWeek ? lastWeek : anchor);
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
  const start = view === 'month' ? monthStart(selected) : (weekAnchor ?? weekStart(selected));
  const end = view === 'month' ? addMonths(start, 1) : addDays(start, 7);
  const earliest = view === 'month' ? monthStart(dateKey(lower)) : weekStart(visualDate(dateKey(lower), lower));
  const latest = view === 'month' ? monthStart(dateKey(upper - 1)) : weekStart(dateKey(upper - 1));
  useEffect(() => {
    const scroll = weekScroller.current;
    if (!scroll || scroll.scrollWidth <= scroll.clientWidth) return;
    const index = (midnight(selected) - midnight(start)) / DAY;
    const grid = scroll.firstElementChild;
    const axis = grid?.children[0];
    const heading = grid?.children[Math.min(index, 6) + 1];
    if (index < 0 || index > 7 || !axis || !heading) return;
    scroll.scrollLeft += heading.getBoundingClientRect().left
      - scroll.getBoundingClientRect().left - axis.getBoundingClientRect().width;
  }, [available, selected, start, view]);
  const move = (direction: number) => {
    if (view === 'week') setWeekAnchor(addDays(start, direction * 7));
    const date = view === 'month' ? addMonths(selected, direction) : addDays(selected, direction * 7);
    setSelected(date < today ? today : midnight(date) >= upper ? dateKey(upper - 1) : date);
    void refresh();
  };
  const chooseView = (value: View) => {
    setWeekAnchor(null);
    setView(value);
    try { localStorage.setItem('schedule-view', value); } catch { /* Storage is optional. */ }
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
          <div className="view-switch" role="group" aria-label="Calendar view">
            {(['month', 'week'] as const).map(value => <button key={value} aria-pressed={view === value} onClick={() => chooseView(value)}>{value === 'month' ? 'Month' : 'Week'}</button>)}
          </div>
          <h2>{view === 'month' ? monthFormatter.format(midnight(start)) : `${longDateFormatter.format(midnight(start))} – ${longDateFormatter.format(midnight(addDays(end, -1)))}`}</h2>
          <nav aria-label="Calendar navigation">
            <button aria-label="Previous" disabled={start <= earliest} onClick={() => move(-1)}>←</button>
            <button onClick={() => { setSelected(today); setWeekAnchor(null); void refresh(); }}>Today</button>
            <button aria-label="Next" disabled={start >= latest} onClick={() => move(1)}>→</button>
          </nav>
        </div>
        <section className="meeting-entry" aria-label="Meeting requests">
          <div><p>Selected: {longDateFormatter.format(midnight(selected))}</p><p className="field-help">Choose free time in the form — no dragging required, in Month or Week.</p></div>
          <button type="button" onClick={() => setMeetingOpen(true)}>Propose a meeting</button>
        </section>
        {view === 'month' ? <div className="month-grid" aria-label="Month calendar">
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
        </div> : <div ref={weekScroller} className="week-scroll" role="region" aria-label="Week calendar, scroll horizontally for more days" tabIndex={0}>
          <div className="week-grid">
            <div className="axis-heading">Moscow</div>
            {Array.from({ length: 7 }, (_, index) => {
              const date = addDays(start, index);
              const active = midnight(date) + DAY + 3_600_000 > lower && midnight(date) + 9 * 3_600_000 < upper;
              return <div className="week-heading" key={date}>{active && <button aria-pressed={selected === date} onClick={() => { setSelected(date); setWeekAnchor(start); }} aria-label={`Select ${longDateFormatter.format(midnight(date))}`}><span>{weekdays[index].slice(0, 3)}</span> {Number(date.slice(8))}{date === today && <span className="today-mark">Today</span>}</button>}</div>;
            })}
            <div className="time-axis">{Array.from({ length: 17 }, (_, hour) => <span key={hour} style={{ top: `${hour / 16 * 100}%` }}>{String((hour + 9) % 24).padStart(2, '0')}:00{hour >= 15 && <small> +1 day</small>}</span>)}</div>
            {Array.from({ length: 7 }, (_, index) => {
              const date = addDays(start, index);
              const dayStart = midnight(date) + 9 * 3_600_000;
              const dayEnd = dayStart + 16 * 3_600_000;
              const items = layoutOverlaps(segments(data, dayStart, dayEnd, now));
              return <div key={date} className={`week-day${dayEnd <= lower || dayStart >= upper ? ' inactive' : ''}`}>
                {items.map((item, itemIndex) => <div key={itemIndex} className="busy-block" tabIndex={0} role="group" style={{ top: `${(item.start - dayStart) / (dayEnd - dayStart) * 100}%`, height: `${(item.end - item.start) / (dayEnd - dayStart) * 100}%`, left: `${item.column / item.columns * 100}%`, width: `${100 / item.columns}%`, backgroundColor: item.color }} aria-label={`Busy ${longDateFormatter.format(item.start)} ${timeRange(item)}`} title={`Busy ${timeRange(item)}`}>
                  <span>Busy</span><time>{timeRange(item)}{dateKey(item.start) !== date && ' (+1 day)'}</time>
                </div>)}
              </div>;
            })}
          </div>
        </div>}
      </>}
      <MeetingRequest open={meetingOpen} selected={selected} data={data} now={now} onClose={() => setMeetingOpen(false)} onConflict={() => { void refresh(); }} />
    </main>
  );
}
