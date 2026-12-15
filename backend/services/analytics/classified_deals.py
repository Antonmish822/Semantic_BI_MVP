"""Queries for the three existing blocks that share the active-deal cohort."""

from datetime import datetime, timedelta

from rdflib import URIRef

from common.query_templates import sparql_literal
from common.rdf_transport import RDFSelectTransport
from services.analytics.activity_coverage import ActivityCoverage, coverage_revision
from services.analytics.deal_classification import B24, DealClassification
from services.analytics.deal_risk import ActivityInactivity, EVENT_KINDS, RollingInactivity
from services.analytics.domain import format_red_deals, value_int, value_text


BLOCK_IDS = {"deals.kpi", "deals.red_deals", "deals.activity_distribution"}
PREFIXES = f"PREFIX b24: <{B24}>\nPREFIX xsd: <http://www.w3.org/2001/XMLSchema#>\n"
EXPLICIT_DATASET = "FROM <http://www.ontotext.com/disable-sameAs>"
ACTIVITY_LINKS = {
    "binding": "b24:bindingDeal ?deal",
    "owner": 'b24:owner ?deal ; b24:ownerTypeId "2"',
}


def _scope(graph: str, prefix: str, kind: str) -> str:
    return f"FILTER(STRSTARTS(STR({graph}), {sparql_literal(prefix + kind + ':')}))"


def _time(value: datetime) -> str:
    return sparql_literal(value.isoformat()) + "^^xsd:dateTime"


def _cohort(classification: DealClassification, prefix: str, project: str, *, validate_dates: tuple[str, ...]) -> str:
    restrictions = "\n".join(
        f"?deal {predicate.n3()} {sparql_literal(value)} ." for predicate, value in classification.conditions
    )
    project_filter = "" if project == "all" else f"FILTER(STR(?category) = {sparql_literal(project)})"
    date_checks, date_bindings = "", ""
    # Each fact must parse, have an explicit timezone and agree with the other facts for the field.
    for field in validate_dates:
        date_bindings += f"BIND({_zoned_date(f'?{field}')} AS ?{field}_zoned)\n"
        date_checks += f"""
          ((COUNT(?{field}) = COUNT(?{field}_zoned) && COUNT(DISTINCT ?{field}_zoned) = 1) AS ?{field}_valid)
        """
    return f"""{{
      SELECT ?deal (MIN(xsd:dateTime(STR(?created))) AS ?created_at)
                   (MAX(xsd:dateTime(STR(?last))) AS ?last_activity_time) {date_checks}
      WHERE {{
        GRAPH ?deal_graph {{
          ?deal b24:categoryCode ?category .
          {restrictions}
          OPTIONAL {{ ?deal b24:createdAt ?created }}
          OPTIONAL {{ ?deal b24:lastActivityTime ?last }}
        }}
        {_scope('?deal_graph', prefix, 'deal')}
        FILTER(isIRI(?deal))
        {project_filter}
        {date_bindings}
      }} GROUP BY ?deal
    }}"""


def _red_condition(prefix: str, as_of: datetime) -> str:
    return f"""BOUND(?created_at) && BOUND(?last_activity_time)
      && ?created_at < {_time(as_of - timedelta(days=10))}
      && ?last_activity_time <= ?created_at + "P1D"^^xsd:dayTimeDuration
      && NOT EXISTS {{
        GRAPH ?late_graph {{
          {{ ?late b24:bindingDeal ?deal }} UNION
          {{ ?late b24:owner ?deal ; b24:ownerTypeId "2" }}
          ?late b24:createdAt ?event_raw .
        }}
        {_scope('?late_graph', prefix, 'activity')}
        BIND(xsd:dateTime(STR(?event_raw)) AS ?event_at)
        FILTER(?event_at > ?created_at + "P1D"^^xsd:dayTimeDuration && ?event_at <= {_time(as_of)})
      }}"""


def _zoned_date(variable: str) -> str:
    return (f'IF(REGEX(STR({variable}), "(Z|[+-][0-9]{{2}}:[0-9]{{2}})$"), '
            f'xsd:dateTime(STR({variable})), ?missing)')


def _event_value(predicate: str, name: str, expression: str) -> str:
    return f"""OPTIONAL {{
        ?risk_event b24:{predicate} ?{name}_raw .
        OPTIONAL {{
          ?risk_event b24:{predicate} ?{name}_other .
          FILTER(!sameTerm(?{name}_raw, ?{name}_other))
        }}
      }}
      BIND(IF(BOUND(?{name}_other), ?missing, {expression}) AS ?{name})"""


