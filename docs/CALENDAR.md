# Calendar MVP: owner setup

The checked-in [example](../backend/examples/calendar.synthetic.json) is synthetic. Keep the actual input under the ignored `private-input/` directory with restrictive permissions (file mode `0600`). Do not use it as a fixture or publish to a live listener for testing. Import once with `python -m app.calendar_admin init <file>` from the backend environment, or use `init -` with stdin. An invalid profile is rejected without partial writes. Initialization happens with publication off. Use `status`, `publish`, and `pause` locally. Regular CRUD and reconciliation belong to the bot and import stages.

## Profile

- `categories`: unique `key`, private `name`, optional `aliases` list, hexadecimal `color`, `blocking` (default true), optional `duration`, `before` and `after` in minutes. Names and aliases must resolve uniquely after case/whitespace normalization. Unspecified buffers default to zero; use explicit null if they are unknown. A timed event then requires the corresponding explicit boundary.
- `routines`: unique `key`, `category`, `weekdays` (Monday 0 through Sunday 6), Moscow `start`/`end`. Earlier end means next day. `mode`: `regular`, `work` (honors official days off), or `transfer` (omit weekdays; runs on additional working weekends). Optional `valid_from`/`valid_through` are inclusive local dates. Vacation automatically suppresses work modes; `skip_vacation` allows explicitly suppressing another series. During actual travel, `trip_policy: overlap` suppresses overlapping occurrences and `day` suppresses the series on any calendar date touched by the trip.
- Optional `events`: `category`, private `title`, `timing` with ISO 8601 `start` and explicit zone/offset, optional `end`, `busy_start` and `busy_end`. `cancelled` retains the event without publishing it.
- Optional `exceptions`: `routine`, `original_day`, `manual` (default true) and optional timing object `replacement`. Null replacement cancels just that occurrence. A manual record wins over a confirmed import record with the same original occurrence.
- Optional `trips`: blocking `category` plus exact `departure` and `arrival` with zone/offset. Availability includes 24-hour buffers. `vacations` is a list of exact dates. `work_overrides` maps dates to `working`, `nonworking`, `short` or `transferred`.
- `monochrome` uses one color for all published busy intervals; default false.

## Meeting requests

The public **Propose a meeting** form takes a name, Telegram username, Moscow date and time, and an optional comment. The username is not verified. The form supports minute-precise times, quick durations and an explicit next-day end. Schedule checks the live publication horizon, the 09:00–01:00 Moscow window and confirmed busy intervals when submitting and again when accepting. `SCHEDULE_MEETING_MIN_MINUTES` defaults to 5; set it to the same value for the site and bot.

A request does not reserve the interval. The public acknowledgement means the request was saved, not that a meeting or Telegram delivery was confirmed. Guests cannot query stored requests or their status. The site only shows the busy interval and color after approval, never guest details.

## Updating official public work-calendar data

Bundled data in `backend/app/work_calendars/` covers Russia’s federal five-day workweek for 2026 and 2027, based on the government decrees [No. 1466](http://static.government.ru/media/files/4jeB8hNKm69ggOa9yDiYOli6YoAyM21i.pdf) and [No. 1187](http://static.government.ru/media/files/Rcbz6Xcgzzt7GLO5H0Ib0b1uNU5ARsKQ.pdf) and the detailed [2026](https://www.consultant.ru/law/ref/calendar/proizvodstvennye/2026/) and [2027](https://www.consultant.ru/law/ref/calendar/proizvodstvennye/2027/) calendars. Unverified years use only the configured weekday pattern, without official claims.

To add or replace a year locally, set `SCHEDULE_WORK_CALENDAR` to an absolute path and restart Schedule. In Compose, mount the file read-only and set the environment variable to its container path. Follow the bundled JSON structure: top-level `schema_version: 1` and `years`; each year has a version, source links, and complete `nonworking`, `short`, and `transferred` date lists. Every entry replaces the entire named year, not just individual entries. No network request or provider account is needed at runtime.
