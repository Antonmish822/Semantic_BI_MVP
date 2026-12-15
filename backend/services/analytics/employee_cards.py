"""Read a pinned employee card and adapt one result per source to its blocks."""
from datetime import datetime, timezone
import hmac
import json
import math
import os
import sqlite3

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from rdflib.exceptions import ParserError

from common.dashboard_releases import ReleaseStore, enabled as releases_enabled
from common.employee_card_sources import (
    EMPLOYEE_IRI_PREFIX, SECRET_HEADER, VIEW_SECRET_HEADER, configured_secret, iso_day, valid_employee_id,
    valid_fingerprint,
    repository_projection_id,
    period_parameters,
)
from common.rdf_transport import rdf_store_config
from services.analytics.dashboard_schema import release_scope
from services.analytics.domain import GRAPH_QUERY_EXCEPTIONS, create_store_client
from services.analytics.employee_directory import employee_iri, find_employees
from services.analytics.employees_profile import effective_employees_profile


router = APIRouter()
STALE_CARD = "Выпуск карточки или профиль «Сотрудники» изменился. Откройте карточку заново."


class CardDataRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    card_release: str
    profile_generation: str | int


def _projection():
    return os.environ.get("EMPLOYEE_CARD_VIEW_PROJECTION_ID", "").strip()


def _repository_projection():
    try:
        return repository_projection_id(rdf_store_config())
    except (ValueError, TypeError):
        return ""


def _authorized(request):
    secret = configured_secret("EMPLOYEE_CARD_VIEW_SECRET")
    actor = request.headers.get("x-authenticated-user", "")
    return bool(secret and actor and actor not in {"auth-disabled", "yandex-user"} and hmac.compare_digest(
        secret.encode(), request.headers.get(VIEW_SECRET_HEADER, "").encode()))


def _ready():
    return bool(releases_enabled() and (valid_fingerprint(_projection()) or _repository_projection()) and
                configured_secret("EMPLOYEE_CARD_INTERNAL_SECRET") and os.environ.get("EMPLOYEE_CARD_AGENT_URL", "").strip())


def viewer_enabled(request):
    return _ready() and _authorized(request)


def mark_available_cards(request, store, employees):
    if not viewer_enabled(request):
        return
    iris = [item["uri"] for item in employees if employee_iri(item.get("uri"))]
    try:
        available = ReleaseStore.active_card_employees(release_scope(store), iris)
    except sqlite3.Error:
        return
    for item in employees:
        if item.get("uri") in available:
            item["card_available"] = True


def _response(payload, status=200):
    return JSONResponse(payload, status_code=status, headers={"Cache-Control": "private, no-store"})


def _error(message, status):
    return _response({"error": message}, status)


def _execute_source(source, employee_id, parameters=None):
    url = os.environ["EMPLOYEE_CARD_AGENT_URL"].strip().rstrip("/")
    headers = {SECRET_HEADER: configured_secret("EMPLOYEE_CARD_INTERNAL_SECRET")}
    params = {"revision": source["revision"], "projection_id": source["projection_id"], "employee_id": employee_id}
    if parameters is not None:
        params["parameters"] = parameters
    try:
        with httpx.stream("POST", f"{url}/internal/employee-cards/queries/{source['id']}/execute",
                          headers=headers, json=params, timeout=10.0, trust_env=False) as response:
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_bytes():
                if len(body) + len(chunk) > 72 * 1024:
                    return None
                body.extend(chunk)
            return json.loads(body)
    except (httpx.HTTPError, ValueError, RecursionError):
        return None


def _valid_cell(value, kind, *, detail=False):
    if kind == "integer":
        return type(value) is int and abs(value) <= 2**53 - 1
    if kind == "number":
        return type(value) in (int, float) and abs(value) <= 2**53 - 1 and math.isfinite(value)
    if kind == "date":
        return iso_day(value)
    return (kind == "string" and isinstance(value, str) and len(value.encode("utf-8")) <= (1024 if detail else 160)
            and not any(ord(char) < 32 for char in value))


def _checked_rows(result, source):
    if (not isinstance(result, dict) or result.get("status") != "ok"
            or result.get("projection_id") != source["projection_id"] or result.get("columns") != source["columns"]
            or type(result.get("truncated")) is not bool):
        return None
    rows = result.get("bindings")
    columns = source["columns"]
    if not isinstance(rows, list) or len(rows) > source["effective_limit"]:
        return None
    if any(not isinstance(row, dict) or row.keys() != columns.keys()
           or any(not (value is None and key in source.get("nullable_columns", []))
                  and not _valid_cell(value, columns[key], detail=not source["parameters"]) for key, value in row.items()) for row in rows):
        return None
    return rows, result["truncated"]


