"""HTTP API for dashboard analytics and block schemas."""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from rdflib.exceptions import ParserError

from services.analytics.activity_coverage import coverage_revision, read_activity_coverage
from services.analytics.classified_deals import BLOCK_IDS, read_classified_deals
from services.analytics.dashboard_schema import effective_deals_profile, load_deals_profile
from services.analytics.deal_classification import VALUE_CODE
from services.analytics.deal_risk import ActivityInactivity
from services.analytics.employee_cards import mark_available_cards, router as employee_cards_router, viewer_enabled
from services.analytics.employees_profile import effective_employees_profile
from services.analytics.leads_profile import effective_leads_profile
from services.analytics.domain import (
    GRAPH_QUERY_EXCEPTIONS,
    create_store_client,
    get_categories,
    get_deal_activity_distribution,
    get_employee_recent_activities,
    get_lead_conversion_trend,
    get_lead_employee_pulse,
    get_lead_pulse,
    get_pulse,
    get_recent_activities,
    get_red_deals,
    get_view_state,
)

app = FastAPI(title="Semantic BI Analytics", docs_url=None, redoc_url=None)
app.include_router(employee_cards_router)
logger = logging.getLogger(__name__)


def _valid_category(category: str, *, funnel: bool = False) -> bool:
    valid = {item["id"] for item in get_categories()}
    return category == "all" or category in valid


def _bad_filter(message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=400)


def _unavailable(message: str, *, available: bool | None = None, status: int = 502) -> JSONResponse:
    payload: dict[str, object] = {"error": message}
    if available is not None:
        payload["available"] = available
    return JSONResponse(payload, status_code=status)


@app.get("/health")
def health() -> dict[str, str]:
    try:
        create_store_client()
    except (ValueError, OSError) as exc:
        raise HTTPException(503, "Analytics configuration is invalid") from exc
    return {"status": "ok"}


@app.get("/api/pulse")
def pulse(project: str = "all"):
    try:
        if not _valid_category(project):
            return _bad_filter("Неизвестная категория проекта")
        payload = get_pulse(project)
        payload["categories"] = get_categories()
        return payload
    except GRAPH_QUERY_EXCEPTIONS:
        return _unavailable("GraphDB недоступен или запрос отклонён", available=False)


@app.get("/api/deal-activity-distribution")
def deal_activity_distribution(project: str = "all"):
    try:
        if not _valid_category(project):
            return _bad_filter("Неизвестная категория проекта")
        payload = dict(get_deal_activity_distribution(project))
        active_ids = set(payload.pop("active_category_ids", []))
        payload["categories"] = [category for category in get_categories() if category["id"] in active_ids]
        return payload
    except GRAPH_QUERY_EXCEPTIONS:
        return _unavailable("Не удалось получить распределение сделок по последней активности")


@app.get("/api/red-deals")
def red_deals(project: str = "all"):
    try:
        if not _valid_category(project):
            return _bad_filter("Неизвестная категория проекта")
        return {"red_deals": get_red_deals(project)}
    except GRAPH_QUERY_EXCEPTIONS:
        return _unavailable("Не удалось получить список красных сделок")


@app.get("/api/recent-activities")
def recent_activities(project: str = "all"):
    try:
        if not _valid_category(project):
            return _bad_filter("Неизвестная категория проекта")
        return {"activities": get_recent_activities(project)}
    except GRAPH_QUERY_EXCEPTIONS:
        return _unavailable("Не удалось получить последние активности")


@app.get("/api/employee-recent-activities")
def employee_recent_activities(project: str = "all", employee: str = "all", generation: str | None = None):
    try:
        profile = _profile_generation(generation, effective_employees_profile) if generation is not None else None
        if generation is not None and profile is None:
            return _stale_employees_profile()
        if not _valid_category(project):
            return _bad_filter("Неизвестная категория проекта")
        if profile:
            return profile.journal(_dashboard_store(), project, employee)
        return get_employee_recent_activities(project, employee)
    except (sqlite3.Error, SyntaxError, ParserError):
        return _unavailable("Выпуск «Сотрудников» недоступен", status=503)
    except GRAPH_QUERY_EXCEPTIONS:
        return JSONResponse({"employees": [], "activities": [],
                             "error": "Не удалось получить последние активности сотрудников"}, status_code=502)


