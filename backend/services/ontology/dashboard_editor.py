"""Prepare and activate deal dashboard profiles from saved ontology revisions."""

from datetime import date, datetime, time, timedelta, timezone
from functools import partial
import os
import re
import sqlite3

from fastapi.responses import JSONResponse
from rdflib import Literal, OWL, RDF, RDFS, URIRef
from rdflib.exceptions import ParserError

from common.dashboard_releases import (BUNDLED, DASHBOARD_CLASS_PREFIX, DASHBOARD_SLUG_PREFIX,
                                       ReleaseConflict, ReleaseStore, enabled)
from ontology_admin import OntologyError, checked_ontology_revision, parse_ttl
from services.analytics.activity_coverage import read_activity_coverage
from services.analytics.classified_deals import read_classified_deals
from services.analytics.dashboard_schema import (B24, BUILTIN_ACTIVE_DEALS, DASH, compile_release,
                                                 inspect_dashboard_definitions, load_deals_profile, release_scope)
from services.analytics.deal_classification import VALUE_CODE
from services.analytics.deal_risk import ActivityInactivity, RollingInactivity, add_red_rule, red_rule_from_dict
from services.analytics.domain import GRAPH_QUERY_EXCEPTIONS, create_store_client
from services.analytics.employees_profile import EMPLOYEE_ROLES, EmployeesProfile, compile_employees_release
from services.analytics.lead_response import (RESPONSE_COHORT_DAYS, RESPONSE_TREND_DAYS, compare_lead_sla,
                                              response_context)
from services.analytics.lead_response_rule import LeadResponseRule, add_lead_response_rule, compile_lead_response_rule
from services.analytics.leads_profile import LEAD_ROLES, LeadsProfile, compile_leads_release


HEX_ID = re.compile(r"[a-f0-9]{64}")
STANDARD_LEAD_RESPONSE = LeadResponseRule(120, "any", "owner", False, "any")


def _field(data: dict, key: str, pattern=HEX_ID) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise OntologyError(400, f"Недопустимое значение {key}")
    return value


def _build_snapshot(graph, iri: str, include_activities: bool, selection, current_rule: RollingInactivity | None):
    subject = DASH["saved-deals"]
    if any(graph.subjects(RDF.type, DASH.DealsProfile)) or any(graph.predicate_objects(subject)):
        raise ValueError("Назначьте классы и правило в панели выпуска дашборда")
    graph.add((subject, RDF.type, DASH.DealsProfile))
    graph.add((subject, DASH.activeDealClass, URIRef(iri)))
    graph.add((subject, DASH.dealUniverseClass, B24.Deal))
    if include_activities:
        graph.add((subject, DASH.dealActivityHistoryClass, B24.Activity))
    if isinstance(selection, str) and selection.startswith(DASHBOARD_CLASS_PREFIX):
        graph.add((subject, DASH.redDealRule, URIRef(selection)))
    elif selection != "standard":
        rule = current_rule if selection is None else red_rule_from_dict(selection)
        if rule is not None:
            add_red_rule(graph, subject, rule)
    ttl = graph.serialize(format="turtle")
    return ttl, compile_release(ttl, "preview")


def _read_source(directory, payload):
    slug = payload.get("slug")
    if not isinstance(slug, str) or not slug.startswith(DASHBOARD_SLUG_PREFIX):
        raise OntologyError(400, "Выберите сохранённую онтологию с именем dashboard-…")
    sha = _field(payload, "source_sha")
    with checked_ontology_revision(directory, slug, sha) as text:
        graph = parse_ttl(text, slug)
    return slug, sha, graph