def _block_data(block, rows, truncated):
    kind = block["kind"]
    if kind == "table":
        return [[row[column["column"]] if row[column["column"]] is not None else "" for column in block["columns"]] for row in rows]
    value = block["value_column"]
    if kind == "number":
        if block["row_selection"] == "single_value":
            return {"value": rows[0][value]} if len(rows) == 1 and not truncated else None
        day = block["date_column"]
        latest = max(row[day] for row in rows)
        matches = [row for row in rows if row[day] == latest]
        return {"value": matches[0][value], "date": latest} if len(matches) == 1 else None
    key = block["date_column"] if kind == "line" else block["category_column"]
    if len({row[key] for row in rows}) != len(rows):
        return None
    plotted = sorted(rows, key=lambda row: row[key]) if kind == "line" else rows
    return [{"label": row[key], "value": row[value]} for row in plotted]


def _render(card, employee_id, as_of=None):
    as_of = as_of or datetime.now(timezone.utc)
    results = {}
    for source in card["sources"]:
        expected = _repository_projection() if source.get("mode") == "repository" else _projection()
        if source["projection_id"] == expected:
            parameters = period_parameters(source["period"], as_of) if "period" in source else None
            data = _execute_source(source, employee_id, parameters) if parameters is not None else _execute_source(source, employee_id)
            results[source.get("key", source["id"])] = _checked_rows(data, source)
    for block in card["blocks"]:
        checked = results.get(block["source_id"])
        if checked is None:
            yield {"iri": block["iri"], "status": "source_unavailable"}
            continue
        rows, truncated = checked
        values = _block_data(block, rows, truncated) if rows else None
        empty_number = block["kind"] == "number" and isinstance(values, dict) and values.get("value") is None
        status = "empty" if not rows or empty_number else "incompatible" if values is None else "ok"
        yield {"iri": block["iri"], "status": status, "truncated": truncated, "data": values}


def _card_response(request, employee_id, data_request=None):
    if not _ready():
        return _error("Просмотр карточек отключён", 404)
    if not _authorized(request):
        return _error("Требуется подтверждённая сессия", 403)
    if not valid_employee_id(employee_id):
        return _error("Карточка сотрудника недоступна", 404)
    try:
        store = create_store_client()
        if store.backend != "graphdb" or not store.graph_prefix.endswith(":") or store.graph_prefix == ":":
            return _error("Карточки требуют GraphDB и префикс графов сотрудников", 503)
        store.timeout = min(store.timeout, 8.0)
        profile = effective_employees_profile(lambda: store)
        iri = EMPLOYEE_IRI_PREFIX + employee_id
        people = find_employees(store, profile, {"iri": iri})
        if len(people) != 1 or people[0]["iri"] != iri:
            return _error("Карточка сотрудника недоступна", 404)
        releases = ReleaseStore(page="employee-cards", partition=f"{release_scope(store)}:{iri}")
        active = releases.active()
        if not active or not active["ttl"]:
            return _error("Карточка сотрудника недоступна", 404)
        card = json.loads(active["ttl"])
        if card["schema_version"] != 1 or card["employee"]["iri"] != iri:
            return _error("Выпуск карточки недоступен", 503)
        versions = {"card_release": active["id"], "profile_generation": profile.generation}
        if data_request is None:
            blocks = [{key: value for key, value in block.items() if key != "source_id"} for block in card["blocks"]]
            return _response({**versions, "employee": people[0], "label": card["label"], "blocks": blocks})
        if data_request.model_dump() != versions:
            return _error(STALE_CARD, 409)
        as_of = datetime.now(timezone.utc).isoformat()
        blocks = list(_render(card, employee_id, datetime.fromisoformat(as_of)))
        latest_profile = effective_employees_profile(lambda: store)
        if latest_profile.generation != profile.generation:
            return _error(STALE_CARD, 409)
        people = find_employees(store, latest_profile, {"iri": iri})
        if len(people) != 1 or people[0]["iri"] != iri:
            return _error("Карточка сотрудника недоступна", 404)
        if (releases.identifier(releases.active()) != active["id"]
                or effective_employees_profile(lambda: store).generation != profile.generation):
            return _error(STALE_CARD, 409)
        return _response({**versions, "as_of": as_of, "blocks": blocks})
    except (sqlite3.Error, SyntaxError, ParserError, *GRAPH_QUERY_EXCEPTIONS):
        return _error("Не удалось прочитать карточку сотрудника", 503)


@router.get("/api/employee-cards/{employee_id}/schema")
def card_schema(request: Request, employee_id: str):
    return _card_response(request, employee_id)


@router.post("/api/employee-cards/{employee_id}/data")
def card_data(request: Request, employee_id: str, body: CardDataRequest):
    return _card_response(request, employee_id, body)
