"""Checked first-reaction scalar source with runtime UTC period parameters."""
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
import re
import time

from rdflib import Literal, URIRef, Variable, XSD
from rdflib.plugins.sparql.algebra import translateQuery
from rdflib.plugins.sparql.parser import parseQuery
from rdflib.plugins.sparql.parserutils import CompValue

from common.employee_card_sources import EMPLOYEE_IRI_PREFIX, valid_employee_id
from . import safe_sparql as safe
from .employee_card_context import source_context


COLUMNS = {"response_minutes": "number", "sample_size": "integer", "cohort_size": "integer", "unanswered_count": "integer"}
PARAMETERS = {"date_from": "dateTime", "date_to": "dateTime"}
TEMPLATE = Path(__file__).parents[1] / "resources/employee-lead-response.rq"
CALCULATION = "lead-first-binding-response-v1"


def is_response_query(query):
    return bool(re.search(r"\bAVG\s*\(", safe._without_comments(query), re.I))


def utc_date(value):
    try:
        if not isinstance(value, str) or len(value) > 64:
            raise ValueError
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.utcoffset() is None:
            raise ValueError
        return date.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise safe.SafeQueryError("invalid_period") from None


def _render_dates(query, parameters):
    if not isinstance(parameters, dict) or set(parameters) != set(PARAMETERS):
        raise safe.SafeQueryError("invalid_period")
    start, end = (utc_date(parameters[key]) for key in PARAMETERS)
    if start >= end:
        raise safe.SafeQueryError("invalid_period")
    return query.replace("{{date_from}}", Literal(start.isoformat()).n3()).replace("{{date_to}}", Literal(end.isoformat()).n3())


def _template(prefix, identity, *, employee_id=None, as_of=None):
    query = TEMPLATE.read_text(encoding="utf-8")
    selector = ""
    if "last_name" in identity:
        selector = f"GRAPH ?employee_graph {{ ?employee b24:lastName {Literal(identity['last_name']).n3()} . "
        if "first_name" in identity:
            selector += f"?employee b24:firstName {Literal(identity['first_name']).n3()} . "
        selector += "} FILTER(STRSTARTS(STR(?employee_graph), " + Literal(prefix + "user:").n3() + "))"
    if "iri" in identity:
        selector += f" VALUES ?employee {{ {URIRef(identity['iri']).n3()} }}"
    if employee_id and "iri" not in identity:
        selector += f" VALUES ?employee {{ <{EMPLOYEE_IRI_PREFIX}{employee_id}> }}"
    query = (query.replace("__EMPLOYEE_SELECTOR__", selector)
             .replace("__LEAD_PREFIX__", Literal(prefix + "lead:").n3())
             .replace("__ACTIVITY_PREFIX__", Literal(prefix + "activity:").n3()))
    if as_of is not None:
        query = query.replace("NOW()", Literal(as_of).n3())
    return query


def _algebra(query):
    try:
        root = translateQuery(parseQuery(query)).algebra
        list(safe._sparql_nodes(root))
        if root.name != "SelectQuery" or root["datasetClause"]:
            raise ValueError
        if root["p"].name == "Slice":
            if root["p"]["start"] != 0 or root["p"]["length"] != 1:
                raise ValueError
            root["p"] = root["p"]["p"]
        return root
    except Exception as exc:
        raise safe.SafeQueryError("unsupported_query") from exc


def _key(node):
    if isinstance(node, CompValue):
        relative = _relative_window(node)
        if relative is not None:
            return _key(relative[0])
        if _period_values(node):
            return ("card-period-inputs",)
        if node.name == "Join":
            def joins(part):
                if isinstance(part, CompValue) and part.name == "Join":
                    return joins(part["p1"]) + joins(part["p2"])
                return [_key(part)]
            parts = [part for part in joins(node) if part != ("card-period-inputs",)]
            return parts[0] if len(parts) == 1 else ("Join", sorted(parts, key=repr))
        pairs = []
        for key, value in node.items():
            if key.startswith("_") or key == "lazy":
                continue
            item = _key(value)
            if node.name == "BGP" and key == "triples":
                item.sort(key=repr)
            pairs.append((key, item))
        return (node.name, sorted(pairs))
    if isinstance(node, dict):
        return sorted((_key(k), _key(v)) for k, v in node.items())
    if isinstance(node, (list, tuple, set)):
        return [_key(value) for value in node]
    if isinstance(node, (Literal, URIRef, Variable)):
        return (type(node).__name__, node.n3())
    return node


