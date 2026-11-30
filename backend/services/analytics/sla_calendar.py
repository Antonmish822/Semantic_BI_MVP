"""Compile a versioned work schedule and index its elapsed working time."""

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rdflib import BNode, Literal, RDF, RDFS, URIRef, XSD

from services.analytics.deal_risk import DASH


UTC = timezone.utc
MAX_INTERVALS = 56
MAX_HOLIDAYS = 366
MAX_INDEX_INTERVALS = 100_000
TIME_FORMAT = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
DATE_FORMAT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
ZONE_FORMAT = re.compile(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*")


def _minutes(value: object, *, end: bool = False) -> int:
    if end and value == "24:00":
        return 1440
    if not isinstance(value, str) or not TIME_FORMAT.fullmatch(value):
        raise ValueError("Укажите границы рабочего интервала в формате ЧЧ:ММ")
    return int(value[:2]) * 60 + int(value[3:])


def _clock(minutes: int) -> str:
    return f"{minutes // 60:02}:{minutes % 60:02}"


@dataclass(frozen=True, order=True)
class WorkInterval:
    weekday: int
    start: int
    end: int

    @classmethod
    def from_dict(cls, value: object):
        if not isinstance(value, dict) or set(value) != {"weekday", "start", "end"}:
            raise ValueError("Для рабочего интервала укажите день недели, начало и конец")
        weekday = value["weekday"]
        if type(weekday) is not int or not 1 <= weekday <= 7:
            raise ValueError("День недели задаётся числом от 1 (понедельник) до 7 (воскресенье)")
        start, end = _minutes(value["start"]), _minutes(value["end"], end=True)
        if start >= end:
            raise ValueError("Рабочий интервал должен заканчиваться после начала в пределах дня")
        return cls(weekday, start, end)

    def as_dict(self) -> dict:
        return {"weekday": self.weekday, "start": _clock(self.start), "end": _clock(self.end)}


@dataclass(frozen=True)
class WorkCalendar:
    timezone: str
    intervals: tuple[WorkInterval, ...]
    holidays: tuple[date, ...]

    @classmethod
    def from_dict(cls, value: object):
        if not isinstance(value, dict) or set(value) != {"timezone", "intervals", "holidays"}:
            raise ValueError("Для рабочего календаря укажите часовой пояс, интервалы и даты исключений")
        key, raw_intervals, raw_holidays = value["timezone"], value["intervals"], value["holidays"]
        if not isinstance(key, str) or len(key) > 128 or not ZONE_FORMAT.fullmatch(key):
            raise ValueError("Укажите часовой пояс IANA, например Europe/Moscow")
        try:
            ZoneInfo(key)
        except ZoneInfoNotFoundError as cause:
            raise ValueError("Часовой пояс отсутствует в базе IANA") from cause
        if not isinstance(raw_intervals, list) or not 1 <= len(raw_intervals) <= MAX_INTERVALS:
            raise ValueError(f"Укажите от 1 до {MAX_INTERVALS} рабочих интервалов в неделе")
        intervals = tuple(sorted(WorkInterval.from_dict(item) for item in raw_intervals))
        for previous, current in zip(intervals, intervals[1:]):
            if previous.weekday == current.weekday and previous.end > current.start:
                raise ValueError("Рабочие интервалы одного дня не должны пересекаться")
        if not isinstance(raw_holidays, list) or len(raw_holidays) > MAX_HOLIDAYS:
            raise ValueError(f"Укажите не более {MAX_HOLIDAYS} праздничных дат")
        try:
            if any(not isinstance(day, str) or not DATE_FORMAT.fullmatch(day) for day in raw_holidays):
                raise ValueError
            holidays = tuple(sorted({date.fromisoformat(day) for day in raw_holidays}))
        except ValueError as cause:
            raise ValueError("Праздничные даты задаются в формате ГГГГ-ММ-ДД") from cause
        return cls(key, intervals, holidays)

    def as_dict(self) -> dict:
        return {"timezone": self.timezone, "intervals": [item.as_dict() for item in self.intervals],
                "holidays": [day.isoformat() for day in self.holidays]}


def _wall_boundary(wall: datetime, zone: ZoneInfo) -> datetime:
    """Resolve a repeated boundary to its first occurrence and a gap to its end."""
    first = wall.replace(tzinfo=zone).astimezone(UTC)
    if first.astimezone(zone).replace(tzinfo=None) == wall:
        return first
    before = wall.replace(tzinfo=zone, fold=1).astimezone(UTC)
    # A nonexistent wall time lies between the two offsets found by fold.
    while (first - before) > timedelta(seconds=1):
        mid = before + timedelta(seconds=int((first - before).total_seconds()) // 2)
        if mid.astimezone(zone).replace(tzinfo=None) < wall:
            before = mid
        else:
            first = mid
    return first


class WorkDeadlineIndex:
    """Use one calendar over the requested period for all leads and trend points."""

    def __init__(self, calendar: WorkCalendar, start: datetime, cutoff: datetime):
        start, cutoff = start.astimezone(UTC), cutoff.astimezone(UTC)
        self.starts: list[datetime] = []
        self.ends: list[datetime] = []
        self.totals: list[timedelta] = [timedelta()]
        zone = ZoneInfo(calendar.timezone)
        week: dict[int, list[WorkInterval]] = {}
        for interval in calendar.intervals:
            week.setdefault(interval.weekday, []).append(interval)
        holidays = set(calendar.holidays)
        try:
            first_day = start.astimezone(zone).date()
            last_day = cutoff.astimezone(zone).date()
            if (last_day - first_day).days // 7 * len(calendar.intervals) > MAX_INDEX_INTERVALS:
                raise ValueError("Период расчёта SLA превышает лимит рабочих интервалов")
            for ordinal in range(first_day.toordinal(), last_day.toordinal() + 1):
                day = date.fromordinal(ordinal)
                if day in holidays:
                    continue
                midnight = datetime.combine(day, time.min)
                for interval in week.get(day.isoweekday(), ()):
                    opening = _wall_boundary(midnight + timedelta(minutes=interval.start), zone)
                    closing = _wall_boundary(midnight + timedelta(minutes=interval.end), zone)
                    self._append(max(start, opening), min(cutoff, closing))
        except OverflowError as cause:
            raise ValueError("Дата выходит за диапазон рабочего календаря") from cause

    def _append(self, start: datetime, end: datetime):
        if self.ends:
            start = max(start, self.ends[-1])
        if start < end:
            self.starts.append(start)
            self.ends.append(end)
            self.totals.append(self.totals[-1] + (end - start))

    def deadline(self, created: datetime, duration: timedelta) -> datetime | None:
        slot = bisect_right(self.ends, created)
        if slot == len(self.ends):
            return None
        target = self.totals[slot] + (max(created, self.starts[slot]) - self.starts[slot]) + duration
        if target > self.totals[-1]:
            return None
        last_slot = bisect_left(self.totals, target, lo=slot + 1) - 1
        return self.starts[last_slot] + (target - self.totals[last_slot])


def _literals(graph, node, predicate, datatypes):
    values = list(graph.objects(node, predicate))
    for literal in values:
        if (not isinstance(literal, Literal) or literal.datatype not in datatypes
                or literal.language or literal.ill_typed):
            raise ValueError(f"Некорректное значение {graph.namespace_manager.normalizeUri(predicate)}")
    return values


def _one_literal(graph, node, predicate, datatypes):
    values = _literals(graph, node, predicate, datatypes)
    if len(values) != 1:
        raise ValueError(f"Укажите одно значение {graph.namespace_manager.normalizeUri(predicate)}")
    return values[0]


def compile_work_calendar(graph, node) -> WorkCalendar:
    predicates = {RDF.type, RDFS.label, RDFS.comment, DASH.timeZone, DASH.workInterval, DASH.holiday}
    if (not isinstance(node, (BNode, URIRef)) or set(graph.objects(node, RDF.type)) != {DASH.WorkingCalendar}
            or set(graph.predicates(node)) - predicates):
        raise ValueError("Укажите ресурс типа dash:WorkingCalendar с поддерживаемыми параметрами")
    timezone_key = str(_one_literal(graph, node, DASH.timeZone, {None, XSD.string}))
    nodes = list(graph.objects(node, DASH.workInterval))
    if not 1 <= len(nodes) <= MAX_INTERVALS:
        raise ValueError(f"Укажите от 1 до {MAX_INTERVALS} рабочих интервалов в неделе")
    intervals = []
    for item in nodes:
        if (not isinstance(item, (BNode, URIRef))
                or set(graph.predicates(item)) - {DASH.weekday, DASH.startsAt, DASH.endsAt}):
            raise ValueError("Рабочий интервал должен содержать только день, начало и конец")
        intervals.append({
            "weekday": _one_literal(graph, item, DASH.weekday, {XSD.integer}).toPython(),
            "start": str(_one_literal(graph, item, DASH.startsAt, {None, XSD.string})),
            "end": str(_one_literal(graph, item, DASH.endsAt, {None, XSD.string})),
        })
    holidays = [str(value) for value in _literals(graph, node, DASH.holiday, {XSD.date})]
    return WorkCalendar.from_dict({"timezone": timezone_key, "intervals": intervals, "holidays": holidays})


def add_work_calendar(graph, rule, calendar: WorkCalendar):
    node = BNode()
    graph.add((rule, DASH.workCalendar, node))
    graph.add((node, RDF.type, DASH.WorkingCalendar))
    graph.add((node, DASH.timeZone, Literal(calendar.timezone)))
    for interval in calendar.intervals:
        item = BNode()
        graph.add((node, DASH.workInterval, item))
        graph.add((item, DASH.weekday, Literal(interval.weekday)))
        graph.add((item, DASH.startsAt, Literal(_clock(interval.start))))
        graph.add((item, DASH.endsAt, Literal(_clock(interval.end))))
    for day in calendar.holidays:
        graph.add((node, DASH.holiday, Literal(day)))
