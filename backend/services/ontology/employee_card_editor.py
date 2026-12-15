"""Prepare, activate and restore a saved card within its employee scope."""
from functools import partial
import hashlib
import json
import os
import sqlite3

import httpx
from fastapi.responses import JSONResponse

from common.dashboard_releases import BUNDLED, ReleaseConflict, ReleaseStore
from common.employee_card_sources import SECRET_HEADER, SOURCE_DISABLED_MESSAGES, configured_secret
from ontology_admin import OntologyError, checked_ontology_revision, parse_ttl
from services.analytics.dashboard_schema import release_scope
from services.analytics.domain import GRAPH_QUERY_EXCEPTIONS, create_store_client
from services.analytics.employee_directory import find_employees
from services.analytics.employees_profile import effective_employees_profile
from services.ontology.employee_card_schema import (
    FILE_PREFIX, SHA, compile_card, read_identity, validate_contract,
)


def enabled():
    return bool(configured_secret("EMPLOYEE_CARD_INTERNAL_SECRET") and os.environ.get("EMPLOYEE_CARD_AGENT_URL", "").strip())


def _data_scope():
    store = create_store_client()
    if store.backend != "graphdb" or not store.graph_prefix.endswith(":") or store.graph_prefix == ":":
        raise OntologyError(503, "Карточки требуют GraphDB и префикс графов сотрудников")
    return release_scope(store)


def _resolve_employee(identity):
    store = create_store_client()
    profile = effective_employees_profile(lambda: store)
    people = find_employees(store, profile, identity)
    if len(people) != 1:
        message = ("Найдено несколько сотрудников. Уточните имя или укажите канонический IRI"
                   if people else "Сотрудник не найден среди доступных в текущем профиле")
        raise OntologyError(422, message)
    return people[0]


def _describe_source(query_id, employee_id=None):
    url = os.environ["EMPLOYEE_CARD_AGENT_URL"].strip().rstrip("/")
    secret = configured_secret("EMPLOYEE_CARD_INTERNAL_SECRET")
    try:
        response = httpx.post(f"{url}/internal/employee-cards/queries/{query_id}/prepare",
                              json={"employee_id": employee_id} if employee_id else {},
                              headers={SECRET_HEADER: secret}, timeout=3.0, trust_env=False)
        if response.status_code == 404:
            raise OntologyError(422, f"Опубликованный запрос {query_id} не найден в каталоге")
        if response.status_code == 422:
            try:
                error = response.json()
            except ValueError:
                error = {}
            status = error.get("status") if isinstance(error, dict) else None
            messages = {
                "invalid_query": "Текст опубликованного запроса не соответствует формату источника карточки",
                "unsupported_query": "Структура опубликованного запроса не поддерживается источником карточки",
                "scope_denied": "Ограничения сотрудника или графов в запросе не совпадают с областью карточки",
                "invalid_employee_id": "Не удалось определить сотрудника для опубликованного запроса",
                "invalid_period": "Некорректные границы периода опубликованного запроса",
            }
            raise OntologyError(422, messages.get(status, "Опубликованный запрос не допущен для карточки"))
        if response.status_code == 503:
            try:
                error = response.json()
            except ValueError:
                error = {}
            if isinstance(error, dict) and error.get("status") == "disabled":
                reason = error.get("reason")
                message = SOURCE_DISABLED_MESSAGES.get(reason) if isinstance(reason, str) else None
                raise OntologyError(503, message or "Проверка источников карточек отключена. "
                                    "Проверьте настройки секретов и разрешённой проекции в Agent и MCP.")
        response.raise_for_status()
        result = response.json()
        identity = result.get("employee_identity") if isinstance(result, dict) else None
        if employee_id and identity:
            expected_iri = "https://example.org/bitrix24/user/" + employee_id
            if "iri" in identity:
                matched_iri = identity["iri"]
            else:
                matched_iri = _resolve_employee(identity)["iri"]
            if matched_iri != expected_iri:
                raise OntologyError(422, "Сотрудник в опубликованном запросе не совпадает с сотрудником карточки")
        return result
    except OntologyError:
        raise
    except (httpx.HTTPError, ValueError):
        raise OntologyError(503, "Не удалось проверить источник в каталоге опубликованных запросов") from None