def _relative_window(node):
    if not isinstance(node, CompValue) or node.name != "Extend" or node["var"] != Variable("period_start"):
        return None
    expression, previous = node["expr"], node["p"]
    if (getattr(expression, "name", None) != "AdditiveExpression" or expression["expr"] != Variable("period_end")
            or expression["op"] != ["-"] or len(expression["other"]) != 1
            or previous.name != "Extend" or previous["var"] != Variable("period_end")
            or getattr(previous["expr"], "name", None) != "Builtin_NOW"):
        return None
    duration = expression["other"][0]
    if (not isinstance(duration, Literal) or duration.datatype != XSD.dayTimeDuration
            or not isinstance(duration.toPython(), timedelta) or duration.toPython() <= timedelta(0)):
        return None
    return previous["p"], duration.toPython()


def _period_values(node):
    if not isinstance(node, CompValue) or node.name != "ToMultiSet" or node["p"].name != "values":
        return False
    rows = node["p"]["res"]
    names = {Variable("period_start"), Variable("period_end")}
    if len(rows) != 1 or set(rows[0]) != names:
        return False
    row = rows[0]
    if any(not isinstance(value, Literal) or value.datatype != XSD.dateTime for value in row.values()):
        return False
    start, end = (utc_date(str(row[Variable(name)])) for name in ("period_start", "period_end"))
    return start < end


def _checked_response_query(query, employee_id):
    if not valid_employee_id(employee_id):
        raise safe.SafeQueryError("invalid_employee_id")
    if not isinstance(query, str) or not 0 < len(query.encode()) <= safe.MAX_QUERY_BYTES:
        raise safe.SafeQueryError("invalid_query")
    query = safe._without_comments(query)
    markers = set(re.findall(r"\{\{(\w+)\}\}", query))
    if markers and markers != set(PARAMETERS):
        raise safe.SafeQueryError("invalid_query")
    dummy = {"date_from": "2000-01-01T00:00:00Z", "date_to": "2000-02-01T00:00:00Z"}
    root = _algebra(_render_dates(query, dummy))
    identity, fixed_iri = {}, None
    nodes = list(safe._sparql_nodes(root))
    relative = [node for node in nodes if _relative_window(node) is not None]
    values = [node for node in nodes if _period_values(node)]
    period_extends = [node for node in nodes if isinstance(node, CompValue) and node.name == "Extend"
                      and node["var"] in {Variable("period_start"), Variable("period_end")}]
    if len(relative) + len(values) != 1 or len(period_extends) != (2 if relative else 0):
        raise safe.SafeQueryError("unsupported_query")
    for node in nodes:
        if isinstance(node, CompValue) and node.name == "BGP":
            for subject, predicate, obj in node["triples"]:
                if subject == Variable("employee") and str(predicate) in {safe._B24 + "lastName", safe._B24 + "firstName"}:
                    key = "last_name" if str(predicate).endswith("lastName") else "first_name"
                    if (key in identity or not isinstance(obj, Literal) or obj.language or obj.datatype not in {None, XSD.string}
                            or not str(obj).strip() or len(str(obj)) > 160):
                        raise safe.SafeQueryError("scope_denied")
                    identity[key] = str(obj)
        if isinstance(node, CompValue) and node.name == "values":
            for row in node["res"]:
                if Variable("employee") in row:
                    iri = row[Variable("employee")]
                    if fixed_iri is not None or len(row) != 1 or len(node["res"]) != 1 or iri != URIRef(EMPLOYEE_IRI_PREFIX + employee_id):
                        raise safe.SafeQueryError("scope_denied")
                    fixed_iri = str(iri)
    if set(identity) not in (set(), {"last_name"}, {"last_name", "first_name"}) or not (identity or fixed_iri):
        raise safe.SafeQueryError("scope_denied")
    if fixed_iri:
        identity["iri"] = fixed_iri
    policy, _ = source_context(query, repository_only=True)
    expected = _algebra(_render_dates(_template(policy.employee_detail_graph_prefix, identity), dummy))
    if _key(root) != _key(expected):
        raise safe.SafeQueryError("unsupported_query")
    extra = {"period_origin": "query"} if not markers else {}
    return {**extra, "status": "ok", "mode": "repository", "columns": COLUMNS.copy(), "parameters": PARAMETERS.copy(),
            "nullable_columns": ["response_minutes"], "calculation": CALCULATION, "effective_limit": 1,
            "projection_id": policy.repository_id, "employee_identity": {"iri": fixed_iri} if fixed_iri else identity}, identity


