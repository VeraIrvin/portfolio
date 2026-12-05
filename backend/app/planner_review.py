"""Owner review cards and checked corrections of isolated planner candidates."""
from __future__ import annotations

import hmac
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

from sqlalchemy import select

from app.calendar_domain import MOSCOW
from app.calendar_store import events, routines, stored
from app.db import create_db_engine
from app.owner_text import event_text
from app.owner_types import OwnerError
from app.planner_reconcile import (
    _catalog,
    _defaults,
    _defaults_match,
    _hash,
    _owner_override,
    _owner_touched,
    _snapshot,
    objects,
    pending,
    resolve_pending,
    reviewed_occurrence,
)


@dataclass(frozen=True)
class ReviewCard:
    id: int
    key: str
    section: str
    date: str
    title: str | None
    start: datetime | None
    end: datetime | None
    before: int | None
    after: int | None
    reason: str
    action: str | None
    can_edit: bool
    can_preview: bool
    time_source: str | None = None
    duration_source: str | None = None
    has_visible_note: bool = False


@dataclass(frozen=True)
class ReviewCorrection:
    title: str
    start: datetime
    end: datetime
    before: int
    after: int
    token: str


class MissingReviewTime(OwnerError):
    """A retained partial correction that needs exactly one clock value."""

    def __init__(self, title: str, day: date, start: time | None, end: time | None):
        super().__init__('Во сколько начинается событие?' if start is None else 'Во сколько заканчивается событие?')
        self.title, self.day, self.start, self.end = title, day, start, end

    def complete(self, reply: str) -> str | None:
        match = _REVIEW_CLOCK.fullmatch(reply.strip())
        if match is None:
            return None
        clock = time(int(match[1]), int(match[2] or 0))
        value = f'{self.title} {self.day} {self.start or clock:%H:%M}–{self.end or clock:%H:%M}'
        return value


_REVIEW_CLOCK = re.compile(r'(?:в\s+)?([01]?[0-9]|2[0-3])(?::([0-5][0-9]))?[.!]?', re.I)


_END_ONLY = re.compile(
    r'(?:(?P<title>.+?)\s+)?(?:закончится|заканчивается|окончание|конец|до)'
    r'\s*(?:в\s+|[:–—]\s*)?(?P<hour>[01]?[0-9]|2[0-3])(?::(?P<minute>[0-5][0-9]))?[.!]?', re.I)


_LABELED_REVIEW = re.compile(
    r'\s*(?:(?:категория|название)\s*[-:–—]?\s*(?P<title>.+?)\s*[,;\n]\s*)?'
    r'(?:время\s+начала|начало)\s*[-:–—]?\s*(?:в\s+)?(?P<start>(?:[01]?\d|2[0-3]):[0-5]\d)'
    r'\s*[,;\n]\s*(?:время\s+окончания|окончание|конец)\s*[-:–—]?\s*(?:в\s+)?'
    r'(?P<end>(?:[01]?\d|2[0-3]):[0-5]\d)\s*[.!]?\s*', re.I)
_TITLE_LINE = re.compile(r'(?:категория|название)\s*[-:–—]\s*(.+)', re.I)


def _review_parts(text: str) -> tuple[str | None, str]:
    title = None
    details = []
    for line in text.splitlines():
        if match := _TITLE_LINE.fullmatch(line.strip()):
            title = match[1]
        else:
            details.append(line)
    return title, '\n'.join(details).strip()


def labeled_review_text(text: str) -> str | None:
    """Recognize a time correction with optional labeled title, in either order."""
    if match := _LABELED_REVIEW.fullmatch(text):
        return f"{match['title'] or ''} {match['start']}–{match['end']}".strip()
    title, details = _review_parts(text)
    if match := _LABELED_REVIEW.fullmatch(details):
        return f"{title or match['title'] or ''} {match['start']}–{match['end']}".strip()
    if _END_ONLY.fullmatch(details) or _REVIEW_CLOCK.fullmatch(details):
        return text
    return None


_EDITABLE = frozenset({
    'missing_time', 'missing_or_ambiguous_time', 'missing_duration',
    'missing_travel_buffer', 'unknown_or_ambiguous_category', 'ocr_partial',
    'ocr_complete', 'native_review_complete', 'manual_import',
    'unresolved_native_note',
})
_REASONS = {
    'unknown_layout': 'Нет проверенной месячной страницы. Расписание сохранено.',
    'duplicate_month': 'Две страницы на месяц. Выберите правильную страницу и повторите импорт.',
    'missing_time': 'Укажите точное время события.',
    'missing_or_ambiguous_time': 'Укажите точное время события.',
    'missing_duration': 'Укажите время начала и окончания.',
    'missing_travel_buffer': 'Проверьте время события.',
    'unknown_or_ambiguous_category': 'Проверьте время события.',
    'ocr_partial': 'Распознана только часть события. Проверьте время.',
    'ocr_complete': 'Проверьте распознанное время.',
    'native_review_complete': 'Проверьте время в планере.',
    'manual_import': 'Проверьте время импортированного события.',
    'unresolved_native_note': 'В ячейке есть запись без точного времени.',
    'regular_requires_edit': 'Регулярное событие измените вручную.',
    'unsupported_instruction': 'Перенос, отмену или повторение задайте вручную.',
    'travel_or_vacation': 'Поездку или отпуск задайте вручную.',
}


