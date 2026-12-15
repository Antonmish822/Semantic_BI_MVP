"""Versioned SLA definition for the existing Leads dashboard."""

from dataclasses import dataclass
from datetime import timedelta

from rdflib import BNode, Literal, RDF, RDFS, URIRef, XSD

from services.analytics.deal_risk import DASH, EVENT_KINDS, LINK_MODES
from services.analytics.sla_calendar import WorkCalendar, add_work_calendar, compile_work_calendar


FIELDS = {
    "deadline_minutes": (DASH.deadlineMinutes, {XSD.integer}),
    "event_kind": (DASH.eventKind, {None, XSD.string}),
    "link_mode": (DASH.linkMode, {None, XSD.string}),
    "completed_only": (DASH.completedOnly, {XSD.boolean}),
    "direction": (DASH.direction, {None, XSD.string}),
}


@dataclass(frozen=True)
class LeadResponseRule:
    deadline_minutes: int
    event_kind: str
    link_mode: str
    completed_only: bool
    direction: str
    calendar: WorkCalendar | None = None

    def __post_init__(self):
        if type(self.deadline_minutes) is not int or not 1 <= self.deadline_minutes <= 10080:
            raise ValueError("Срок SLA должен быть целым числом от 1 до 10 080 минут")
        if not isinstance(self.event_kind, str) or self.event_kind not in EVENT_KINDS:
            raise ValueError("Выберите допустимый тип CRM Activity для реакции")
        if not isinstance(self.link_mode, str) or self.link_mode not in LINK_MODES or type(self.completed_only) is not bool:
            raise ValueError("Выберите допустимую связь с лидом и признак завершения")
        if self.direction not in ("any", "incoming", "outgoing") or (self.direction != "any" and self.event_kind != "call"):
            raise ValueError("Направление можно задать для системных звонков")

    @property
    def duration(self) -> timedelta:
        return timedelta(minutes=self.deadline_minutes)

    def as_dict(self) -> dict:
        values = {key: getattr(self, key) for key in FIELDS}
        if self.calendar is not None:
            values["calendar"] = self.calendar.as_dict()
        return values

    @classmethod
    def from_dict(cls, value: object):
        if not isinstance(value, dict) or set(value) - {"calendar"} != FIELDS.keys():
            raise ValueError("Передайте все параметры определения SLA")
        calendar = WorkCalendar.from_dict(value["calendar"]) if "calendar" in value else None
        return cls(**{key: value[key] for key in FIELDS}, calendar=calendar)


def compile_lead_response_rule(graph, node) -> LeadResponseRule:
    predicates = {predicate for predicate, _ in FIELDS.values()} | {RDF.type, RDFS.label, RDFS.comment, DASH.workCalendar}
    if (not isinstance(node, (BNode, URIRef)) or set(graph.objects(node, RDF.type)) != {DASH.LeadResponseSla}
            or set(graph.predicates(node)) - predicates):
        raise ValueError("Допустим один ресурс типа dash:LeadResponseSla с поддерживаемыми параметрами")
    values = {}
    for key, (predicate, datatypes) in FIELDS.items():
        literals = list(graph.objects(node, predicate))
        if (len(literals) != 1 or not isinstance(literal := literals[0], Literal)
                or literal.datatype not in datatypes or literal.language or literal.ill_typed):
            raise ValueError(f"Укажите одно корректное значение {graph.namespace_manager.normalizeUri(predicate)}")
        values[key] = literal.toPython()
    calendars = list(graph.objects(node, DASH.workCalendar))
    if len(calendars) > 1:
        raise ValueError("Укажите один рабочий календарь для определения SLA")
    calendar = compile_work_calendar(graph, calendars[0]) if calendars else None
    return LeadResponseRule(**values, calendar=calendar)


def add_lead_response_rule(graph, profile, rule: LeadResponseRule):
    node = BNode()
    graph.add((profile, DASH.leadResponseRule, node))
    graph.add((node, RDF.type, DASH.LeadResponseSla))
    for key, (predicate, _) in FIELDS.items():
        graph.add((node, predicate, Literal(getattr(rule, key))))
    if rule.calendar is not None:
        add_work_calendar(graph, node, rule.calendar)