def _matching_event(prefix: str, as_of: datetime, cutoff: datetime, rule: ActivityInactivity, *, possible: bool) -> str:
    def guard(name: str, condition: str) -> str:
        return f"(!BOUND(?{name}) || ({condition}))" if possible else f"({condition})"

    owner_type = _event_value("ownerTypeId", "risk_owner",
                              'IF(REGEX(STR(?risk_owner_raw), "^[1-9][0-9]*$"), STR(?risk_owner_raw), ?missing)')
    by_link = {
        "binding": "{ ?risk_event b24:bindingDeal ?deal }",
        "owner": f"""{{ ?risk_event b24:owner ?deal .
          {owner_type}
          BIND(true AS ?risk_owned) }}""",
    }
    patterns = " UNION ".join(by_link.values()) if rule.link_mode == "either" else by_link[rule.link_mode]
    time_window = f"?risk_at >= {_time(cutoff)} && ?risk_at >= ?created_at && ?risk_at <= {_time(as_of)}"
    fields = [("createdAt", "risk_at", _zoned_date("?risk_at_raw"), time_window)]
    if codes := EVENT_KINDS[rule.event_kind]:
        allowed = ", ".join(sparql_literal(code) for code in codes)
        kind = 'IF(STR(?risk_type_raw) IN ("0", "1", "2", "3", "4", "5", "6"), STR(?risk_type_raw), ?missing)'
        fields.append(("typeId", "risk_type", kind, f"?risk_type IN ({allowed})"))
    if rule.completed_only:
        completion = """IF(STR(?risk_done_raw) IN ("Y", "N"), STR(?risk_done_raw) = "Y",
           IF(datatype(?risk_done_raw) = xsd:boolean && STR(?risk_done_raw) IN ("true", "false", "1", "0"),
             STR(?risk_done_raw) IN ("true", "1"), ?missing))"""
        fields.append(("completed", "risk_done", completion, "?risk_done = true"))
    bindings = "\n".join(_event_value(predicate, name, expression) for predicate, name, expression, _ in fields)
    owner_guard = guard("risk_owner", '?risk_owner = "2"')
    filters = "\n".join(f"FILTER({guard(name, condition)})" for _, name, _, condition in fields)
    return f"""EXISTS {{
      GRAPH ?risk_graph {{
        {patterns}
        {bindings}
      }}
      {_scope('?risk_graph', prefix, 'activity')}
      {'' if possible else 'FILTER(isIRI(?risk_event))'}
      FILTER(!BOUND(?risk_owned) || {owner_guard})
      {filters}
    }}"""


def _red_status(prefix: str, as_of: datetime, rule: RollingInactivity | None,
                coverage: ActivityCoverage | None) -> str:
    if rule is None:
        return f'IF(({_red_condition(prefix, as_of)}), "red", "clear")'
    now = _time(as_of)
    age_cutoff = _time(as_of - timedelta(days=rule.min_age_days))
    cutoff = as_of - timedelta(days=rule.inactivity_days)
    if isinstance(rule, ActivityInactivity):
        matching = _matching_event(prefix, as_of, cutoff, rule, possible=False)
        absence = '"unknown"'
        if coverage and coverage.through >= as_of:
            complete = "true" if coverage.start <= cutoff else f"?created_at >= {_time(coverage.start)}"
            maybe_matching = _matching_event(prefix, as_of, cutoff, rule, possible=True)
            absence = f'IF(({complete}) && !({maybe_matching}), "red", "unknown")'
        return f"""IF(!?created_valid || ?created_at > {now}, "unknown",
          IF(?created_at > {age_cutoff}, "clear", IF({matching}, "clear", {absence})))"""

    return f"""IF(!?created_valid || ?created_at > {now}, "unknown",
        IF(?created_at > {age_cutoff}, "clear",
          IF(!?last_valid || ?last_activity_time < ?created_at || ?last_activity_time > {now}, "unknown",
            IF(?last_activity_time <= {_time(cutoff)}, "red", "clear"))))"""


