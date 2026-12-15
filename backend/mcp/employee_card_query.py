"""Validate the algebra of lead activity SELECTs and reconstruct a bounded query.

Supports entity GRAPHs, prefix filters, OPTIONAL scalar fields, and a fixed
employee selected by VALUES or name. No original expression reaches transport.
"""
from collections import defaultdict
from dataclasses import dataclass
import re

from rdflib import Literal, URIRef, Variable, XSD
from rdflib.plugins.sparql.algebra import translateQuery
from rdflib.plugins.sparql.parser import parseQuery

from common.employee_card_sources import EMPLOYEE_IRI_PREFIX, valid_employee_id
from . import safe_sparql as safe


@dataclass(frozen=True)
class DetailQuery:
    sparql: str
    limit: int
    columns: dict[str, str]
    employee_identity: dict[str, str]


def detail_projection_id(policy):
    return safe.employee_projection_id(policy)


def denied(status="unsupported_query"):
    raise safe.SafeQueryError(status)


def compile_detail_query(query, policy, *, employee_id):
    if not valid_employee_id(employee_id) or policy is None:
        denied("invalid_employee_id")
    if not isinstance(query, str) or not 0 < len(query.encode("utf-8")) <= safe.MAX_QUERY_BYTES:
        denied("invalid_query")
    try:
        root = translateQuery(parseQuery(query)).algebra
        # Bound recursion and expression size before processing the algebra.
        list(safe._sparql_nodes(root))
    except Exception as exc:
        raise safe.SafeQueryError("invalid_query") from exc
    if root.name != "SelectQuery" or root["datasetClause"]:
        denied()
    triples, filters, bindings, orders = [], {}, [], []
    limit = None
    projections = []
    distinct = False

    def filter_expr(expr):
        if getattr(expr, "name", None) == "ConditionalAndExpression":
            for part in [expr["expr"], *expr["other"]]:
                filter_expr(part)
            return
        if (getattr(expr, "name", None) != "Builtin_STRSTARTS" or getattr(expr["arg1"], "name", None) != "Builtin_STR"
                or not isinstance(expr["arg1"]["arg"], Variable) or not isinstance(expr["arg2"], Literal)
                or expr["arg2"].language or expr["arg2"].datatype not in {None, XSD.string}):
            denied()
        graph = expr["arg1"]["arg"]
        prefix = str(expr["arg2"])
        if graph in filters or not policy.employee_detail_graph_prefix or prefix != policy.employee_detail_graph_prefix:
            denied("scope_denied")
        filters[graph] = prefix

    def visit(node, graph=None, optional=False):
        nonlocal limit, distinct
        kind = node.name
        if kind in {"SelectQuery", "Project", "OrderBy", "Slice", "Distinct", "ToMultiSet"}:
            if graph is not None or optional:
                denied()
            if kind == "Project":
                if projections:
                    denied()
                projections.extend(node["PV"])
            if kind == "ToMultiSet" and node["p"].name != "values":
                denied()
            if kind == "Distinct":
                distinct = True
            if kind == "Slice":
                if limit is not None or node["start"] != 0 or "length" not in node:
                    denied()
                limit = int(node["length"])
            if kind == "OrderBy":
                orders.extend(node["expr"])
            visit(node["p"], graph, optional)
        elif kind == "Join":
            visit(node["p1"], graph, optional)
            visit(node["p2"], graph, optional)
        elif kind == "LeftJoin":
            if optional or node["expr"].name != "TrueFilter":
                denied()
            visit(node["p1"], graph)
            before = len(triples)
            visit(node["p2"], graph, True)
            if len(triples) != before + 1:
                denied()
        elif kind == "Graph":
            if graph is not None or optional or not isinstance(node["term"], Variable):
                denied()
            visit(node["p"], node["term"], optional)
        elif kind == "BGP":
            for s, p, o in node["triples"]:
                if not isinstance(s, Variable) or not isinstance(p, URIRef) or not isinstance(o, (URIRef, Variable, Literal)):
                    denied()
                triples.append((s, p, o, graph, optional))
        elif kind == "Filter":
            if optional:
                denied()
            filter_expr(node["expr"])
            visit(node["p"], graph)
        elif kind == "values":
            if graph is not None or optional or len(node["res"]) != 1 or len(node["res"][0]) != 1:
                denied()
            bindings.extend(node["res"][0].items())
        else:
            denied()

    visit(root)
    if not 1 <= (limit or 0) <= min(25, policy.max_rows, safe.configured_max_rows()) or not 1 <= len(triples) <= 12:
        denied()
    graphs = {g for _, _, _, g, _ in triples}
    graph_mode = graphs != {None}
    if graph_mode:
        if None in graphs or graphs != set(filters):
            denied("scope_denied")
    elif filters:
        denied()
    b24 = lambda name: URIRef(safe._B24 + name)

    def unique(predicate):
        found = [t for t in triples if t[1] == b24(predicate) and not t[4]]
        if len(found) != 1:
            denied("scope_denied")
        return found[0]

    activity, _, lead, _, _ = unique("bindingLead")
    linked_lead, _, employee, _, _ = unique("assignedTo")
    dated_activity, _, date, _, _ = unique("createdAt")
    if linked_lead != lead or dated_activity != activity or not all(isinstance(v, Variable) for v in (lead, employee, date)):
        denied("scope_denied")
    if len({activity, lead, employee, date}) != 4:
        denied("scope_denied")
    roles = {activity: "Activity", lead: "Lead", employee: "User"}
    visible = {activity: "activity", lead: "lead", date: "activityDate"}
    identity = {}
    for s, p, o, _, optional in triples:
        domain = roles.get(s)
        if p == URIRef(safe._RDF_TYPE):
            if optional or domain is None or o != b24(domain) or str(o) not in policy.classes:
                denied("scope_denied")
            continue
        target = roles.get(o) if isinstance(o, Variable) else None
        rule = (safe._B24 + domain if domain else "", str(p), "entity" if target else "literal",
                safe._B24 + target if target else None)
        if rule not in policy.property_rules or str(p) not in policy.predicates:
            denied("scope_denied")
        if (s, p, o) in {(activity, b24("bindingLead"), lead), (lead, b24("assignedTo"), employee),
                          (activity, b24("createdAt"), date)}:
            if optional:
                denied("scope_denied")
        elif (s, p) in {(activity, b24("subject")), (lead, b24("title"))}:
            if not isinstance(o, Variable) or o in visible or o in roles:
                denied()
            visible[o] = "subject" if s == activity else "leadTitle"
        elif s == employee and p in {b24("lastName"), b24("firstName")}:
            if optional or not isinstance(o, Literal) or o.language or o.datatype not in {None, XSD.string}:
                denied("scope_denied")
            key = "last_name" if p == b24("lastName") else "first_name"
            value = str(o)
            if key in identity or not value.strip() or len(value) > 160:
                denied()
            identity[key] = value
        else:
            denied()
    if bindings:
        if (len(bindings) != 1 or bindings[0] != (employee, URIRef(EMPLOYEE_IRI_PREFIX + employee_id))
                or identity):
            denied("scope_denied")
        identity = {"iri": EMPLOYEE_IRI_PREFIX + employee_id}
    elif "last_name" not in identity:
        denied("scope_denied")
    if not projections or len(projections) != len(set(projections)) or any(v not in visible for v in projections):
        denied()
    if any(not re.fullmatch(r"[A-Za-z_]\w{0,63}", str(v)) or str(v).startswith("__card_") for v in projections):
        denied()
    if len(orders) != 1 or orders[0]["expr"] != date or orders[0]["order"] not in {"ASC", "DESC", None}:
        denied()
    columns = {str(v): "string" for v in projections if visible[v] in policy.employee_detail_columns}
    if not columns:
        denied("scope_denied")
    # Rename all source variables; output aliases cannot collide with source bindings.
    variables = {v for s, _, o, g, _ in triples for v in (s, o, g) if isinstance(v, Variable)}
    renamed = {v: f"?__card_v{i}" for i, v in enumerate(sorted(variables))}
    term = lambda v: renamed[v] if isinstance(v, Variable) else v.n3()
    chunks = []
    grouped = defaultdict(list)
    for s, p, o, g, optional in triples:
        if policy.employee_repository and not graph_mode and p == URIRef(safe._RDF_TYPE):
            continue
        body = f"{term(s)} {p.n3()} {term(o)} ."
        if g is None and policy.employee_repository:
            # A flat template reads the union of the configured entity graphs.
            auto_graph = f"?__card_auto{len(chunks)}_{len(grouped[None])}"
            prefix = policy.employee_detail_graph_prefix + roles[s].lower() + ":"
            body = (f"GRAPH {auto_graph} {{ {body} }} FILTER(STRSTARTS(STR({auto_graph}), "
                    f"{Literal(prefix).n3()}))")
        if optional:
            body = f"OPTIONAL {{ {body} }}"
        grouped[g].append(body)
    for g, parts in grouped.items():
        body = " ".join(parts)
        if g is not None:
            body = (f"GRAPH {term(g)} {{ {body} }} "
                    f"FILTER(STRSTARTS(STR({term(g)}), {Literal(filters[g]).n3()}))")
        chunks.append(body)
    chunks.append(f"VALUES {term(employee)} {{ <{EMPLOYEE_IRI_PREFIX}{employee_id}> }}")
    for v in projections:
        if str(v) in columns:
            chunks.append(f"BIND(COALESCE(STR({term(v)}), '') AS ?{v})")
    dataset = ("" if graph_mode or policy.employee_repository else f"FROM <{policy.graph_uri}> ") + "FROM <http://www.ontotext.com/disable-sameAs> "
    direction = orders[0]["order"] or "ASC"
    sparql = (f"SELECT {'DISTINCT ' if distinct else ''}{' '.join('?' + col for col in columns)} {dataset}WHERE {{ {' '.join(chunks)} }} "
              f"ORDER BY {direction}({term(date)}) STR({term(activity)}) STR({term(lead)}) LIMIT {limit + 1}")
    return DetailQuery(sparql, limit, columns, identity)
