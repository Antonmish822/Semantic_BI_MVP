"""Validated definitions for the existing red-deal metric and queue."""

from dataclasses import dataclass

from rdflib import BNode, Literal, Namespace, RDF, RDFS, URIRef, XSD

from services.analytics.deal_classification import B24


DASH = Namespace("urn:crm-pulse:dashboard:")
ROLLING_INACTIVITY = "rolling_inactivity"
ACTIVITY_INACTIVITY = "activity_inactivity"
MIN_AGE_DAYS = DASH.minAgeDays
INACTIVITY_DAYS = DASH.inactivityDays
ACTIVITY_DATE_PROPERTY = DASH.activityDateProperty
RULE_PREDICATES = {RDF.type, RDFS.label, RDFS.comment, MIN_AGE_DAYS, INACTIVITY_DAYS, ACTIVITY_DATE_PROPERTY}
EVENT_FIELDS = {DASH.eventKind, DASH.linkMode, DASH.completedOnly}
RULE_TYPES = {DASH.RollingDealInactivity, DASH.ActivityDealInactivity}
# The codes are Bitrix24 system activity TYPE_ID values.
EVENT_KINDS = {"any": (), "meeting": ("1",), "call": ("2",), "call_or_meeting": ("1", "2")}
LINK_MODES = {"either", "binding", "owner"}
THRESHOLD_FIELDS = {"min_age_days", "inactivity_days"}


@dataclass(frozen=True)
class RollingInactivity:
    min_age_days: int
    inactivity_days: int

    def __post_init__(self):
        if type(self.min_age_days) is not int or not 0 <= self.min_age_days <= 365:
            raise ValueError("Минимальный возраст сделки должен быть целым числом от 0 до 365 суток")
        if type(self.inactivity_days) is not int or not 1 <= self.inactivity_days <= 365:
            raise ValueError("Срок простоя должен быть целым числом от 1 до 365 суток")

    def as_dict(self) -> dict[str, str | int]:
        return {"kind": ROLLING_INACTIVITY, "min_age_days": self.min_age_days, "inactivity_days": self.inactivity_days}


@dataclass(frozen=True)
class ActivityInactivity(RollingInactivity):
    event_kind: str
    link_mode: str
    completed_only: bool

    def __post_init__(self):
        super().__post_init__()
        if not isinstance(self.event_kind, str) or self.event_kind not in EVENT_KINDS:
            raise ValueError("Выберите поддерживаемый тип CRM Activity")
        if not isinstance(self.link_mode, str) or self.link_mode not in LINK_MODES:
            raise ValueError("Выберите поддерживаемую связь CRM Activity со сделкой")
        if type(self.completed_only) is not bool:
            raise ValueError("Для completedOnly укажите true или false")

    def as_dict(self) -> dict[str, str | int | bool]:
        return {**super().as_dict(), "kind": ACTIVITY_INACTIVITY, "event_kind": self.event_kind,
                "link_mode": self.link_mode, "completed_only": self.completed_only}


def red_rule_from_dict(value: object) -> RollingInactivity:
    if isinstance(value, dict):
        fields = set(value) - {"kind"}
        if value.get("kind") == ROLLING_INACTIVITY and fields == THRESHOLD_FIELDS:
            return RollingInactivity(value["min_age_days"], value["inactivity_days"])
        if (value.get("kind") == ACTIVITY_INACTIVITY
                and fields == THRESHOLD_FIELDS | {"event_kind", "link_mode", "completed_only"}):
            return ActivityInactivity(value["min_age_days"], value["inactivity_days"], value["event_kind"],
                                      value["link_mode"], value["completed_only"])
    raise ValueError("Недопустимые параметры правила красных сделок")


def compile_red_rule(graph, node) -> RollingInactivity:
    types = set(graph.objects(node, RDF.type))
    if not isinstance(node, (URIRef, BNode)) or len(types) != 1 or not types <= RULE_TYPES:
        raise ValueError("Укажите один тип правила, dash:RollingDealInactivity или dash:ActivityDealInactivity")
    by_event = DASH.ActivityDealInactivity in types
    allowed = (RULE_PREDICATES - {ACTIVITY_DATE_PROPERTY}) | EVENT_FIELDS if by_event else RULE_PREDICATES
    unsupported = set(graph.predicates(node)) - allowed
    if unsupported:
        predicate = graph.namespace_manager.normalizeUri(min(unsupported))
        raise ValueError(f"Правило простоя не поддерживает свойство {predicate}")
    date_properties = set(graph.objects(node, ACTIVITY_DATE_PROPERTY))
    if date_properties and date_properties != {B24.lastActivityTime}:
        raise ValueError("Для dash:activityDateProperty допустимо только b24:lastActivityTime")

    def literal(predicate, datatypes, description):
        values = list(graph.objects(node, predicate))
        if (len(values) != 1 or not isinstance(values[0], Literal) or values[0].language or values[0].ill_typed
                or values[0].datatype not in datatypes):
            name = graph.namespace_manager.normalizeUri(predicate)
            raise ValueError(f"Свойство {name} должно иметь ровно одно {description} значение")
        return values[0].toPython()

    age = literal(MIN_AGE_DAYS, {XSD.integer}, "целое")
    inactivity = literal(INACTIVITY_DAYS, {XSD.integer}, "целое")
    if by_event:
        return ActivityInactivity(age, inactivity, literal(DASH.eventKind, {None, XSD.string}, "строковое"),
                                  literal(DASH.linkMode, {None, XSD.string}, "строковое"),
                                  literal(DASH.completedOnly, {XSD.boolean}, "логическое"))
    return RollingInactivity(age, inactivity)


def add_red_rule(graph, profile, rule: RollingInactivity):
    node = BNode()
    graph.add((profile, DASH.redDealRule, node))
    if isinstance(rule, ActivityInactivity):
        graph.add((node, RDF.type, DASH.ActivityDealInactivity))
        graph.add((node, DASH.eventKind, Literal(rule.event_kind)))
        graph.add((node, DASH.linkMode, Literal(rule.link_mode)))
        graph.add((node, DASH.completedOnly, Literal(rule.completed_only)))
    else:
        graph.add((node, RDF.type, DASH.RollingDealInactivity))
    graph.add((node, MIN_AGE_DAYS, Literal(rule.min_age_days)))
    graph.add((node, INACTIVITY_DAYS, Literal(rule.inactivity_days)))