def _latest_activity(kind: str, prefix: str, as_of: datetime) -> str:
    link = ACTIVITY_LINKS[kind]
    return f"""OPTIONAL {{
      GRAPH ?{kind}_graph {{
        ?{kind}_activity {link} ; b24:createdAt ?{kind}_raw .
        OPTIONAL {{ ?{kind}_activity b24:subject ?{kind}_subject }}
        OPTIONAL {{ ?{kind}_activity b24:responsible ?{kind}_responsible }}
      }}
      {_scope(f'?{kind}_graph', prefix, 'activity')}
      BIND(xsd:dateTime(STR(?{kind}_raw)) AS ?{kind}_activity_at)
      FILTER(?{kind}_activity_at <= {_time(as_of)} && isIRI(?{kind}_activity))
      FILTER NOT EXISTS {{
        GRAPH ?{kind}_newer_graph {{ ?{kind}_newer {link} ; b24:createdAt ?{kind}_newer_raw }}
        {_scope(f'?{kind}_newer_graph', prefix, 'activity')}
        BIND(xsd:dateTime(STR(?{kind}_newer_raw)) AS ?{kind}_newer_at)
        FILTER(isIRI(?{kind}_newer) && ?{kind}_newer_at <= {_time(as_of)} &&
          (?{kind}_newer_at > ?{kind}_activity_at ||
            (?{kind}_newer_at = ?{kind}_activity_at && STR(?{kind}_newer) < STR(?{kind}_activity))))
      }}
    }}"""


def _red_query(cohort: str, prefix: str, as_of: datetime, risk_status: str) -> str:
    activities = "\n".join(_latest_activity(kind, prefix, as_of) for kind in ACTIVITY_LINKS)
    return f"""{PREFIXES}
      SELECT ?deal ?created_at ?last_activity_time (MIN(STR(?deal_title)) AS ?title)
        (SAMPLE(?deal_assignee) AS ?assigned_to)
        (SAMPLE(?binding_activity) AS ?binding_activity)
        (MAX(?binding_activity_at) AS ?binding_activity_at)
        (MIN(STR(?binding_subject)) AS ?binding_subject)
        (SAMPLE(?binding_responsible) AS ?binding_responsible)
        (SAMPLE(?owner_activity) AS ?owner_activity)
        (MAX(?owner_activity_at) AS ?owner_activity_at)
        (MIN(STR(?owner_subject)) AS ?owner_subject)
        (SAMPLE(?owner_responsible) AS ?owner_responsible)
      {EXPLICIT_DATASET} WHERE {{
        {{ SELECT ?deal ?created_at ?last_activity_time WHERE {{
            {cohort}
            FILTER(({risk_status}) = "red")
          }} ORDER BY DESC(?created_at) ?deal LIMIT 30 }}
        OPTIONAL {{
          GRAPH ?detail_graph {{ ?deal b24:title ?deal_title }}
          {_scope('?detail_graph', prefix, 'deal')}
        }}
        OPTIONAL {{
          GRAPH ?assignment_graph {{ ?deal b24:assignedTo ?deal_assignee }}
          {_scope('?assignment_graph', prefix, 'deal')}
        }}
        {activities}
      }} GROUP BY ?deal ?created_at ?last_activity_time ORDER BY DESC(?created_at) ?deal"""


def _summary_query(cohort: str, as_of: datetime, risk_status: str, *, include_unknown: bool) -> str:
    counts = "\n".join(
        f"(SUM(IF(BOUND(?created_at) && ?created_at >= {_time(as_of - timedelta(days=days))}"
        f" && ?created_at <= {_time(as_of)}, 1, 0)) AS ?{name})"
        for days, name in ((1, "created_24h"), (7, "created_7d"), (30, "created_30d"))
    )
    unknown = '(SUM(IF(?risk_status = "unknown", 1, 0)) AS ?red_deals_unknown_count)' if include_unknown else ""
    return f"""{PREFIXES}
      SELECT (COUNT(?deal) AS ?active_deals) {counts}
        (SUM(IF(?risk_status = "red", 1, 0)) AS ?red_deals_count) {unknown}
      {EXPLICIT_DATASET} WHERE {{
        {cohort}
        BIND(({risk_status}) AS ?risk_status)
      }}"""


def _distribution_query(cohort: str, as_of: datetime) -> str:
    bucket = '"0"'
    for days in range(5, 31, 5):
        bucket = f'IF(?last_activity_time <= {_time(as_of - timedelta(days=days))}, "{days}", {bucket})'
    return f"""{PREFIXES}
      SELECT ?bucket (COUNT(?deal) AS ?deal_count) {EXPLICIT_DATASET} WHERE {{
        {cohort}
        BIND(IF(COALESCE(DATATYPE(?last_activity_time) = xsd:dateTime, false), {bucket}, "no_date") AS ?bucket)
      }} GROUP BY ?bucket"""


