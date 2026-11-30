"""Prepare and activate deal dashboard profiles from saved ontology revisions."""

from datetime import datetime, timezone
from functools import partial
import os
import re
import sqlite3

from fastapi.responses import JSONResponse
from rdflib import RDF, URIRef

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


HEX_ID = re.compile(r"[a-f0-9]{64}")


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


def _preview(releases, directory, actor, payload):
    slug = payload.get("slug")
    if not isinstance(slug, str) or not slug.startswith(DASHBOARD_SLUG_PREFIX):
        raise OntologyError(400, "Выберите сохранённую онтологию с именем dashboard-…")
    sha = _field(payload, "source_sha")
    with checked_ontology_revision(directory, slug, sha) as text:
        graph = parse_ttl(text, slug)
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


def handle_dashboard_editor(action: str, actor: str, payload: dict, directory):
    releases = ReleaseStore()
    try:
        if action in {"classes", "preview"}:
            required = {"slug", "source_sha"}
            optional = set()
            if action == "preview":
                required |= {"class_iri", "include_activities", "project"}
                optional = {"red_rule"}
            if not required <= payload.keys() <= required | optional:
                raise OntologyError(400, "Недопустимые параметры запроса")
            return _preview(releases, directory, actor, payload)
        if action == "history":
            history = releases.history()
            return {"active_release": releases.identifier(history[0] if history else None),
                    "history": history}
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
            release = releases.rollback(actor, expected, target, scope, compile_release)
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