def _verified(snapshot):
    try:
        for source in snapshot["sources"]:
            employee_id = snapshot["employee"]["iri"].rsplit("/", 1)[-1] if "employee_id" not in source["parameters"] else None
            prepared = _describe_source(source["id"], employee_id) if employee_id else _describe_source(source["id"])
            contract = {key: value for key, value in source.items() if key not in {"period", "key"}}
            if validate_contract(prepared, source["id"]) != contract:
                raise ReleaseConflict("Версия или контракт запроса изменились. Подготовьте новый выпуск")
    except OntologyError as exc:
        if exc.status == 422:
            raise ReleaseConflict(str(exc)) from exc
        raise


def _key(value, *, bundled=False):
    if bundled and value == BUNDLED:
        return value
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise OntologyError(400, "Недопустимый идентификатор выпуска или ревизии")
    return value


def _view(card):
    return {key: value for key, value in card.items() if key != "identity_key"}


def _handle(action, actor, payload, directory):
    fields = {"preview": set(), "history": set(), "activate": {"preview_id"},
              "rollback": {"target", "expected_release"}}
    if action not in fields:
        raise OntologyError(404, "Операция с карточкой не найдена")
    if set(payload) != fields[action] | {"slug", "source_sha"}:
        raise OntologyError(400, "Недопустимые параметры карточки")
    slug = payload["slug"]
    if not isinstance(slug, str) or not slug.startswith(FILE_PREFIX):
        raise OntologyError(400, "Выберите файл dashboard-employee-…")
    sha = _key(payload["source_sha"])
    with checked_ontology_revision(directory, slug, sha) as text:
        graph = parse_ttl(text, slug)
    card, identity = read_identity(graph)
    scope = _data_scope()
    identity_key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    if "iri" not in identity and action in {"history", "rollback"}:
        source_release = ReleaseStore.card_source(scope, slug)
        if source_release:
            previous = json.loads(source_release["ttl"])
            if previous.get("identity_key") == identity_key:
                identity = {"iri": previous["employee"]["iri"]}
    employee = _resolve_employee(identity)
    partition = f"{scope}:{employee['iri']}"
    releases = ReleaseStore(page="employee-cards", partition=partition)
    if action == "history":
        rows = releases.history()
        active = releases.snapshot(rows[0]["id"]) if rows else None
        return {"employee": employee, "active_release": releases.identifier(active), "history": rows,
                "card": _view(json.loads(active["ttl"])) if active and active["ttl"] else None}
    if action == "preview":
        active = releases.active()
        base = releases.identifier(active)
        snapshot = compile_card(graph, card, employee, _describe_source)
        snapshot["identity_key"] = identity_key
        preview, expires = releases.stage(actor, base, json.dumps(snapshot, ensure_ascii=False), slug, sha,
                                          snapshot["label"], partition)
        return {"preview_id": preview, "expires_at": expires, "active_release": base, "card": _view(snapshot),
                "previous_card": _view(json.loads(active["ttl"])) if active and active["ttl"] else None}
    if action == "activate":
        preview = _key(payload["preview_id"])
        pending = releases.candidate(actor, preview)
        if (pending["slug"], pending["sha"]) != (slug, sha):
            raise ReleaseConflict("Предпросмотр относится к другой ревизии файла")
        if pending.get("activated"):
            return {"release_id": pending["id"]}
        _verified(json.loads(pending["ttl"]))
        release = releases.activate(actor, preview, partition, partial(checked_ontology_revision, directory))
    else:
        target = _key(payload["target"], bundled=True)
        expected = _key(payload["expected_release"], bundled=True)
        if target != BUNDLED:
            previous = releases.snapshot(target)
            if previous is None:
                raise ReleaseConflict("Выпуск недоступен для этого сотрудника")
            if previous["ttl"]:
                _verified(json.loads(previous["ttl"]))
        release = releases.rollback(actor, expected, target, partition, lambda *_: None,
                                    verify_source=partial(checked_ontology_revision, directory, slug, sha))
    return {"release_id": release}


def handle_employee_card(action, actor, payload, directory):
    try:
        return _handle(action, actor, payload, directory)
    except OntologyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=exc.status)
    except ReleaseConflict as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    except sqlite3.Error:
        return JSONResponse({"error": "Хранилище карточек недоступно"}, status_code=503)
    except GRAPH_QUERY_EXCEPTIONS:
        return JSONResponse({"error": "Не удалось проверить карточку в текущей проекции"}, status_code=502)