def describe_response_query(query, employee_id):
    return _checked_response_query(query, employee_id)[0]


def execute_response_query(query, employee_id, parameters, *, as_of=None, transport=None, request_id=""):
    started = time.monotonic()
    info, selector = _checked_response_query(query, employee_id)
    _, config = source_context(query, repository_only=True)
    as_of = as_of or datetime.now(timezone.utc)
    generated = _render_dates(_template(config.graph_prefix, selector, employee_id=employee_id, as_of=as_of), parameters)
    generated = generated.replace("WHERE {", "FROM <http://www.ontotext.com/disable-sameAs> WHERE {", 1) + "\nLIMIT 1"
    if not safe._slots.acquire(blocking=False):
        raise safe.SafeQueryError("rate_limited")
    outcome = "upstream_unavailable"
    try:
        rows, size = transport(generated) if transport else safe._transport(
            generated, store_config=config, explicit_only=True, deadline=started + 8)
        if len(rows) != 1 or not isinstance(rows[0], dict) or set(rows[0]) - set(COLUMNS):
            raise safe.SafeQueryError("upstream_unavailable")
        row = rows[0]
        values = {}
        for name in ("sample_size", "cohort_size", "unanswered_count"):
            term = row.get(name, {})
            if (not isinstance(term, dict) or term.get("type") != "literal"
                    or not isinstance(term.get("value"), str) or not re.fullmatch(r"[0-9]+", term["value"])
                    or term.get("datatype") not in {str(XSD.integer), str(XSD.nonNegativeInteger)}):
                raise safe.SafeQueryError("upstream_unavailable")
            values[name] = int(term["value"])
        if (values["sample_size"] > values["cohort_size"] or values["unanswered_count"] != values["cohort_size"] - values["sample_size"]
                or values["cohort_size"] > 2**53 - 1):
            raise safe.SafeQueryError("upstream_unavailable")
        average = None
        if values["sample_size"]:
            term = row.get("response_minutes", {})
            if not isinstance(term, dict) or term.get("type") != "literal" or term.get("datatype") not in {str(XSD.decimal), str(XSD.double), str(XSD.float), str(XSD.integer)}:
                raise safe.SafeQueryError("upstream_unavailable")
            try:
                average = float(term["value"])
            except (ValueError, KeyError):
                raise safe.SafeQueryError("upstream_unavailable") from None
            if not math.isfinite(average) or not 0 <= average <= 2**53 - 1:
                raise safe.SafeQueryError("upstream_unavailable")
        outcome = "ok"
        return {"status": "ok", "mode": "repository", "projection_id": info["projection_id"],
                "columns": COLUMNS.copy(), "truncated": False, "effective_limit": 1,
                "bindings": [{"response_minutes": average, **values}]}
    finally:
        safe._slots.release()
        from common.runtime import profile_event
        profile_event("employee_response_metric", started, request_id=request_id, outcome=outcome, rows=int(outcome == "ok"))