def _moment(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value)
        return result.astimezone(MOSCOW) if result.tzinfo is not None else None
    except ValueError:
        return None


def _day(proposal):
    value = proposal.get('date')
    if value is None and (start := _moment(proposal.get('start'))):
        value = start.date().isoformat()
    if isinstance(value, str):
        try:
            if len(value) == 7:
                date.fromisoformat(value + '-01')
            elif len(value) == 10:
                date.fromisoformat(value)
            else:
                return ''
            return value
        except ValueError:
            pass
    return ''


def _number(value):
    return type(value) is int and value >= 0


def _category(proposal, categories):
    category = categories.get(proposal.get('category_key'))
    if category is not None:
        return category
    # Older review records contain only the approved catalog name, never a key.
    matches = [item for item in categories.values() if item.name == proposal.get('title')]
    return matches[0] if len(matches) == 1 else None


def _guard(connection, row, proposal, category, *, strict):
    if strict:
        if connection.execute(select(routines.c.key).where(
                routines.c.category_id == category.id).limit(1)).first():
            return False
        start = _moment(proposal.get('start'))
        if start is None:
            return False
        midnight = start.replace(hour=0, minute=0, second=0, microsecond=0)
        if connection.execute(select(events.c.id).where(
                events.c.category_id == category.id,
                events.c.event_start >= stored(midnight),
                events.c.event_start < stored(midnight + timedelta(days=1))).limit(1)).first():
            return False
    for obj in connection.execute(select(objects).where(objects.c.source == row.source)):
        if json.loads(obj.proposal).get('category_key') == category.slug:
            target = json.loads(obj.target)
            if (obj.tombstone or _owner_touched(connection, obj, target)
                    or _owner_override(connection, target)
                    or _snapshot(connection, target) != obj.snapshot):
                return False
    return True


def _card(connection, row, categories, catalog):
    proposal = json.loads(row.proposal)
    reason = proposal.get('reason')
    day = _day(proposal)
    category = _category(proposal, categories)
    start, end = _moment(proposal.get('start')), _moment(proposal.get('end'))
    before = after = 0
    valid_time = (start is not None and end is not None and start < end
                  and start.date() == end.date() and start.date().isoformat() == day)
    action = None
    section = 'import' if reason in ('unknown_layout', 'duplicate_month') else 'clarify'
    editable = (section != 'import' and row.object_id is None
                and (row.kind in ('add', 'ocr_add', 'import_add') or
                     (row.kind == 'review' and reason in _EDITABLE))
                and (reason is None or reason in _EDITABLE) and len(day) == 10)
    if (row.kind in ('add', 'ocr_add', 'import_add') and category is not None
            and proposal.get('category_id') == category.id and proposal.get('title') == category.name
            and valid_time):
        defaults = next(item for item in catalog if item['key'] == category.slug)
        if ((row.kind == 'add' or _defaults_match(proposal, defaults))
                and _guard(connection, row, proposal, category, strict=True)):
            action = 'approve'
    if row.kind == 'delete' and row.object_id is not None:
        obj = connection.execute(select(objects).where(objects.c.id == row.object_id)).one_or_none()
        if obj is not None:
            target = json.loads(obj.target)
            if (target['kind'] in ('event', 'vacation') and not obj.tombstone
                    and obj.proposal == row.proposal and obj.snapshot == _snapshot(connection, target)
                    and not _owner_override(connection, target) and not _owner_touched(connection, obj, target)):
                action = 'delete'
    if action:
        section = 'ready'
    label = _REASONS.get(reason, 'Требуется ручная проверка. Расписание сохранено.')
    if start is not None and end is None and reason == 'unknown_or_ambiguous_category':
        label = 'Не определено время окончания.'
    if row.kind == 'delete':
        label = 'Подтвердите удаление исчезнувшей отметки.'
    elif row.kind == 'conflict':
        label = 'Событие изменено вручную. Автоматическая замена запрещена.'
    elif action == 'approve' and reason is None:
        label = 'Проверьте новое событие перед добавлением.'
    return ReviewCard(row.id, row.key, section, day, category.name if category else None,
                      start, end if valid_time else None, before if _number(before) else None,
                      after if _number(after) else None, label, action, editable,
                      row.source == 'planner' and section != 'import' and len(day) == 10,
                      proposal.get('time_source'), proposal.get('duration_source'),
                      reason == 'unresolved_native_note')