def _preview(releases, directory, actor, payload):
    slug, sha, graph = _read_source(directory, payload)
    if "class_iri" not in payload:
        definitions = inspect_dashboard_definitions(graph)
        definitions["classes"].append({"iri": str(B24.ActiveDeal), "label": "Все активные сделки (стандартный класс)"})
        return definitions

    iri = payload["class_iri"]
    include_activities = payload.get("include_activities")
    if (not isinstance(iri, str) or (iri != str(B24.ActiveDeal) and not iri.startswith(DASHBOARD_CLASS_PREFIX))
            or (include_activities is not None and not isinstance(include_activities, bool))):
        raise OntologyError(400, "Выберите допустимый класс и настройку таблицы активностей")
    project = _field(payload, "project", VALUE_CODE)
    store = create_store_client()
    store.timeout = min(store.timeout, 8.0)
    scope = release_scope(store)
    current = releases.active()
    if current and current["ttl"] and current["scope"] != scope:
        raise ReleaseConflict("Активный выпуск принадлежит другому источнику данных")
    current_profile = compile_release(current["ttl"], current["id"]) if current and current["ttl"] else load_deals_profile()
    before_ids = [block["id"] for tab in current_profile.schema["tabs"] for block in tab["blocks"]]
    if include_activities is None:
        include_activities = "deals.recent_activities" in before_ids
    try:
        ttl, candidate = _build_snapshot(graph, iri, include_activities, payload.get("red_rule"), current_profile.red_rule)
    except ValueError as exc:
        raise OntologyError(422, str(exc)) from exc
    baseline = current_profile.active_deal or BUILTIN_ACTIVE_DEALS
    as_of = datetime.now(timezone.utc)
    coverage = None
    if isinstance(current_profile.red_rule, ActivityInactivity) or isinstance(candidate.red_rule, ActivityInactivity):
        coverage = read_activity_coverage(store, as_of)
        if coverage:
            as_of = coverage.evaluation_time(as_of)
    before = read_classified_deals(store, baseline, "deals.kpi", project, as_of,
                                   red_rule=current_profile.red_rule, coverage=coverage)
    after = read_classified_deals(store, candidate.active_deal, "deals.kpi", project, as_of,
                                  red_rule=candidate.red_rule, coverage=coverage)
    distribution = read_classified_deals(store, candidate.active_deal, "deals.activity_distribution", project, as_of)
    after_ids = [block["id"] for tab in candidate.schema["tabs"] for block in tab["blocks"]]
    preview, expires = releases.stage(actor, releases.identifier(current), ttl, slug, sha, candidate.active_deal.label, scope)
    return {"preview_id": preview, "expires": expires, "as_of": as_of.isoformat(),
            "before": before["summary"], "after": after["summary"],
            "before_label": baseline.label, "candidate_label": candidate.active_deal.label,
            "before_rule": current_profile.schema.get("red_rule"), "candidate_rule": candidate.schema.get("red_rule"),
            "before_activity_coverage_verified": before.get("activity_coverage_verified"),
            "candidate_activity_coverage_verified": after.get("activity_coverage_verified"),
            "bundled_metrics": current_profile.active_deal is None,
            "distribution": distribution["buckets"], "added": [item for item in after_ids if item not in before_ids],
            "removed": [item for item in before_ids if item not in after_ids]}


def _role_choices(graph, roles):
    definitions = {}
    candidates = sorted({iri for iri in graph.subjects(RDF.type, OWL.Class)
                         if isinstance(iri, URIRef) and str(iri).startswith(DASHBOARD_CLASS_PREFIX)})
    for role, (_, default, label, compiler) in roles.items():
        choices = [{"iri": str(default), "label": label}]
        for iri in candidates:
            try:
                classification = compiler(graph, iri)
            except ValueError:
                continue
            choices.append({"iri": str(iri), "label": classification.label})
        definitions[role] = choices
    return definitions


def _lead_metrics(store, profile: LeadsProfile, category, now, context=None):
    pulse = profile.pulse(store, now, context)
    conversion = store.lead_conversion_trend(category, now=now, lead_class=profile.lead_class,
                                             conversion_class=profile.conversion_class)["conversion_trend"][-1]
    summary = pulse["summary"]
    return {**summary, "red_rows": len(pulse["red_leads"]),
            "sla_met_count": summary.get("sla_met_count", summary.get("sla_within_2h_count")),
            "sla_ratio": summary.get("sla_ratio", summary.get("sla_within_2h_ratio")),
            "conversion_sample_size": conversion["sample_size"],
            "average_conversion_minutes": conversion["average_conversion_minutes"]}


def _employee_metrics(store, profile: EmployeesProfile, category, now, context=None):
    portfolio = profile.portfolio(store, category, now)["employees"]
    journal = profile.journal(store, category)
    trend = profile.trend(store, now=now)
    point = trend["employee_trend"][-1]
    return {"portfolio_rows": len(portfolio), "journal_employees": len(journal["employees"]),
            "journal_rows": len(journal["activities"]), "trend_employees": len(trend["employees"]),
            **{metric: sum(row[metric] for row in portfolio)
               for metric in ("active_deals", "activities_24h", "activities_7d", "activities_30d", "inactive_deals_7d")},
            **{metric: point[metric] for metric in ("response_sample_size", "conversion_sample_size",
                                                   "average_response_minutes", "average_conversion_minutes")}}


ROLE_EDITORS = {
    "leads": (DASH.LeadsProfile, LEAD_ROLES, compile_leads_release, LeadsProfile, _lead_metrics),
    "employees": (DASH.EmployeesProfile, EMPLOYEE_ROLES, compile_employees_release, EmployeesProfile, _employee_metrics),
}
ROLE_FIELDS = {"reportable_lead": "lead_class_iri", "conversion_deal": "conversion_class_iri",
               "reportable_user": "user_class_iri", "portfolio_deal": "portfolio_class_iri"}