@app.get("/api/employee-portfolio")
def employee_portfolio(request: Request, generation: str, project: str = "all"):
    try:
        profile = _profile_generation(generation, effective_employees_profile)
        if profile is None:
            return _stale_employees_profile()
        if not _valid_category(project):
            return _bad_filter("Неизвестная категория проекта")
        store = _dashboard_store()
        if profile.generation == 0:
            pulse_payload = get_pulse(project)
            payload = {key: pulse_payload[key] for key in ("available", "backend", "as_of") if key in pulse_payload}
            payload["employees"] = [dict(row) for row in pulse_payload.get("employees", [])]
        else:
            payload = profile.portfolio(store, project, datetime.now(timezone.utc))
        payload["categories"] = get_categories()
        if viewer_enabled(request):
            mark_available_cards(request, store, payload.get("employees", []))
            return JSONResponse(payload, headers={"Cache-Control": "private, no-store"})
        return payload
    except (sqlite3.Error, SyntaxError, ParserError):
        return _unavailable("Выпуск «Сотрудников» недоступен", status=503)
    except GRAPH_QUERY_EXCEPTIONS:
        return _unavailable("Не удалось получить портфели сотрудников", available=False)


@app.get("/api/lead-pulse")
def lead_pulse(generation: str | None = None):
    try:
        if generation is not None:
            profile = _profile_generation(generation, effective_leads_profile)
            if profile is None:
                return _unavailable("Выпуск «Пульса лидов» изменился. Обновите страницу.", status=409)
            return profile.pulse(_dashboard_store(), datetime.now(timezone.utc))
        return get_lead_pulse()
    except (sqlite3.Error, SyntaxError, ParserError):
        return _unavailable("Выпуск «Пульса лидов» недоступен", status=503)
    except GRAPH_QUERY_EXCEPTIONS:
        return _unavailable("Не удалось получить пульс лидов", available=False)


@app.get("/api/lead-conversion-trend")
def lead_conversion_trend(category: str = "all", generation: str | None = None, as_of: str | None = None):
    try:
        profile = _profile_generation(generation, effective_leads_profile) if generation is not None else None
        if generation is not None and profile is None:
            return _unavailable("Выпуск «Пульса лидов» изменился. Обновите страницу.", status=409)
        if not _valid_category(category, funnel=True):
            return _bad_filter("Неизвестная категория воронки")
        if profile:
            evaluated_at = _dashboard_time(as_of)
            if evaluated_at is None:
                return _bad_filter("Укажите общий момент расчёта лидов в UTC за последние пять минут")
            payload = _dashboard_store().lead_conversion_trend(category, now=evaluated_at, lead_class=profile.lead_class,
                                                              conversion_class=profile.conversion_class)
        else:
            payload = get_lead_conversion_trend(category)
        payload["categories"] = get_categories()
        return payload
    except (sqlite3.Error, SyntaxError, ParserError):
        return _unavailable("Выпуск «Пульса лидов» недоступен", status=503)
    except GRAPH_QUERY_EXCEPTIONS:
        return _unavailable("Не удалось получить пульс конверсии лидов", available=False)


@app.get("/api/lead-employee-pulse")
def lead_employee_pulse(employee: str = "all", generation: str | None = None, as_of: str | None = None):
    try:
        if generation is not None:
            profile = _profile_generation(generation, effective_employees_profile)
            if profile is None:
                return _stale_employees_profile()
            evaluated_at = _dashboard_time(as_of)
            if evaluated_at is None:
                return _bad_filter("Укажите общий момент расчёта сотрудников в UTC за последние пять минут")
            return profile.trend(_dashboard_store(), employee, evaluated_at)
        return get_lead_employee_pulse(employee)
    except (sqlite3.Error, SyntaxError, ParserError):
        return _unavailable("Выпуск «Сотрудников» недоступен", status=503)
    except GRAPH_QUERY_EXCEPTIONS:
        if generation is not None:
            return _unavailable("Не удалось получить пульс сотрудников", available=False)
        return JSONResponse({"available": False, "backend": create_store_client().backend,
                             "as_of": datetime.now(timezone.utc).isoformat(),
                             "employees": [], "employee_trend": [],
                             "error": "Не удалось получить пульс сотрудников"}, status_code=200)


@app.get("/api/view-state")
def view_state(page: str = "deals", project: str = "all", category: str = "all", employee: str = "all"):
    try:
        if page not in {"deals", "leads", "employees"}:
            return _bad_filter("Неизвестная страница для view-state")
        if not _valid_category(project):
            return _bad_filter("Неизвестная категория проекта")
        if not _valid_category(category, funnel=True):
            return _bad_filter("Неизвестная категория воронки")
        payload = get_view_state(page=page, project=project, category=category, employee=employee)
        payload["categories"] = get_categories()
        return payload
    except GRAPH_QUERY_EXCEPTIONS:
        fallback_page = page if page in {"deals", "leads", "employees"} else "deals"
        from services.analytics.domain import default_block_order
        return JSONResponse({
            "available": False,
            "page": fallback_page,
            "as_of": datetime.now(timezone.utc).isoformat(),
            "active_situations": [],
            "ontology_context": {"required_entities": [], "required_features": [], "missing_entities": [],
                                 "missing_features": [], "entity_count": 0, "feature_count": 0},
            "view_profile": {"block_order": default_block_order(fallback_page), "highlights": [],
                             "default_filters": {}, "layout_mode": "ontology-driven"},
            "metrics": {}, "categories": [], "error": "Не удалось получить адаптивное состояние вида",
        }, status_code=200)


