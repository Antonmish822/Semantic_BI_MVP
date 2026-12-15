"""Private service contract for published employee-card sources."""
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
import re


SOURCE_METHODS = {
    "prepare": "employee_cards/prepare",
    "execute": "employee_cards/execute",
}
SECRET_HEADER = "X-Employee-Card-Secret"
VIEW_SECRET_HEADER = "X-Employee-Card-View-Secret"
CARD_NAMESPACE = "urn:crm-pulse:employee-card:"
CARD_FILE_PREFIX = "dashboard-employee-"
EMPLOYEE_IRI_PREFIX = "https://example.org/bitrix24/user/"


def repository_projection_id(config):
    """Same canonical connection identity in MCP and Analytics, without credentials."""
    scope = (config.backend, config.query_url, config.graph_prefix)
    return hashlib.sha256(json.dumps(scope).encode()).hexdigest()


def period_datetime(value):
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError("Укажите дату и время с часовым поясом")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("Укажите часовой пояс периода")
    return parsed.astimezone(timezone.utc)


def period_parameters(period, as_of):
    if period.get("kind") == "relative":
        days = period.get("days")
        if type(days) is not int or not 1 <= days <= 365000:
            raise ValueError("Укажите положительное число дней")
        end = as_of
        start = end - timedelta(days=days)
    elif period.get("kind") == "absolute":
        start, end = period_datetime(period.get("start")), period_datetime(period.get("end"))
    else:
        raise ValueError("Укажите относительный или точный период")
    if start >= end:
        raise ValueError("Начало периода должно предшествовать концу")
    return {"date_from": start.isoformat(), "date_to": end.isoformat()}


SOURCE_DISABLED_MESSAGES = {
    "repository_configuration_invalid": (
        "Не настроено RDF-подключение карточек. Проверьте RDF_BACKEND, RDF_URL, "
        "GRAPHDB_REPOSITORY и GRAPH_PREFIX."),
    "synthetic_mode_enabled": (
        "Проверка источников карточек отключена в synthetic mode. "
        "Задайте MCP_SAFE_SPARQL_SYNTHETIC_REPOSITORY=0 и настройте разрешённую проекцию "
        "через MCP_SAFE_SPARQL_POLICY_JSON и read-only учётные данные."),
    "projection_policy_invalid": (
        "Проверка источников карточек отключена: MCP_SAFE_SPARQL_POLICY_JSON не задана, "
        "некорректна или устарела. Проверьте также MCP_ENABLE_SAFE_SPARQL и MCP_AUTH_TOKEN."),
    "card_secrets_invalid": (
        "Проверка источников карточек отключена: настройте разные EMPLOYEE_CARD_INTERNAL_SECRET "
        "и EMPLOYEE_CARD_MCP_SECRET длиной 32–256 символов из букв ASCII, цифр и ._~- ."),
}


def configured_secret(env_name: str) -> str:
    secret = os.environ.get(env_name, "").strip()
    return secret if re.fullmatch(r"[A-Za-z0-9._~-]{32,256}", secret) else ""


def valid_employee_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value) is not None


def valid_fingerprint(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def iso_day(value: object) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True