def _enrich_responsible(store: RDFSelectTransport, rows: list[dict[str, dict[str, str]]]) -> None:
    roles = {"assigned_to": "manager_name", "binding_responsible": "binding_responsible_name",
             "owner_responsible": "owner_responsible_name"}
    people = {row[field]["value"] for row in rows for field in roles if row.get(field, {}).get("type") == "uri"}
    if not people:
        return
    values = " ".join(URIRef(person).n3() for person in sorted(people))
    query = f"""{PREFIXES}
      SELECT ?user (MIN(STR(?name)) AS ?name_label) {EXPLICIT_DATASET} WHERE {{
        VALUES ?user {{ {values} }}
        GRAPH ?user_graph {{ ?user b24:fullName ?name }}
        {_scope('?user_graph', store.graph_prefix, 'user')}
      }} GROUP BY ?user"""
    names = {value_text(row, "user"): row["name_label"] for row in store.select(query, explicit_only=True)
             if "user" in row and "name_label" in row}
    for row in rows:
        for field, label in roles.items():
            if (person := value_text(row, field)) in names:
                row[label] = names[person]


def _categories(store: RDFSelectTransport) -> list[dict[str, str]]:
    query = f"""{PREFIXES}
      SELECT ?code (MIN(STR(?name)) AS ?label) {EXPLICIT_DATASET} WHERE {{
        GRAPH ?category_graph {{ ?category b24:name ?name }}
        {_scope('?category_graph', store.graph_prefix, 'category')}
        BIND(STRAFTER(STR(?category), "https://example.org/bitrix24/category/") AS ?code)
        FILTER(?code != "")
      }} GROUP BY ?code ORDER BY ?label ?code"""
    return [{"id": row["code"]["value"], "name": row["label"]["value"]}
            for row in store.select(query, explicit_only=True) if "code" in row and "label" in row]


def read_classified_deals(store: RDFSelectTransport, classification: DealClassification,
                          block: str, project: str, as_of: datetime, *,
                          red_rule: RollingInactivity | None = None,
                          coverage: ActivityCoverage | None = None) -> dict[str, object]:
    if store.backend != "graphdb" or not store.graph_prefix.endswith(":") or store.graph_prefix == ":":
        raise ValueError("Classified deals require GraphDB with a configured entity graph prefix")
    by_event = isinstance(red_rule, ActivityInactivity)
    validate_dates = ()
    if red_rule is not None and block != "deals.activity_distribution":
        validate_dates = ("created",) if by_event else ("created", "last")
    cohort = _cohort(classification, store.graph_prefix, project, validate_dates=validate_dates)
    meta = {"available": True, "backend": store.backend, "as_of": as_of.isoformat()}
    if block == "deals.kpi":
        risk = _red_status(store.graph_prefix, as_of, red_rule, coverage)
        rows = store.select(_summary_query(cohort, as_of, risk, include_unknown=bool(validate_dates)), explicit_only=True)
        row = rows[0] if rows else {}
        fields = ("active_deals", "created_24h", "created_7d", "created_30d", "red_deals_count")
        if validate_dates:
            fields += ("red_deals_unknown_count",)
        if by_event:
            meta["coverage_revision"] = coverage_revision(coverage)
            meta["activity_coverage_verified"] = bool(
                coverage and coverage.start <= as_of - timedelta(days=red_rule.inactivity_days)
                and as_of <= coverage.through)
        return {**meta, "categories": _categories(store), "summary": {name: value_int(row, name) for name in fields}}
    if block == "deals.red_deals":
        risk = _red_status(store.graph_prefix, as_of, red_rule, coverage)
        rows = store.select(_red_query(cohort, store.graph_prefix, as_of, risk), explicit_only=True)
        _enrich_responsible(store, rows)
        return {**meta, "red_deals": format_red_deals(rows)}
    if block == "deals.activity_distribution":
        rows = store.select(_distribution_query(cohort, as_of), explicit_only=True)
        counts = {value_text(row, "bucket"): value_int(row, "deal_count") for row in rows}
        buckets = [{"key": day, "label": f"{day}–{day + 5} дней", "deal_count": counts.get(str(day), 0)}
                   for day in range(0, 30, 5)]
        buckets.extend([
            {"key": 30, "label": "30+ дней", "deal_count": counts.get("30", 0)},
            {"key": None, "label": "Нет даты", "deal_count": counts.get("no_date", 0)},
        ])
        return {**meta, "total_deals": sum(counts.values()), "buckets": buckets}
    raise ValueError("Unknown classified deal block")