def _response_choices(graph):
    choices, issues = [], []
    for node in sorted(set(graph.subjects(RDF.type, DASH.LeadResponseSla))):
        labels = sorted(str(label).strip() for label in graph.objects(node, RDFS.label)
                        if isinstance(label, Literal) and str(label).strip())
        label = labels[0][:120] if labels else str(node)
        try:
            if not isinstance(node, URIRef) or not str(node).startswith(DASHBOARD_CLASS_PREFIX):
                raise ValueError("Укажите именованное определение SLA из пространства классов дашборда")
            rule = compile_lead_response_rule(graph, node)
        except ValueError as exc:
            issues.append({"label": label, "message": str(exc)})
        else:
            choices.append({"iri": str(node), "label": label, "rule": rule.as_dict()})
    return {"response_rules": choices, "response_issues": issues}


def _preview_roles(page, releases, directory, actor, payload):
    profile_type, roles, compiler, bundled, metrics = ROLE_EDITORS[page]
    slug, sha, graph = _read_source(directory, payload)
    if "category" not in payload:
        return {**_role_choices(graph, roles), **(_response_choices(graph) if page == "leads" else {})}

    subject = DASH[f"saved-{page}"]
    if any(graph.subjects(RDF.type, profile_type)) or any(graph.predicate_objects(subject)):
        raise OntologyError(422, "Назначьте классы в панели выпуска дашборда")
    graph.add((subject, RDF.type, profile_type))
    for role, (predicate, default, _, _) in roles.items():
        value = payload[ROLE_FIELDS[role]]
        if not isinstance(value, str) or (value != str(default) and not value.startswith(DASHBOARD_CLASS_PREFIX)):
            raise OntologyError(400, f"Выберите допустимый класс для роли {role}")
        graph.add((subject, predicate, URIRef(value)))
    category = _field(payload, "category", VALUE_CODE)
    store = create_store_client()
    store.timeout = min(store.timeout, 8.0)
    if store.backend != "graphdb":
        raise OntologyError(422, "Выпуск дашборда требует GraphDB")
    if category != "all" and category not in {item["id"] for item in store.categories()}:
        raise OntologyError(400, "Неизвестный код воронки")
    scope = release_scope(store)
    current = releases.active()
    if current and current["ttl"] and current["scope"] != scope:
        raise ReleaseConflict("Активный выпуск принадлежит другому источнику данных")
    baseline = compiler(current["ttl"], current["id"]) if current and current["ttl"] else bundled()
    try:
        if page == "leads":
            selection = payload.get("response_rule")
            if isinstance(selection, str) and selection.startswith(DASHBOARD_CLASS_PREFIX):
                graph.add((subject, DASH.leadResponseRule, URIRef(selection)))
            elif selection != "standard":
                rule = baseline.response_rule if selection is None else LeadResponseRule.from_dict(selection)
                if rule:
                    add_lead_response_rule(graph, subject, rule)
        ttl = graph.serialize(format="turtle")
        candidate = compiler(ttl, "preview")
    except ValueError as exc:
        raise OntologyError(422, str(exc)) from exc
    now = datetime.now(timezone.utc)
    context = None
    if page == "leads" and (baseline.response_rule or candidate.response_rule):
        context = response_context(store, now)
        now = context.as_of
    before = metrics(store, baseline, category, now, context)
    after = metrics(store, candidate, category, now, context)
    classifications = candidate.schema["classifications"]
    label = " · ".join(item["label"] for item in classifications.values())
    preview, expires = releases.stage(actor, releases.identifier(current), ttl, slug, sha, label, scope)
    return {"preview_id": preview, "expires": expires, "as_of": now.isoformat(),
            "before": before, "after": after, "before_classes": baseline.schema["classifications"],
            "candidate_classes": classifications,
            "before_response_rule": baseline.schema.get("response_rule"), "candidate_response_rule": candidate.schema.get("response_rule")}


def _comparison_version(releases, release_id, scope):
    profile, current_at = LeadsProfile(), None
    if release_id != BUNDLED:
        snapshot = releases.snapshot(release_id)
        if snapshot is None:
            raise OntologyError(404, "Выпуск «Пульса лидов» не найден")
        current_at = snapshot["current_at"]
        if snapshot["ttl"]:
            if snapshot["scope"] != scope:
                raise ReleaseConflict("Выпуск принадлежит другому источнику данных")
            try:
                profile = compile_leads_release(snapshot["ttl"], release_id)
            except (ValueError, SyntaxError, ParserError) as exc:
                raise OntologyError(503, "Снимок выпуска недоступен") from exc
    rule = profile.response_rule or STANDARD_LEAD_RESPONSE
    return profile, rule, {"id": release_id, "current_at": current_at, "rule": rule.as_dict(),
                           "standard": profile.response_rule is None}


