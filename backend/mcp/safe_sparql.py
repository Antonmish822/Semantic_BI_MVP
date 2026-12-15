"""Bounded SELECT paths for analytics projections and synthetic repositories.

The projection route builds a fresh query from an allowlist. The explicitly
enabled synthetic route accepts a broader SPARQL SELECT over one repository.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from rdflib import Literal, URIRef
from rdflib.plugins.sparql.algebra import translateQuery
from rdflib.plugins.sparql.parser import parseQuery
from rdflib.plugins.sparql.parserutils import CompValue
from pyparsing import ParseResults

from common.employee_card_sources import EMPLOYEE_IRI_PREFIX, iso_day, valid_employee_id
from .mcp_security import _without_comments

POLICY_VERSION = "synthetic-policy-v1"
DEFAULT_LIMIT = 100
MAX_QUERY_BYTES = 16 * 1024
MAX_UPSTREAM_BYTES = 256 * 1024
MAX_AGENT_BYTES = 64 * 1024
MAX_CONCURRENCY = 2
_slots = threading.BoundedSemaphore(MAX_CONCURRENCY)
SYNTHETIC_MODE = "synthetic_repository"
PRIVATE_MODE = "server_result"
_RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
_B24 = "https://example.org/bitrix24#"
_EMPLOYEE_VARIABLE = "?employee_id"
_EMPLOYEE_MARKER = "{{employee_id}}"
_EMPLOYEE_RELATIONS = {
    _B24 + "Activity": _B24 + "responsible",
    _B24 + "Deal": _B24 + "assignedTo",
    _B24 + "Lead": _B24 + "assignedTo",
}
_PURE_TIME_FUNCTIONS = {
    "http://www.w3.org/2001/XMLSchema#dateTime",
    "http://www.ontotext.com/sparql/functions/asMillis",
}


class SafeQueryError(Exception):
    def __init__(self, status: str):
        self.status = status
        super().__init__(status)


def configured_max_rows() -> int:
    raw = os.environ.get("MCP_SAFE_SPARQL_MAX_ROWS", str(DEFAULT_LIMIT)).strip()
    if not re.fullmatch(r"[0-9]{1,3}", raw) or not 1 <= int(raw) <= DEFAULT_LIMIT:
        raise SafeQueryError("upstream_unavailable")
    return int(raw)


def synthetic_repository_enabled() -> bool:
    return os.environ.get("MCP_SAFE_SPARQL_SYNTHETIC_REPOSITORY") == "1"


def _anonymous_synthetic_enabled() -> bool:
    return (
        synthetic_repository_enabled()
        and os.environ.get("MCP_SAFE_SPARQL_SYNTHETIC_ANONYMOUS") == "1"
    )


def private_chat_required() -> bool:
    # Production may never fall back to the conversation loop carrying tool results.
    return (os.environ.get("GRAPHDB_REPOSITORY") == "bitrix24"
            or os.environ.get("MCP_PRIVATE_SELECT") == "1")


def select_mode() -> str | None:
    if private_chat_required() and os.environ.get("MCP_PRIVATE_SELECT") == "1":
        if (os.environ.get("MCP_ENABLE_SAFE_SPARQL") == "1"
                and os.environ.get("GRAPHDB_REPOSITORY") == os.environ.get("MCP_SAFE_SPARQL_REPOSITORY") == "bitrix24"
                and os.environ.get("MCP_SAFE_SPARQL_URL") == "http://graphdb:7200"
                and os.environ.get("MCP_SAFE_SPARQL_USERNAME") == "semantic_bi_agent_reader"
                and os.environ.get("MCP_SAFE_SPARQL_PASSWORD")
                and os.environ.get("MCP_AUTH_TOKEN")
                and not synthetic_repository_enabled()
                and os.environ.get("MCP_SAFE_SPARQL_SYNTHETIC_ANONYMOUS", "0") == "0"):
            return PRIVATE_MODE
        return None
    if synthetic_repository_enabled():
        if (os.environ.get("MCP_ENABLE_SAFE_SPARQL") == "1"
                and all(os.environ.get(key, "").strip() for key in (
                    "MCP_AUTH_TOKEN", "MCP_SAFE_SPARQL_URL", "MCP_SAFE_SPARQL_REPOSITORY",
                ))
                and (_anonymous_synthetic_enabled() or all(os.environ.get(key, "").strip() for key in (
                    "MCP_SAFE_SPARQL_USERNAME", "MCP_SAFE_SPARQL_PASSWORD",
                )))):
            return SYNTHETIC_MODE
        return None
    return "projection" if policy_from_env() is not None else None


def _sparql_nodes(root):
    stack = [(root, 0)]
    remaining = 12_000
    while stack:
        node, depth = stack.pop()
        remaining -= 1
        if remaining < 0 or depth > 96:
            raise SafeQueryError("unsupported_query")
        yield node
        if isinstance(node, (dict, CompValue)):
            children = node.values()
        elif isinstance(node, (list, tuple, ParseResults, set)):
            children = node
        else:
            continue
        stack.extend((child, depth + 1) for child in children)


def build_synthetic_select(query: str, *, named_template: bool = False) -> tuple[str, int]:
    if not 0 < len(query.encode("utf-8")) <= MAX_QUERY_BYTES:
        raise SafeQueryError("invalid_query")
    max_rows = DEFAULT_LIMIT if named_template else configured_max_rows()
    try:
        parsed = parseQuery(query)
        root = parsed[1]
        if root.name != "SelectQuery":
            raise SafeQueryError("unsupported_query")
        for node in _sparql_nodes(parsed):
            if isinstance(node, CompValue):
                if node.name in {"ServiceGraphPattern", "DatasetClause"}:
                    raise SafeQueryError("unsupported_query")
        # Check resolved names too, including IRIs supplied through PREFIX or BASE.
        algebra = translateQuery(parsed).algebra
        for node in _sparql_nodes(algebra):
            if isinstance(node, CompValue) and node.name == "Function" and str(node["iri"]) not in _PURE_TIME_FUNCTIONS:
                raise SafeQueryError("unsupported_query")
            if isinstance(node, URIRef):
                host = urllib.parse.urlsplit(str(node)).hostname
                if str(node) not in _PURE_TIME_FUNCTIONS and host and any(host == domain or host.endswith("." + domain) for domain in (
                    "ontotext.com", "rdf4j.org", "openrdf.org",
                )):
                    raise SafeQueryError("unsupported_query")
        modifiers = root.get("limitoffset") if "limitoffset" in root else {}
        if "offset" in modifiers:
            raise SafeQueryError("unsupported_query")
        if "limit" in modifiers:
            limit = int(modifiers["limit"])
            if limit <= max_rows:
                return query, limit
            if named_template or "valuesClause" in root:
                raise SafeQueryError("unsupported_query")
            # Only replace the terminal outer LIMIT established by the parser.
            terminal = re.search(r"\bLIMIT\s+([0-9]+)\s*\Z", _without_comments(query), re.IGNORECASE)
            if terminal is None or int(terminal[1]) != limit:
                raise SafeQueryError("unsupported_query")
            start, end = terminal.span(1)
            return f"{query[:start]}{max_rows + 1}{query[end:]}", max_rows
        if "valuesClause" in root:
            raise SafeQueryError("unsupported_query")
        return f"{query}\nLIMIT {max_rows + 1}", max_rows
    except SafeQueryError:
        raise
    except (ValueError, TypeError, RecursionError, KeyError) as exc:
        raise SafeQueryError("invalid_query") from exc
    except Exception as exc:
        raise SafeQueryError("invalid_query") from exc


def validate_row_result(payload: dict[str, Any], *, expected_mode: str) -> dict[str, Any]:
    if set(payload) != {"status", "mode", "bindings", "truncated", "effective_limit"}:
        raise SafeQueryError("upstream_unavailable")
    rows, limit = payload["bindings"], payload["effective_limit"]
    if (payload["status"] != "ok" or payload["mode"] != expected_mode
            or type(limit) is not int or not 0 <= limit <= DEFAULT_LIMIT
            or type(payload["truncated"]) is not bool
            or not isinstance(rows, list) or len(rows) > limit):
        raise SafeQueryError("upstream_unavailable")
    for row in rows:
        if not isinstance(row, dict) or len(row) > 32:
            raise SafeQueryError("upstream_unavailable")
        for column, term in row.items():
            if not isinstance(column, str) or not 0 < len(column.encode()) <= 128:
                raise SafeQueryError("upstream_unavailable")
            if not isinstance(term, dict) or not {"type", "value"} <= term.keys() <= {
                "type", "value", "datatype", "xml:lang",
            }:
                raise SafeQueryError("upstream_unavailable")
            if any(not isinstance(value, str) or len(value.encode()) > 4096 for value in term.values()):
                raise SafeQueryError("response_too_large")
            if term["type"] not in {"uri", "bnode", "literal", "typed-literal"}:
                raise SafeQueryError("upstream_unavailable")
    text = json.dumps(payload, ensure_ascii=False)
    envelope = {"content": [{"type": "text", "text": text}]}
    if len(json.dumps(envelope, ensure_ascii=False).encode()) > MAX_AGENT_BYTES:
        raise SafeQueryError("response_too_large")
    return payload


def validate_synthetic_result(payload: dict[str, Any]) -> dict[str, Any]:
    return validate_row_result(payload, expected_mode=SYNTHETIC_MODE)


def execute_synthetic(query: str, *, request_id: str, named_template: bool = False) -> dict[str, Any]:
    return _execute_rows(query, SYNTHETIC_MODE, request_id, named_template)


def execute_private_select(query: str, *, request_id: str) -> dict[str, Any]:
    if select_mode() != PRIVATE_MODE:
        raise SafeQueryError("disabled")
    return _execute_rows(query, PRIVATE_MODE, request_id, False)


def _execute_rows(query: str, mode: str, request_id: str, named_template: bool) -> dict[str, Any]:
    from common.runtime import profile_event

    started = time.monotonic()
    outcome, size, count = "upstream_unavailable", 0, 0
    if not _slots.acquire(blocking=False):
        raise SafeQueryError("rate_limited")
    try:
        generated, limit = build_synthetic_select(query, named_template=named_template)
        rows, size = _transport(
            generated, deadline=started + 8.0, anonymous=mode == SYNTHETIC_MODE and _anonymous_synthetic_enabled(),
        )
        if len(rows) > limit + 1 or generated == query and len(rows) > limit:
            raise SafeQueryError("upstream_unavailable")
        result = validate_row_result({
            "status": "ok", "mode": mode, "bindings": rows[:limit],
            "truncated": len(rows) > limit, "effective_limit": limit,
        }, expected_mode=mode)
        outcome, count = "ok", len(result["bindings"])
        return result
    except SafeQueryError as exc:
        outcome = exc.status
        raise
    finally:
        _slots.release()
        profile_event("safe_sparql", started, request_id=request_id, policy_version=mode,
                      outcome=outcome, rows=count, upstream_bytes=size)


@dataclass(frozen=True)
class ProjectionPolicy:
    version: str
    graph_uri: str
    classes: frozenset[str]
    predicates: frozenset[str]
    property_rules: tuple[tuple[str, str, str, str | None], ...]
    measures: frozenset[str] = frozenset({"COUNT_DISTINCT"})
    dimensions: frozenset[str] = frozenset()
    dimension_values: dict[str, frozenset[str]] | None = None
    min_group_size: int = 10
    max_rows: int = 100
    snapshot_id: str = ""
    generated_at: str = ""
    entailment: str = "none"
    date_dimensions: frozenset[str] = frozenset()
    employee_detail_columns: frozenset[str] = frozenset()
    employee_detail_graph_prefix: str = ""
    employee_repository: bool = False
    repository_id: str = ""


def policy_from_env() -> ProjectionPolicy | None:
    """Return None unless a complete, explicitly provisioned policy is present."""
    if os.environ.get("MCP_ENABLE_SAFE_SPARQL", "0").lower() not in {"1", "true", "yes"}:
        return None
    if not os.environ.get("MCP_AUTH_TOKEN", "").strip():
        return None
    raw = os.environ.get("MCP_SAFE_SPARQL_POLICY_JSON", "")
    try:
        cfg = json.loads(raw)
        graph = cfg["graph_uri"]
        classes = cfg["classes"]
        predicates = cfg["predicates"]
        rules = cfg["property_rules"]
        valid_uri = lambda value: isinstance(value, str) and bool(re.fullmatch(r"(?:urn:[^<>\s]+|https?://[^<>\s]+)", value))
        if not valid_uri(graph):
            return None
        if (not isinstance(classes, list) or not 1 <= len(classes) <= 100
                or not isinstance(predicates, list) or not 1 <= len(predicates) <= 200
                or not isinstance(rules, list) or not 1 <= len(rules) <= 200):
            return None
        if any(not valid_uri(x) for x in [*classes, *predicates]):
            return None
        parsed_rules = []
        for rule in rules:
            if not isinstance(rule, dict):
                return None
            domain, predicate, range_kind = rule.get("domain"), rule.get("predicate"), rule.get("range_kind")
            range_class = rule.get("range_class")
            if not valid_uri(domain) or not valid_uri(predicate) or domain not in classes or predicate not in predicates:
                return None
            if range_kind not in {"literal", "entity"}:
                return None
            if range_kind == "entity" and (not valid_uri(range_class) or range_class not in classes):
                return None
            if range_kind == "literal" and range_class is not None:
                return None
            parsed_rules.append((domain, predicate, range_kind, range_class))
        snapshot_id = cfg.get("snapshot_id")
        version = cfg.get("version")
        generated_at = cfg.get("generated_at")
        entailment = cfg.get("entailment")
        if not isinstance(snapshot_id, str) or not snapshot_id or not isinstance(version, str) or not version or not isinstance(generated_at, str):
            return None
        if entailment != "none":
            return None
        stamped = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
        age_seconds = (datetime.now(timezone.utc) - stamped.astimezone(timezone.utc)).total_seconds()
        if stamped.tzinfo is None or age_seconds < -300 or age_seconds > min(86400, max(60, int(cfg.get("max_age_seconds", 86400)))):
            return None
        dimensions = cfg.get("dimensions", [])
        dimension_values = cfg.get("dimension_values", {})
        if not isinstance(dimensions, list) or not isinstance(dimension_values, dict):
            return None
        if set(dimensions) != set(dimension_values) or len(dimensions) > 10:
            return None
        for key, values in dimension_values.items():
            if not re.fullmatch(r"\?[A-Za-z_]\w*", str(key)) or not isinstance(values, list) or not 1 <= len(values) <= 32:
                return None
            if any(not isinstance(value, str) or not value or len(value.encode("utf-8")) > 64 for value in values):
                return None
        dates = cfg.get("date_dimensions", [])
        if (not isinstance(dates, list) or not set(dates) <= set(dimensions)
                or any(not iso_day(value) for key in dates for value in dimension_values[key])):
            return None
        detail_columns = cfg.get("employee_detail_columns", [])
        if (not isinstance(detail_columns, list) or not set(detail_columns) <=
                {"activity", "activityDate", "subject", "lead", "leadTitle"} or len(detail_columns) != len(set(detail_columns))):
            return None
        detail_prefix = cfg.get("employee_detail_graph_prefix", "")
        if not isinstance(detail_prefix, str) or detail_prefix and (not valid_uri(detail_prefix) or len(detail_prefix) < 12
                              or len(detail_prefix) > 256 or not detail_prefix.endswith(":")):
            return None
        return ProjectionPolicy(
            version=version,
            graph_uri=graph, classes=frozenset(classes), predicates=frozenset(predicates),
            property_rules=tuple(parsed_rules),
            dimensions=frozenset(dimensions),
            dimension_values={str(k): frozenset(str(v) for v in values)
                              for k, values in cfg.get("dimension_values", {}).items()},
            min_group_size=max(10, int(cfg.get("min_group_size", 10))),
            max_rows=max(1, min(100, int(cfg.get("max_rows", 100)))),
            snapshot_id=snapshot_id, generated_at=generated_at,
            entailment=entailment,
            date_dimensions=frozenset(dates),
            employee_detail_columns=frozenset(detail_columns),
            employee_detail_graph_prefix=detail_prefix,
        )
    except (ValueError, TypeError, KeyError, OverflowError):
        return None


_QUERY = re.compile(
    r"\A\s*(?P<prefix>(?:PREFIX\s+[A-Za-z][\w-]*:\s*<[^<>\s]+>\s*)*)"
    r"SELECT\s*\(\s*COUNT\s*\(\s*DISTINCT\s+(?P<count>\?[A-Za-z_]\w*)\s*\)\s+AS\s+(?P<alias>\?[A-Za-z_]\w*)\s*\)\s*"
    r"WHERE\s*\{(?P<body>[^{}]*)\}\s*(?:GROUP\s+BY\s+(?P<group>\?[A-Za-z_]\w*))?\s*(?:LIMIT\s+(?P<limit>\d+))?\s*\Z",
    re.IGNORECASE | re.DOTALL,
)
_TRIPLE = re.compile(r"\s*(\?[A-Za-z_]\w*)\s+(a|<[^<>\s]+>|[A-Za-z][\w-]*:[\w.-]+)\s+(\?[A-Za-z_]\w*|<[^<>\s]+>|[A-Za-z][\w-]*:[\w.-]+)\s*\.\s*", re.IGNORECASE)


def _expand(token: str, prefixes: dict[str, str]) -> str:
    if token.lower() == "a":
        return _RDF_TYPE
    if token.startswith("<") and token.endswith(">"):
        return token[1:-1]
    prefix, local = token.split(":", 1)
    if prefix not in prefixes:
        raise SafeQueryError("unsupported_query")
    return prefixes[prefix] + local


@dataclass(frozen=True)
class _ProjectionQuery:
    sparql: str
    limit: int
    alias: str
    group: str | None


def _bind_employee(triples: list[tuple[str, str, str]], count: str, alias: str, group: str | None) -> None:
    counted_classes = {o for s, p, o in triples if s == count and p == _RDF_TYPE}
    relation = _EMPLOYEE_RELATIONS.get(next(iter(counted_classes))) if len(counted_classes) == 1 else None
    link = (count, relation, _EMPLOYEE_VARIABLE)
    user_type = (_EMPLOYEE_VARIABLE, _RDF_TYPE, _B24 + "User")
    employee_triples = [triple for triple in triples if _EMPLOYEE_VARIABLE in triple]
    if (relation is None or _EMPLOYEE_VARIABLE in {count, alias, group} or group == "?count"
            or link not in employee_triples or any(triple not in {link, user_type} for triple in employee_triples)):
        raise SafeQueryError("scope_denied")
    if user_type not in triples:
        triples.append(user_type)


def _compile(query: str, policy: ProjectionPolicy, *, employee_id: str | None = None) -> _ProjectionQuery:
    if not isinstance(query, str) or len(query.encode("utf-8")) > MAX_QUERY_BYTES:
        raise SafeQueryError("invalid_query")
    if employee_id is not None:
        if not valid_employee_id(employee_id):
            raise SafeQueryError("invalid_employee_id")
        query = _without_comments(query)
        if query.count(_EMPLOYEE_MARKER) != 1 or re.search(r"[?$]employee_id\b", query, re.IGNORECASE):
            raise SafeQueryError("invalid_employee_template")
        query = query.replace(_EMPLOYEE_MARKER, _EMPLOYEE_VARIABLE)
    try:
        parseQuery(query)  # Full syntax parse before any transport is possible.
    except Exception as exc:
        raise SafeQueryError("invalid_query") from exc
    match = _QUERY.fullmatch(query)
    if not match:
        raise SafeQueryError("unsupported_query")
    prefixes = {p: iri for p, iri in re.findall(r"PREFIX\s+([A-Za-z][\w-]*):\s*<([^<>\s]+)>", match["prefix"], re.I)}
    triples = []
    remainder = match["body"]
    while remainder.strip():
        triple = _TRIPLE.match(remainder)
        if not triple:
            raise SafeQueryError("unsupported_query")
        s, p, o = triple.groups()
        if not s.startswith("?"):
            raise SafeQueryError("unsupported_query")
        predicate = _expand(p, prefixes)
        if predicate not in policy.predicates and predicate != _RDF_TYPE:
            raise SafeQueryError("scope_denied")
        obj = o if o.startswith("?") else _expand(o, prefixes)
        if predicate.endswith("#type") and obj not in policy.classes:
            raise SafeQueryError("scope_denied")
        triples.append((s, predicate, obj))
        remainder = remainder[triple.end():]
        if len(triples) > 12:
            raise SafeQueryError("unsupported_query")
    count_var, alias, group = match["count"], match["alias"], match["group"]
    if employee_id is not None:
        _bind_employee(triples, count_var, alias, group)
    variables = {x for triple in triples for x in (triple[0], triple[2]) if x.startswith("?")}
    type_map: dict[str, set[str]] = {}
    for subject, predicate, obj in triples:
        if predicate == _RDF_TYPE:
            if obj not in policy.classes:
                raise SafeQueryError("scope_denied")
            type_map.setdefault(subject, set()).add(obj)
    typed_entities = set(type_map)
    if count_var not in typed_entities:
        raise SafeQueryError("scope_denied")
    if employee_id is not None and group in typed_entities:
        raise SafeQueryError("scope_denied")
    for subject, predicate, obj in triples:
        if predicate == _RDF_TYPE:
            continue
        if not obj.startswith("?"):
            raise SafeQueryError("unsupported_query")
        object_classes = type_map.get(obj, set())
        range_kind = "entity" if object_classes else "literal"
        matching = any(
            domain in type_map.get(subject, set()) and allowed_predicate == predicate
            and allowed_kind == range_kind and (range_kind == "literal" or range_class in object_classes)
            for domain, allowed_predicate, allowed_kind, range_class in policy.property_rules
        )
        if not matching:
            raise SafeQueryError("scope_denied")
    connected = {count_var}
    changed = True
    while changed:
        changed = False
        for s, _, o in triples:
            edge_vars = {term for term in (s, o) if term.startswith("?")}
            if connected.intersection(edge_vars) and not edge_vars.issubset(connected):
                connected.update(edge_vars)
                changed = True
    if variables - connected:
        raise SafeQueryError("unsupported_query")
    if count_var not in variables or alias == count_var or (group and (group not in variables or group == alias or group not in policy.dimensions)):
        raise SafeQueryError("scope_denied")
    limit = min(int(match["limit"] or policy.max_rows), policy.max_rows, configured_max_rows())
    if limit < 1:
        raise SafeQueryError("invalid_query")
    # Fixed graph and RDF terms come only from the server policy or validated AST.
    parts = []
    if policy.employee_repository and any(v.startswith("?__card_") for v in variables):
        raise SafeQueryError("unsupported_query")
    for i, (s, p, o) in enumerate(triples):
        if policy.employee_repository and p == _RDF_TYPE:
            continue
        triple = f"{s} <{p}> {(' <' + o + '>') if not o.startswith('?') else o} ."
        if policy.employee_repository:
            subject_classes = type_map.get(s, set())
            if len(subject_classes) != 1:
                raise SafeQueryError("scope_denied")
            entity_kind = next(iter(subject_classes)).removeprefix(_B24).lower()
            prefix = policy.employee_detail_graph_prefix + entity_kind + ":"
            graph = f"?__card_graph{i}"
            triple = (f"GRAPH {graph} {{ {triple} }} FILTER(STRSTARTS(STR({graph}), "
                      f"{Literal(prefix).n3()}))")
        parts.append(triple)
    pattern = " ".join(parts)
    if employee_id is not None:
        pattern += f" VALUES {_EMPLOYEE_VARIABLE} {{ <{EMPLOYEE_IRI_PREFIX}{employee_id}> }}"
    group_clause = f" GROUP BY {group}" if group else ""
    order_clause = f" ORDER BY {group}" if group else ""
    dataset = "FROM <http://www.ontotext.com/disable-sameAs>" if policy.employee_repository else f"FROM <{policy.graph_uri}>"
    generated = (f"SELECT {group + ' ' if group else ''}(COUNT(DISTINCT {count_var}) AS {alias}) "
                 f"{dataset} WHERE {{ {pattern} }}{group_clause}{order_clause} LIMIT {limit + 1}")
    return _ProjectionQuery(generated, limit, alias[1:], group)


def validate_and_build(query: str, policy: ProjectionPolicy) -> tuple[str, int]:
    compiled = _compile(query, policy)
    return compiled.sparql, compiled.limit


def employee_projection_id(policy: ProjectionPolicy) -> str:
    if policy.employee_repository:
        return policy.repository_id
    scope = (os.environ.get("MCP_SAFE_SPARQL_URL", "").rstrip("/"),
             os.environ.get("MCP_SAFE_SPARQL_REPOSITORY", ""), policy.graph_uri)
    if policy.employee_detail_graph_prefix:
        scope += ("entity-graphs", policy.employee_detail_graph_prefix)
    return hashlib.sha256(json.dumps(scope).encode()).hexdigest()


def _employee_columns(compiled, policy):
    columns = {"count": "integer"}
    if compiled.group:
        columns[compiled.group[1:]] = "date" if compiled.group in policy.date_dimensions else "string"
    return columns


def describe_employee_source(query: str, policy: ProjectionPolicy) -> dict[str, Any]:
    # Compile with a valid placeholder ID to check the contract without reading data.
    compiled = _compile(query, policy, employee_id="1")
    columns = _employee_columns(compiled, policy)
    return {"status": "ok", "parameters": {"employee_id": "employee_id"}, "columns": columns,
            "effective_limit": compiled.limit, "projection_id": employee_projection_id(policy)}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _transport(
    query: str, *, deadline: float | None = None, anonymous: bool = False, explicit_only: bool = False,
    store_config=None,
) -> tuple[list[dict[str, Any]], int]:
    """Read a bounded response from the configured GraphDB repository."""
    base = os.environ.get("MCP_SAFE_SPARQL_URL", "").rstrip("/")
    repo = os.environ.get("MCP_SAFE_SPARQL_REPOSITORY", "")
    if store_config is not None:
        base, repo = store_config.base_url, store_config.repository
    if not base or not repo or "/" in repo or "?" in repo or "#" in repo:
        raise SafeQueryError("upstream_unavailable")
    url = f"{base}/repositories/{urllib.parse.quote(repo, safe='')}"
    params = {"query": query}
    if explicit_only:
        params["infer"] = "false"
    body = urllib.parse.urlencode(params).encode()
    headers = {"Accept": "application/sparql-results+json", "Accept-Encoding": "identity",
               "Content-Type": "application/x-www-form-urlencoded; charset=utf-8"}
    user, password = os.environ.get("MCP_SAFE_SPARQL_USERNAME", ""), os.environ.get("MCP_SAFE_SPARQL_PASSWORD", "")
    if store_config is not None:
        user, password = store_config.username, store_config.password
        anonymous = not user
    if not anonymous and (not user or not password) and store_config is None:
        raise SafeQueryError("upstream_unavailable")
    parsed_url = urllib.parse.urlsplit(base)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc or parsed_url.username or parsed_url.password or parsed_url.query or parsed_url.fragment:
        raise SafeQueryError("upstream_unavailable")
    if not anonymous:
        import base64
        headers["Authorization"] = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirect)
    timeout = min(5.0, max(0.1, float(os.environ.get("MCP_SAFE_SPARQL_DB_TIMEOUT", "5"))))
    if deadline is not None:
        timeout = min(timeout, max(0.1, deadline - time.monotonic()))
    try:
        with opener.open(request, timeout=timeout) as response:
            if "json" not in response.headers.get("Content-Type", "").lower():
                raise SafeQueryError("upstream_unavailable")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise SafeQueryError("upstream_unavailable")
            raw_parts, total = [], 0
            deadline = min(deadline or float("inf"), time.monotonic() + min(8.0, max(0.1, float(os.environ.get("MCP_SAFE_SPARQL_APP_TIMEOUT", "8")))))
            sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SafeQueryError("timeout")
                if sock is not None and sock.fileno() >= 0:
                    sock.settimeout(remaining)
                chunk = response.read1(min(8192, MAX_UPSTREAM_BYTES + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UPSTREAM_BYTES:
                    raise SafeQueryError("response_too_large")
                raw_parts.append(chunk)
            raw = b"".join(raw_parts)
            payload = json.loads(raw)
        rows = payload["results"]["bindings"]
        if not isinstance(rows, list):
            raise ValueError
        return rows, len(raw)
    except SafeQueryError:
        raise
    except urllib.error.HTTPError:
        raise SafeQueryError("upstream_unavailable")
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise SafeQueryError("timeout")
        raise SafeQueryError("upstream_unavailable")
    except (TimeoutError, socket.timeout):
        raise SafeQueryError("timeout")
    except OSError:
        raise SafeQueryError("upstream_unavailable")
    except Exception as exc:
        raise SafeQueryError("upstream_unavailable") from exc


def execute(
    query: str, policy: ProjectionPolicy | None, transport=None, *, request_id: str = "",
    employee_id: str | None = None,
) -> dict[str, Any]:
    if policy is None:
        raise SafeQueryError("disabled")
    request_id = request_id or uuid.uuid4().hex
    started = time.monotonic()
    try:
        compiled = _compile(query, policy, employee_id=employee_id)
    except SafeQueryError as exc:
        from common.runtime import profile_event
        profile_event("safe_sparql", started, request_id=request_id, policy_version=policy.version,
                      outcome=exc.status, rows=0, upstream_bytes=0)
        raise
    generated, limit, alias, group = compiled.sparql, compiled.limit, compiled.alias, compiled.group
    if not _slots.acquire(blocking=False):
        from common.runtime import profile_event
        profile_event("safe_sparql", started, request_id=request_id, policy_version=policy.version,
                      outcome="rate_limited", rows=0, upstream_bytes=0)
        raise SafeQueryError("rate_limited")
    try:
        if time.monotonic() - started > 8:
            raise SafeQueryError("timeout")
        try:
            if transport is None:
                rows, upstream_bytes = _transport(generated, deadline=started + 8.0)
            else:
                rows, upstream_bytes = transport(generated)
        except SafeQueryError as exc:
            from common.runtime import profile_event
            profile_event("safe_sparql", started, request_id=request_id, policy_version=policy.version,
                          outcome=exc.status, rows=0, upstream_bytes=0)
            raise
        truncated = len(rows) > limit
        visible = rows[:limit]
        if len(rows) > limit + 1:
            raise SafeQueryError("upstream_unavailable")
        output = []
        for row in visible:
            expected = {alias} | ({group.lstrip("?")} if group else set())
            if not isinstance(row, dict) or set(row) != expected:
                raise SafeQueryError("upstream_unavailable")
            count_binding = row.get(alias)
            if (not isinstance(count_binding, dict) or count_binding.get("type") != "literal"
                    or count_binding.get("datatype") not in {None, "http://www.w3.org/2001/XMLSchema#integer",
                                                               "http://www.w3.org/2001/XMLSchema#nonNegativeInteger"}
                    or not str(count_binding.get("value", "")).isdigit()):
                raise SafeQueryError("upstream_unavailable")
            count = int(count_binding["value"])
            if count >= policy.min_group_size:
                item = {"count": count}
                if group:
                    dim_key = group
                    dim = row[group.lstrip("?")]
                    datatype = dim.get("datatype") if isinstance(dim, dict) else None
                    is_date = employee_id is not None and group in policy.date_dimensions
                    allowed_datatypes = {None, "http://www.w3.org/2001/XMLSchema#string"}
                    if is_date:
                        allowed_datatypes.add("http://www.w3.org/2001/XMLSchema#date")
                    value = dim.get("value") if (isinstance(dim, dict) and dim.get("type") == "literal"
                                                   and not dim.get("xml:lang")
                                                   and datatype in allowed_datatypes) else None
                    allowed = (policy.dimension_values or {}).get(dim_key, frozenset())
                    if (not isinstance(value, str) or len(value.encode("utf-8")) > 64 or (not policy.employee_repository and value not in allowed)
                            or (is_date and not iso_day(value))):
                        raise SafeQueryError("scope_denied")
                    item[dim_key.lstrip("?")] = value
                output.append(item)
        result = {"status": "ok", "bindings": output, "truncated": truncated, "effective_limit": limit,
                  "snapshot_id": policy.snapshot_id, "entailment": policy.entailment}
        if employee_id is not None:
            result["projection_id"] = employee_projection_id(policy)
            result["columns"] = _employee_columns(compiled, policy)
        if len(json.dumps(result, separators=(",", ":")).encode()) > MAX_AGENT_BYTES:
            from common.runtime import profile_event
            profile_event("safe_sparql", started, request_id=request_id, policy_version=policy.version,
                          outcome="response_too_large", rows=0, upstream_bytes=upstream_bytes)
            raise SafeQueryError("response_too_large")
        # Audit is metadata only; neither source nor generated SPARQL or bindings are logged.
        from common.runtime import profile_event
        profile_event("safe_sparql", started, request_id=request_id, policy_version=policy.version,
                      outcome="ok", rows=len(output), upstream_bytes=upstream_bytes)
        return result
    except SafeQueryError:
        raise
    except Exception:
        from common.runtime import profile_event
        profile_event("safe_sparql", started, request_id=request_id, policy_version=policy.version,
                      outcome="upstream_unavailable", rows=0, upstream_bytes=0)
        raise SafeQueryError("upstream_unavailable") from None
    finally:
        _slots.release()