def review_needs_decision(card: ReviewCard) -> bool:
    return card.action is not None or (
        card.can_edit and (card.start is not None or card.title is not None or card.has_visible_note)
    )


def _upcoming(card, now):
    if card.start is not None:
        return card.start >= now
    if len(card.date) == 7:
        return card.date >= now.strftime('%Y-%m')
    return bool(card.date and card.date >= now.date().isoformat())


class PlannerReviews:
    def __init__(self, database: Path):
        self.database = Path(database)

    def _cards(self, *, item=None, first=None, last=None):
        engine = create_db_engine(self.database)
        try:
            with engine.connect() as connection:
                query = select(pending).where(pending.c.state == 'pending')
                if item is not None:
                    query = query.where(pending.c.id == item)
                if first is not None:
                    query = query.where(pending.c.id >= first, pending.c.id <= last)
                categories, catalog = _catalog(connection)
                return [_card(connection, row, categories, catalog)
                        for row in connection.execute(query.order_by(pending.c.id))]
        finally:
            engine.dispose()

    def card(self, item: int) -> ReviewCard | None:
        if type(item) is not int or item <= 0:
            return None
        return next(iter(self._cards(item=item)), None)

    def browse(self, section: str, current: int | None = None, direction: int = 1,
               *, now: datetime | None = None) -> ReviewCard | None:
        if section not in ('ready', 'clarify') or direction not in (-1, 1):
            raise OwnerError('Выберите раздел предложений.')
        now = (now or datetime.now(MOSCOW)).astimezone(MOSCOW)
        cards = [card for card in self._cards()
                 if card.section == section and review_needs_decision(card) and _upcoming(card, now)]
        cards.sort(key=lambda card: (card.date, card.start.isoformat() if card.start else '', card.id))
        if not cards:
            return None
        for index, card in enumerate(cards):
            if card.id == current:
                return cards[(index + direction) % len(cards)]
        return cards[0] if direction == 1 else cards[-1]

    def notification(self, first: int, last: int, *, now: datetime | None = None) -> ReviewCard | None:
        now = (now or datetime.now(MOSCOW)).astimezone(MOSCOW)
        cards = (card for card in self._cards(first=first, last=last)
                 if review_needs_decision(card) and _upcoming(card, now))
        return min(cards, key=lambda card: (card.section != 'ready', card.date,
                   card.start.isoformat() if card.start else '', card.id), default=None)

    def decide(self, item: int, key: str, decision: str) -> str:
        if not isinstance(key, str) or not key:
            raise OwnerError('Откройте карточку заново.')
        return resolve_pending(self.database, item, decision, expected_key=key)

    def _correction(self, connection, row, text):
        categories, catalog = _catalog(connection)
        card = _card(connection, row, categories, catalog)
        if not card.can_edit:
            raise OwnerError('Это предложение нельзя исправить как новое событие.')
        day = date.fromisoformat(card.date)
        text = labeled_review_text(text) or text
        preferred_title, text = _review_parts(text)
        parts = [part.strip() for part in text.split('|')] if isinstance(text, str) else []
        legacy = len(parts) > 1
        if legacy:
            if len(parts) not in (3, 5):
                raise OwnerError('Укажите название и время начала и окончания.')
            if any(re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', value) is None for value in parts[1:3]):
                raise OwnerError('Укажите время в формате ЧЧ:ММ.')
            title = parts[0]
            start_clock, end_clock = map(time.fromisoformat, parts[1:3])
        elif ends := _END_ONLY.fullmatch(text.strip()):
            title = card.title or ends['title'] or ''
            start_clock = card.start.timetz().replace(tzinfo=None) if card.start else None
            end_clock = time(int(ends['hour']), int(ends['minute'] or 0))
        elif clock := _REVIEW_CLOCK.fullmatch(text):
            if card.start is None:
                raise OwnerError('Укажите время начала и окончания.')
            if card.end is not None:
                raise OwnerError('Это новое время начала или окончания?')
            title = card.title or ''
            start_clock = card.start.timetz().replace(tzinfo=None)
            end_clock = time(int(clock[1]), int(clock[2] or 0))
        elif move := re.fullmatch(r'перенеси(?:те)? (?:на|в) ([01]?[0-9]|2[0-3]):([0-5][0-9])', text.strip(), re.I):
            title = card.title or ''
            start_clock = time(int(move[1]), int(move[2]))
            end_clock = None
            if card.start is not None and card.end is not None:
                finish = datetime.combine(day, start_clock) + (card.end - card.start)
                if finish.date() != day:
                    raise OwnerError('Окончание выходит за пределы дня. Укажите время начала и окончания.')
                end_clock = finish.time()
        else:
            try:
                fields = event_text(text, reference=day)
            except ValueError as exc:
                if isinstance(exc, OwnerError):
                    raise
                raise OwnerError('Укажите точную дату и время ЧЧ:ММ–ЧЧ:ММ.') from None
            if fields.days and len(fields.days) > 1:
                raise OwnerError('Какую дату выбрать для этого события?')
            if fields.day is not None:
                day = fields.day
            elif fields.weekday is not None:
                offset = (fields.weekday - day.weekday()) % 7
                day += timedelta(days=offset if offset <= 3 else offset - 7)
            title = fields.title or card.title or ''
            start_clock = fields.start or (card.start.timetz().replace(tzinfo=None) if card.start else None)
            end_clock = fields.end or (card.end.timetz().replace(tzinfo=None) if card.end else None)
            if (not any((fields.day, fields.weekday is not None, fields.start)) and fields.title
                    and not any(fields.title.casefold() == name.casefold()
                                for item in catalog for name in (item['key'], item['name'], *item['aliases']))):
                raise OwnerError('Напишите, что поменять. Например: «закончится в 21:30».')
        title = preferred_title or title
        title = title.strip()
        label = ' '.join(title.casefold().split())
        matches = [item for item in catalog if label in {
            ' '.join(value.casefold().split()) for value in (item['key'], item['name'], *item['aliases'])}]
        title = title or 'Событие'
        if len(title) > 256:
            raise OwnerError('Сократите название события до 256 символов.')
        if start_clock is None and end_clock is None:
            raise OwnerError('Укажите время события.')
        if start_clock is None or end_clock is None:
            raise MissingReviewTime(title, day, start_clock, end_clock)
        start, end = [datetime.combine(day, value, MOSCOW) for value in (start_clock, end_clock)]
        if end <= start:
            raise OwnerError('Окончание должно быть позже начала в тот же день.')
        defaults = matches[0] if len(matches) == 1 else None
        category = categories[defaults['key']] if defaults else None
        before = after = 0
        title = category.name if category else title
        proposal = dict(category_id=category.id if category else None,
                        category_key=category.slug if category else None, title=title,
                        start=start.isoformat(), end=end.isoformat(), before=before, after=after,
                        defaults=_defaults(defaults) if defaults else None)
        if category is not None:
            occurrence = reviewed_occurrence(connection, proposal, card.start)
            if occurrence is not None:
                target, existing = occurrence
                if _owner_override(connection, target) and existing.end != end:
                    raise OwnerError('Это вхождение уже изменено вручную; время не перезаписано.')
                proposal['occurrence'] = target
                proposal['occurrence_unchanged'] = existing.end == end
                proposal['occurrence_snapshot'] = _snapshot(connection, target)
                safe = True
            else:
                safe = _guard(connection, row, proposal, category, strict=True)
        else:
            midnight = start.replace(hour=0, minute=0, second=0, microsecond=0)
            safe = connection.execute(select(events.c.id).where(
                events.c.title == title, events.c.event_start >= stored(midnight),
                events.c.event_start < stored(midnight + timedelta(days=1))).limit(1)).first() is None
            for obj in connection.execute(select(objects).where(objects.c.source == row.source)):
                if json.loads(obj.proposal).get('title') == title:
                    target = json.loads(obj.target)
                    if (obj.tombstone or _owner_touched(connection, obj, target)
                            or _owner_override(connection, target)
                            or _snapshot(connection, target) != obj.snapshot):
                        safe = False
        if not safe:
            raise OwnerError('Есть регулярное событие или ручное изменение; уточните вручную.')
        token = _hash([row.id, row.key, row.kind, row.source, row.object_id, row.proposal, proposal])
        return proposal, ReviewCorrection(title, start, end, before, after, token)

    def prepare_correction(self, item: int, key: str, text: str) -> ReviewCorrection:
        engine = create_db_engine(self.database)
        try:
            with engine.connect() as connection:
                row = connection.execute(select(pending).where(
                    pending.c.id == item, pending.c.key == key, pending.c.state == 'pending')).one_or_none()
                if row is None:
                    raise OwnerError('Предложение устарело; откройте карточку заново.')
                return self._correction(connection, row, text)[1]
        finally:
            engine.dispose()

    def apply_correction(self, item: int, key: str, text: str, token: str | None = None) -> str:
        def validate(connection, row):
            proposal, preview = self._correction(connection, row, text)
            if token is not None and (not isinstance(token, str) or not hmac.compare_digest(preview.token, token)):
                raise OwnerError('Исправление устарело; проверьте его заново.')
            return proposal
        return resolve_pending(self.database, item, 'approve', expected_key=key, correction=validate)
