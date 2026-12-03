import { useState, type FormEvent } from 'react';

export type Action = Record<string, unknown> & { name: string };
export type EditorSeed = { name?: string; [key: string]: unknown };
const instant = (value: string) => value ? `${value}:00+03:00` : undefined;
export const localInput = (value: string) => {
  const date = new Date(Date.parse(value) + 3 * 3600000);
  return Number.isNaN(date.getTime()) ? '' : date.toISOString().slice(0, 16);
};
export function ActionEditor({ seed, onPreview, disabled }: { seed: EditorSeed; onPreview: (action: Action) => void; disabled: boolean }) {
  const [kind, setKind] = useState(String(seed.name || 'add'));
  const [error, setError] = useState('');
  const [mode, setMode] = useState(String(seed.mode || 'regular'));
  const [weekdaysInput, setWeekdaysInput] = useState(String(seed.weekdays ?? (seed.mode === 'transfer' ? '' : '0,1,2,3,4')));
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault(); setError('');
    const data = new FormData(event.currentTarget);
    const text = (name: string) => String(data.get(name) || '').trim();
    const number = (name: string) => Number(text(name));
    const checked = (name: string) => data.has(name);
    const times = () => ({ start: instant(text('start')), end: instant(text('end')), busy_start: instant(text('busy_start')), busy_end: instant(text('busy_end')) });
    let action: Action;
    switch (kind) {
      case 'add': action = { name: kind, title: text('title'), category: text('category') || null, times: times() }; break;
      case 'move': action = { name: kind, ref: text('ref'), title: text('title') || null, category: text('category') || null, times: times() }; break;
      case 'cancel': action = { name: kind, ref: text('ref') }; break;
      case 'category': action = { name: kind, draft: { key: text('key'), name: text('label'), color: text('color'), aliases: text('aliases').split(',').map(s => s.trim()).filter(Boolean), duration: text('duration') ? number('duration') : null, before: text('before') ? number('before') : null, after: text('after') ? number('after') : null, blocking: checked('blocking') }, apply_existing: checked('apply_existing') }; break;
      case 'routine': {
        const weekdays = text('weekdays') ? text('weekdays').split(',').map(s => Number(s.trim())) : [];
        if ((mode !== 'transfer' && !weekdays.length) || (mode === 'transfer' && weekdays.length > 0) || weekdays.some(day => !Number.isInteger(day) || day < 0 || day > 6)) { setError('Use weekday numbers 0 (Monday) to 6 (Sunday), separated by commas. Leave weekdays empty for transfer mode.'); return; }
        action = { name: kind, rule: { key: text('key'), category: text('category'), weekdays: [...new Set(weekdays)], start: text('clock_start'), end: text('clock_end'), mode: text('mode'), skip_vacation: checked('skip_vacation'), trip_policy: text('trip_policy'), valid_from: text('valid_from') || null, valid_through: text('valid_through') || null } }; break;
      }
      case 'cancel_routine': action = { name: kind, key: text('key'), from_day: text('from_day') }; break;
      case 'vacation': action = { name: kind, start: text('date_start'), end: text('date_end'), remove: checked('remove') }; break;
      default: action = { name: 'trip', ref: text('ref') || null, category: text('category') || null, away: { start: instant(text('start')), end: instant(text('end')) } };
    }
    onPreview(action);
  };
  const field = (name: string, label: string, type = 'text', required = false, fallback: string | number = '') => <label key={name}>{label}<input name={name} type={type} required={required} defaultValue={seed[name] === null ? '' : String(seed[name] ?? fallback)} step={type === 'number' ? '1' : undefined} min={type === 'number' ? '0' : undefined} /></label>;
  const check = (name: string, label: string, fallback = false) => <label className="next-day" key={name}><input type="checkbox" name={name} defaultChecked={Boolean(seed[name] ?? fallback)} />{label}</label>;
  return <section aria-labelledby="action-heading"><h2 id="action-heading">Edit schedule</h2>
    <label className="mini-kind">Operation<select value={kind} onChange={event => { setKind(event.target.value); setError(''); }} disabled={disabled}>
      <option value="add">Add event</option><option value="move">Edit event / occurrence</option><option value="cancel">Cancel event / occurrence / trip</option><option value="category">Save category</option><option value="routine">Save routine</option><option value="cancel_routine">Cancel routine from date</option><option value="vacation">Vacation dates</option><option value="trip">Save trip</option>
    </select></label>
    <form onSubmit={submit}><fieldset className="meeting-fields" disabled={disabled} key={kind}><legend>All times in Moscow (UTC+3)</legend>
      {['move', 'cancel', 'trip'].includes(kind) && field('ref', 'Reference', 'text', kind !== 'trip')}
      {['add', 'move'].includes(kind) && field('title', 'Title', 'text', kind === 'add')}
      {['add', 'move', 'routine', 'trip'].includes(kind) && field('category', 'Category key', 'text', kind === 'routine')}
      {['add', 'move', 'trip'].includes(kind) && <>{field('start', kind === 'trip' ? 'Departure' : 'Event start', 'datetime-local', true)}{field('end', kind === 'trip' ? 'Return' : 'Event end', 'datetime-local', kind === 'trip')}{kind !== 'trip' && <>{field('busy_start', 'Busy start (optional buffer override)', 'datetime-local')}{field('busy_end', 'Busy end (optional buffer override)', 'datetime-local')}</>}</>}
      {['category', 'routine', 'cancel_routine'].includes(kind) && field('key', 'Key', 'text', true)}
      {kind === 'category' && <>{field('label', 'Category name', 'text', true)}{field('color', 'Color', 'color', true, '#C6CBD3')}{field('aliases', 'Aliases (comma separated)')}{field('duration', 'Default duration (minutes)', 'number')}{field('before', 'Travel before (minutes; blank means unknown)', 'number', false, 0)}{field('after', 'Travel after (minutes; blank means unknown)', 'number', false, 0)}{check('blocking', 'Blocks availability', true)}{check('apply_existing', 'Apply category changes to existing events')}</>}
      {kind === 'routine' && <><label>Weekdays: Monday 0 through Sunday 6 (comma separated; empty for transfer)<input name="weekdays" required={mode !== 'transfer'} value={weekdaysInput} onChange={event => setWeekdaysInput(event.target.value)} /></label>{field('clock_start', 'Routine start', 'time', true)}{field('clock_end', 'Routine end', 'time', true)}<label>Mode<select name="mode" value={mode} onChange={event => { setMode(event.target.value); if (event.target.value === 'transfer') setWeekdaysInput(''); }}><option value="regular">Regular</option><option value="work">Work</option><option value="transfer">Transfer</option></select></label>{check('skip_vacation', 'Skip during vacation')}<label>Trip policy<select name="trip_policy" defaultValue={String(seed.trip_policy || 'keep')}><option value="keep">Keep</option><option value="overlap">Skip overlaps</option><option value="day">Skip trip days</option></select></label>{field('valid_from', 'Valid from', 'date')}{field('valid_through', 'Valid through', 'date')}</>}
      {kind === 'cancel_routine' && field('from_day', 'Cancel from date', 'date', true)}
      {kind === 'vacation' && <>{field('date_start', 'Vacation start', 'date', true)}{field('date_end', 'Vacation end (inclusive)', 'date', true)}{check('remove', 'Remove vacation dates')}</>}
      {error && <p role="alert">{error}</p>}<button type="submit">Preview change</button>
    </fieldset></form>
  </section>;
}