def _compare_sla(releases, payload):
    if set(payload) != {"first_release", "second_release", "day"}:
        raise OntologyError(400, "Выберите два выпуска и дату среза")
    release_ids = [BUNDLED if payload[field] == BUNDLED else _field(payload, field)
                   for field in ("first_release", "second_release")]
    if len(set(release_ids)) != 2:
        raise OntologyError(400, "Выберите два разных выпуска")
    now = datetime.now(timezone.utc)
    raw_day = payload["day"]
    try:
        day = date.fromisoformat(raw_day)
        if day.isoformat() != raw_day or day < date.min + timedelta(days=RESPONSE_TREND_DAYS + RESPONSE_COHORT_DAYS - 1):
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise OntologyError(400, "Укажите дату среза в формате ГГГГ-ММ-ДД") from exc
    if day >= now.date():
        raise OntologyError(400, "Укажите завершившийся день по UTC")
    as_of = datetime.combine(day, time.max, tzinfo=timezone.utc)
    store = create_store_client()
    store.timeout = min(store.timeout, 8.0)
    scope = release_scope(store)
    first, first_rule, first_version = _comparison_version(releases, release_ids[0], scope)
    _, second_rule, second_version = _comparison_version(releases, release_ids[1], scope)
    coverage = read_activity_coverage(store, now)
    baseline, candidate = compare_lead_sla(store, first.lead_class, first_rule, second_rule, as_of, coverage)
    return {"as_of": as_of.isoformat(), "cohort": first.schema["classifications"]["reportable_lead"],
            "activity_coverage": ({"from": coverage.start.isoformat(), "through": coverage.through.isoformat()}
                                  if coverage else None),
            "series": [{**first_version, "trend": baseline}, {**second_version, "trend": candidate}]}


def handle_dashboard_editor(action: str, actor: str, payload: dict, directory):
    try:
        page = payload.get("page", "deals")
        if not isinstance(page, str) or (page != "deals" and page not in ROLE_EDITORS):
            raise OntologyError(400, "Неизвестный дашборд")
        releases = ReleaseStore(page=page)
        payload = {key: value for key, value in payload.items() if key != "page"}
        if action in {"classes", "preview"}:
            required = {"slug", "source_sha"}
            optional = set()
            if action == "preview":
                if page in ROLE_EDITORS:
                    required |= {"category", *(ROLE_FIELDS[role] for role in ROLE_EDITORS[page][1])}
                    if page == "leads":
                        optional = {"response_rule"}
                else:
                    required |= {"class_iri", "include_activities", "project"}
                    optional = {"red_rule"}
            if not required <= payload.keys() <= required | optional:
                raise OntologyError(400, "Недопустимые параметры запроса")
            if page in ROLE_EDITORS:
                return _preview_roles(page, releases, directory, actor, payload)
            return _preview(releases, directory, actor, payload)
        if action == "history":
            history = releases.history()
            return {"active_release": releases.identifier(history[0] if history else None),
                    "history": history}
        if action == "compare-sla" and page == "leads":
            return _compare_sla(releases, payload)
        if action not in {"activate", "rollback"}:
            raise OntologyError(404, "Операция с профилем не найдена")
        scope = release_scope(create_store_client())
        if action == "activate":
            release = releases.activate(actor, _field(payload, "preview_id"), scope,
                                        partial(checked_ontology_revision, directory))
        else:
            target = payload.get("target")
            if target != BUNDLED:
                target = _field(payload, "target")
            expected = payload.get("expected_release")
            if expected != BUNDLED:
                expected = _field(payload, "expected_release")
            compiler = ROLE_EDITORS[page][2] if page in ROLE_EDITORS else compile_release
            release = releases.rollback(actor, expected, target, scope, compiler)
        return {"release_id": release}
    except OntologyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=exc.status)
    except ReleaseConflict as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    except sqlite3.Error:
        return JSONResponse({"error": "Хранилище выпусков недоступно"}, status_code=503)
    except GRAPH_QUERY_EXCEPTIONS:
        return JSONResponse({"error": "Не удалось прочитать или рассчитать профиль"}, status_code=502)


def editor_enabled() -> bool:
    return enabled() and len(os.environ.get("DASHBOARD_INTERNAL_SECRET", "")) >= 32
