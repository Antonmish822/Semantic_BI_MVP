"""Use one evidence-based response status in the Leads KPI, trend and queue."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from rdflib import URIRef

from services.analytics.activity_coverage import ActivityCoverage, read_activity_coverage, read_projection_coverage
from services.analytics.classified_deals import EXPLICIT_DATASET, PREFIXES, _scope
from services.analytics.deal_classification import EntityClassification
from services.analytics.deal_risk import EVENT_KINDS
from services.analytics.domain import _class_patterns, average, value_int, value_text
from services.analytics.lead_response_rule import LeadResponseRule
from services.analytics.sla_calendar import WorkDeadlineIndex


MAX_FACT_ROWS = 50_000
RESPONSE_TREND_DAYS = 90
RESPONSE_COHORT_DAYS = 30
OWNER_LINK = "{ ?event b24:owner ?lead . OPTIONAL { ?event b24:ownerTypeId ?owner_type_raw } }"
BINDING_LINK = "{ ?event b24:bindingLead ?lead . BIND(true AS ?binding_found) }"


@dataclass(frozen=True)
class ResponseContext:
    as_of: datetime
    activities: ActivityCoverage | None = None
    deal_links: ActivityCoverage | None = None


def response_context(store, now: datetime) -> ResponseContext:
    activities = read_activity_coverage(store, now)
    deal_links = read_projection_coverage(store, now, "DASHBOARD_LEAD_DEAL_COVERAGE_FILE")
    fresh_points = [manifest.evaluation_time(now) for manifest in (activities, deal_links) if manifest]
    return ResponseContext(min(fresh_points, default=now), activities, deal_links)


@dataclass
class LeadObservation:
    uri: str
    created: datetime
    status_known: bool
    converted: bool
    linked: bool | None
    first: datetime | None = None
    ambiguous: datetime | None = None
    deadline: datetime | None = None


def _read_rows(store, query):
    rows = store.select(query, explicit_only=True)
    if len(rows) > MAX_FACT_ROWS:
        raise ValueError("Область расчёта SLA превышает лимит наблюдений")
    return rows


def _date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is not None:
            return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    return None


def _lead_observations(store, lead_class: EntityClassification | None, as_of: datetime):
    conditions = _class_patterns("?lead", lead_class) if lead_class else ""
    prefix = store.graph_prefix
    query = f"""{PREFIXES}
      SELECT ?lead ?created ?created_count ?status_count ?converted (BOUND(?has_deal) AS ?linked)
      {EXPLICIT_DATASET} WHERE {{
        {{ SELECT ?lead (SAMPLE(?created_raw) AS ?created) (COUNT(DISTINCT ?created_raw) AS ?created_count)
                  (COUNT(DISTINCT ?status_raw) AS ?status_count)
                  (MAX(IF(COALESCE(UCASE(STR(?status_raw)) = "CONVERTED", false), 1, 0)) AS ?converted)
           WHERE {{
             GRAPH ?lead_graph {{
               ?lead b24:createdAt ?created_raw .
               {conditions}
             }}
             {_scope('?lead_graph', prefix, 'lead')}
             OPTIONAL {{
               GRAPH ?status_graph {{ ?lead b24:statusCode ?status_raw }}
               {_scope('?status_graph', prefix, 'lead')}
             }}
             FILTER(isIRI(?lead))
           }} GROUP BY ?lead }}
        OPTIONAL {{
          SELECT DISTINCT ?lead (true AS ?has_deal)
          WHERE {{
            GRAPH ?deal_graph {{ ?deal b24:originLead ?lead }}
            {_scope('?deal_graph', prefix, 'deal')}
          }}
        }}
      }} LIMIT {MAX_FACT_ROWS + 1}"""
    observations = {}
    invalid_starts = 0
    for row in _read_rows(store, query):
        uri = value_text(row, "lead")
        created = _date(value_text(row, "created")) if value_int(row, "created_count") == 1 else None
        if not created:
            invalid_starts += 1
        elif uri and created <= as_of:
            linked = value_text(row, "linked")
            has_deal_link = None if linked not in {"true", "1", "false", "0"} else linked in {"true", "1"}
            observations[uri] = LeadObservation(uri, created, value_int(row, "status_count") == 1,
                                                value_int(row, "converted") == 1, has_deal_link)
    return observations, invalid_starts


def _activity_rows(store, lead_class: EntityClassification | None, *rules: LeadResponseRule):
    prefix = store.graph_prefix
    conditions = _class_patterns("?lead", lead_class) if lead_class else ""
    links = {"owner": OWNER_LINK, "binding": BINDING_LINK, "either": f"{OWNER_LINK} UNION {BINDING_LINK}"}
    by_mode = {mode: [] for mode in sorted({rule.link_mode for rule in rules})}
    link_patterns = " UNION ".join(f'{{ {{ {links[mode]} }} BIND("{mode}" AS ?link_mode) }}' for mode in by_mode)
    fields = {"created": "createdAt", "owner_type": "ownerTypeId"}
    if any(rule.event_kind != "any" for rule in rules):
        fields["kind"] = "typeId"
    if any(rule.completed_only for rule in rules):
        fields["completed"] = "completed"
    if any(rule.direction != "any" for rule in rules):
        fields["direction"] = "direction"
    bindings = "\n".join(f"OPTIONAL {{ ?event b24:{field} ?{key}_raw }}"
                         for key, field in fields.items() if key != "owner_type")
    aggregates = "\n".join(f"(SAMPLE(?{key}_raw) AS ?{key}) (COUNT(DISTINCT ?{key}_raw) AS ?{key}_count)"
                           for key in fields)
    query = f"""{PREFIXES}
      SELECT ?lead ?event ?link_mode (MAX(IF(BOUND(?binding_found), 1, 0)) AS ?bound) {aggregates}
      {EXPLICIT_DATASET} WHERE {{
        GRAPH ?activity_graph {{
          {link_patterns}
          {bindings}
        }}
        {_scope('?activity_graph', prefix, 'activity')}
        FILTER EXISTS {{
          GRAPH ?lead_graph {{ ?lead b24:createdAt ?lead_created . {conditions} }}
          {_scope('?lead_graph', prefix, 'lead')}
        }}
      }} GROUP BY ?lead ?event ?link_mode LIMIT {MAX_FACT_ROWS * len(by_mode) + 1}"""
    for row in store.select(query, explicit_only=True):
        matching = by_mode[value_text(row, "link_mode")]
        if len(matching) >= MAX_FACT_ROWS:
            raise ValueError("Область расчёта SLA превышает лимит наблюдений")
        matching.append(row)
    return by_mode


def _single(row, field):
    return value_text(row, field) if value_int(row, f"{field}_count") == 1 else None


def _collect_events(observations, rows, rule: LeadResponseRule, as_of: datetime):
    kinds = EVENT_KINDS[rule.event_kind]
    expected_direction = {"incoming": "1", "outgoing": "2"}.get(rule.direction)
    for row in rows:
        observation = observations.get(value_text(row, "lead"))
        if observation is None:
            continue
        event_date = _date(_single(row, "created"))
        if event_date and not observation.created <= event_date <= as_of:
            continue
        owner_type = _single(row, "owner_type")
        linked = value_int(row, "bound") == 1 or owner_type == "1"
        if not linked and owner_type and owner_type.isdecimal() and owner_type != "0":
            continue
        kind = _single(row, "kind")
        if kinds and kind in {"1", "2", "3", "4", "5", "6"} and kind not in kinds:
            continue
        completion = _single(row, "completed")
        if rule.completed_only and completion in {"N", "false", "0"}:
            continue
        direction = _single(row, "direction")
        if expected_direction and direction in {"1", "2"} and direction != expected_direction:
            continue
        confirmed = (event_date and linked and row.get("event", {}).get("type") == "uri"
                     and (not kinds or kind in kinds)
                     and (not rule.completed_only or completion in {"Y", "true", "1"})
                     and (not expected_direction or direction == expected_direction))
        if confirmed:
            if observation.first is None or event_date < observation.first:
                observation.first = event_date
        else:
            earliest = event_date or observation.created
            if observation.ambiguous is None or earliest < observation.ambiguous:
                observation.ambiguous = earliest


def response_status(observation: LeadObservation, cutoff: datetime, coverage: ActivityCoverage | None) -> str:
    deadline = observation.deadline
    if (observation.first is not None and observation.first <= cutoff
            and (deadline is None or observation.first <= deadline)):
        return "met"
    if deadline is None or cutoff < deadline:
        return "open"
    if (coverage and coverage.covers(observation.created, deadline)
            and (observation.ambiguous is None or observation.ambiguous > deadline)):
        return "breached"
    return "unknown"


def _response_point(observations, point_at: datetime, coverage: ActivityCoverage | None):
    start = point_at - timedelta(days=RESPONSE_COHORT_DAYS)
    durations = []
    met, unknown, eligible = 0, 0, 0
    for observation in observations:
        if not start <= observation.created <= point_at:
            continue
        first = observation.first
        if (first and first <= point_at and coverage and coverage.covers(observation.created, first)
                and (observation.ambiguous is None or first <= observation.ambiguous)):
            durations.append((first - observation.created).total_seconds() / 60)
        if observation.deadline is None or observation.deadline > point_at:
            continue
        eligible += 1
        status = response_status(observation, point_at, coverage)
        met += status == "met"
        unknown += status == "unknown"
    return {"average_response_minutes": average(durations), "response_sample_size": len(durations),
            "sla_ratio": met / eligible if eligible and not unknown else None, "sla_met_count": met,
            "sla_unknown_count": unknown, "sla_eligible_count": eligible}


def _queue_details(store, selected: list[LeadObservation]) -> list[dict]:
    if not selected:
        return []
    values = " ".join(URIRef(item.uri).n3() for item in selected)
    prefix = store.graph_prefix
    query = f"""{PREFIXES}
      SELECT ?lead (MIN(STR(?title_value)) AS ?title) (MIN(STR(?code)) AS ?source_code)
             (MIN(STR(?source_value)) AS ?source_name) (MIN(STR(?manager)) AS ?manager_name)
      {EXPLICIT_DATASET} WHERE {{
        VALUES ?lead {{ {values} }}
        OPTIONAL {{
          GRAPH ?title_graph {{ ?lead b24:title ?title_value }}
          {_scope('?title_graph', prefix, 'lead')}
        }}
        OPTIONAL {{
          GRAPH ?lead_source_graph {{ ?lead b24:sourceCode ?code }}
          {_scope('?lead_source_graph', prefix, 'lead')}
          OPTIONAL {{
            GRAPH ?source_graph {{ ?source b24:code ?code ; b24:name ?source_value }}
            {_scope('?source_graph', prefix, 'source')}
          }}
        }}
        OPTIONAL {{
          GRAPH ?assignment_graph {{ ?lead b24:assignedTo ?employee }}
          {_scope('?assignment_graph', prefix, 'lead')}
          GRAPH ?user_graph {{ ?employee b24:fullName ?manager }}
          {_scope('?user_graph', prefix, 'user')}
        }}
      }} GROUP BY ?lead"""
    details = {value_text(row, "lead"): row for row in store.select(query, explicit_only=True)}
    return [{"uri": observation.uri, "created_at": observation.created.isoformat(),
             "title": value_text(row, "title") or "Без названия", "source_code": value_text(row, "source_code"),
             "source_name": value_text(row, "source_name"), "manager": value_text(row, "manager_name") or "Не назначен"}
            for observation in selected for row in [details.get(observation.uri, {})]]


def _validate_store(store):
    if store.backend != "graphdb" or not store.graph_prefix.endswith(":") or store.graph_prefix == ":":
        raise ValueError("Расчёт SLA требует GraphDB и префикс графов сущностей")


def _evaluate_responses(observations, rows, rule, as_of):
    if not observations:
        return
    index = (WorkDeadlineIndex(rule.calendar, min(item.created for item in observations.values()), as_of)
             if rule.calendar is not None else None)
    duration = rule.duration
    for item in observations.values():
        item.deadline = index.deadline(item.created, duration) if index is not None else item.created + duration
    _collect_events(observations, rows, rule, as_of)


def _response_trend(observations, as_of, coverage):
    points = []
    for day in range(RESPONSE_TREND_DAYS - 1, -1, -1):
        cutoff = as_of - timedelta(days=day)
        points.append({"date": cutoff.date().isoformat(), **_response_point(observations, cutoff, coverage)})
    return points


def _trend_cohort(observations, as_of):
    start = as_of - timedelta(days=RESPONSE_TREND_DAYS - 1 + RESPONSE_COHORT_DAYS)
    return {uri: item for uri, item in observations.items() if item.created >= start}


def compare_lead_sla(store, lead_class: EntityClassification | None,
                     first: LeadResponseRule, second: LeadResponseRule,
                     as_of: datetime, coverage: ActivityCoverage | None) -> tuple[list[dict], list[dict]]:
    _validate_store(store)
    observations, _ = _lead_observations(store, lead_class, as_of)
    cohort = _trend_cohort(observations, as_of)
    rows = _activity_rows(store, lead_class, first, second) if cohort else {}

    def trend(rule):
        evaluated = {uri: replace(item) for uri, item in cohort.items()}
        _evaluate_responses(evaluated, rows.get(rule.link_mode, ()), rule, as_of)
        return _response_trend(evaluated.values(), as_of, coverage)

    baseline = trend(first)
    return baseline, baseline if first == second else trend(second)


def read_lead_response(store, lead_class: EntityClassification | None, rule: LeadResponseRule,
                       context: ResponseContext) -> dict:
    _validate_store(store)
    now = context.as_of
    observations, invalid_starts = _lead_observations(store, lead_class, now)
    if observations:
        rows = _activity_rows(store, lead_class, rule)[rule.link_mode]
        _evaluate_responses(observations, rows, rule, now)
    recent = _trend_cohort(observations, now).values()
    response_trend = _response_trend(recent, now, context.activities)
    summary = {key: value for key, value in response_trend[-1].items() if key != "date"}
    summary.update({f"created_{days}d": sum(item.created >= now - timedelta(days=days) for item in recent)
                    for days in (1, 7, 30)})
    queue, queue_unknown = [], 0
    for observation in observations.values():
        if observation.converted or observation.linked or observation.deadline is None or observation.deadline > now:
            continue
        status = response_status(observation, now, context.activities)
        if (status == "breached" and observation.status_known and observation.linked is False and context.deal_links
                and context.deal_links.covers(observation.created, now)):
            queue.append(observation)
        elif status != "met":
            queue_unknown += 1
    queue.sort(key=lambda item: (-item.created.timestamp(), item.uri))
    summary.update({"red_count": len(queue), "red_unknown_count": queue_unknown, "invalid_start_count": invalid_starts})
    return {"available": True, "backend": store.backend, "as_of": now.isoformat(), "summary": summary,
            "response_trend": response_trend, "red_leads": _queue_details(store, queue[:10])}