@app.get("/api/dashboard-schema")
def dashboard_schema(request: Request, page: str = "deals"):
    if not _dashboard_schema_enabled():
        return _unavailable("Схема дашборда отключена", status=404)
    if page not in {"deals", "leads", "employees"}:
        return _bad_filter("Неизвестная страница для схемы дашборда")
    try:
        if page == "leads":
            return effective_leads_profile(create_store_client).schema
        if page == "employees":
            schema = effective_employees_profile(create_store_client).schema
            if viewer_enabled(request):
                schema["employee_cards_enabled"] = True
                return JSONResponse(schema, headers={"Cache-Control": "private, no-store"})
            return schema
        profile = effective_deals_profile(create_store_client, load_deals_profile)
        if profile.active_deal and create_store_client().backend != "graphdb":
            return _unavailable("Пользовательская классификация требует GraphDB", status=503)
        return profile.schema
    except (OSError, ValueError, SyntaxError, ParserError, sqlite3.Error):
        logger.exception("Invalid dashboard profile %s", page)
        return _unavailable("Схема дашборда недоступна", status=503)


def _dashboard_schema_enabled() -> bool:
    return os.environ.get("DASHBOARD_SCHEMA_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def _profile_generation(generation: str, loader):
    if not _dashboard_schema_enabled():
        return None
    profile = loader(create_store_client)
    return profile if generation == str(profile.generation) else None


def _dashboard_store():
    store = create_store_client()
    store.timeout = min(store.timeout, 8.0)
    return store


def _dashboard_time(as_of: str | None) -> datetime | None:
    if not as_of:
        return None
    try:
        evaluated_at = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
    except ValueError:
        return None
    now = datetime.now(timezone.utc)
    if evaluated_at.utcoffset() == timedelta(0) and now - timedelta(minutes=5) <= evaluated_at <= now:
        return evaluated_at
    return None


def _stale_employees_profile() -> JSONResponse:
    return _unavailable("Выпуск «Сотрудников» изменился. Обновите страницу.", status=409)


@app.get("/api/dashboard-blocks/{block_id}")
def dashboard_block(block_id: str, generation: str, project: str = "all", as_of: str | None = None,
                    coverage_rev: str | None = None):
    if not _dashboard_schema_enabled() or block_id not in BLOCK_IDS:
        return _unavailable("Блок дашборда недоступен", status=404)
    if not VALUE_CODE.fullmatch(project):
        return _bad_filter("Некорректный код воронки")
    now = datetime.now(timezone.utc)
    try:
        evaluated_at = datetime.fromisoformat(as_of.replace("Z", "+00:00")) if as_of else now
        if evaluated_at.utcoffset() != timedelta(0) or not now - timedelta(minutes=5) <= evaluated_at <= now:
            return _bad_filter("Момент расчёта должен быть указан в UTC за последние пять минут")
    except ValueError:
        return _bad_filter("Некорректный момент расчёта")

    try:
        profile = effective_deals_profile(create_store_client, load_deals_profile)
        if not profile.active_deal or generation != profile.schema["generation"]:
            return _unavailable("Схема сделок изменилась. Обновите страницу", status=409)
        store = create_store_client()
        store.timeout = min(store.timeout, 8.0)
        coverage = None
        if isinstance(profile.red_rule, ActivityInactivity) and block_id != "deals.activity_distribution":
            coverage = read_activity_coverage(store, now)
            if block_id == "deals.red_deals":
                if not as_of or coverage_rev != coverage_revision(coverage):
                    return _unavailable("Срез истории активностей изменился. Обновите данные.", status=409)
            elif not as_of and coverage:
                evaluated_at = coverage.evaluation_time(now)
        return read_classified_deals(store, profile.active_deal, block_id, project, evaluated_at,
                                     red_rule=profile.red_rule, coverage=coverage)
    except (SyntaxError, ParserError, sqlite3.Error):
        return _unavailable("Схема сделок недоступна", status=503)
    except GRAPH_QUERY_EXCEPTIONS:
        return _unavailable("Не удалось рассчитать данные по выбранной классификации", available=False)
