"""Resolve the bundled RDF profile into existing dashboard slots and data plans."""

from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import json

from rdflib import Graph, Literal, OWL, RDF, RDFS, URIRef

from common.paths import RESOURCES_DIR
from common.dashboard_releases import DASHBOARD_CLASS_PREFIX, ReleaseStore, enabled as releases_enabled
from services.analytics.deal_classification import (B24, DealClassification, compile_deal_classification,
                                                   compile_lead_classification, compile_user_classification)
from services.analytics.deal_risk import DASH, RULE_TYPES, RollingInactivity, compile_red_rule

ROLES = {
    "active_deal": (DASH.activeDealClass, B24.ActiveDeal, "Активные сделки"),
    "deal_universe": (DASH.dealUniverseClass, B24.Deal, "Сделки"),
    "deal_activity_history": (DASH.dealActivityHistoryClass, B24.Activity, "Активности"),
}
PROFILE_PREDICATES = {predicate for predicate, _, _ in ROLES.values()} | {DASH.redDealRule}
BUILTIN_ACTIVE_DEALS = DealClassification(B24.ActiveDeal, ROLES["active_deal"][2], ((B24.stageSemantic, "P"),))


def inspect_dashboard_definitions(graph: Graph) -> dict[str, list[dict]]:
    """Validate named definitions with the same compilers used by release preview."""
    classes, red_rules, issues = [], [], []
    for iri in sorted(set(graph.subjects(RDF.type, OWL.Class))):
        if isinstance(iri, URIRef) and str(iri).startswith(DASHBOARD_CLASS_PREFIX):
            try:
                classification = compile_deal_classification(graph, iri)
            except ValueError as exc:
                try:
                    compile_lead_classification(graph, iri)
                except ValueError:
                    try:
                        compile_user_classification(graph, iri)
                    except ValueError:
                        issues.append({"label": graph.namespace_manager.normalizeUri(iri), "message": str(exc)})
            else:
                classes.append({"iri": str(iri), "label": classification.label})

    for iri in sorted({node for kind in RULE_TYPES for node in graph.subjects(RDF.type, kind)}):
        labels = sorted(str(label).strip() for label in graph.objects(iri, RDFS.label)
                        if isinstance(label, Literal) and str(label).strip())
        label = labels[0][:120] if labels else (
            graph.namespace_manager.normalizeUri(iri) if isinstance(iri, URIRef) else "Анонимное правило красных сделок")
        try:
            if not isinstance(iri, URIRef) or not str(iri).startswith(DASHBOARD_CLASS_PREFIX):
                raise ValueError("Укажите именованное правило в пространстве urn:crm-pulse:dashboard-class:")
            rule = compile_red_rule(graph, iri)
        except ValueError as exc:
            issues.append({"label": label, "message": str(exc)})
        else:
            red_rules.append({"iri": str(iri), "label": label, "rule": rule.as_dict()})
    return {"classes": classes, "red_rules": red_rules, "issues": issues}


@dataclass(frozen=True)
class Block:
    id: str
    component_id: str
    roles: tuple[str, ...]
    required: bool = True


DEALS_TABS = (
    ("main", (
        Block("deals.kpi", "deal_kpi", ("active_deal",)),
        Block("deals.red_deals", "red_deals", ("active_deal",)),
        Block("deals.recent_activities", "recent_activities", ("deal_universe", "deal_activity_history"), required=False),
    )),
    ("summaries", (
        Block("deals.activity_distribution", "deal_activity_distribution", ("active_deal",)),
    )),
)


@dataclass(frozen=True)
class DealsProfile:
    schema: dict[str, object]
    active_deal: DealClassification | None
    red_rule: RollingInactivity | None = None


def compile_deals_profile(graph: Graph, revision: str, *, released: bool = False) -> DealsProfile:
    profiles = set(graph.subjects(RDF.type, DASH.DealsProfile))
    if len(profiles) != 1:
        raise ValueError("Expected exactly one deals dashboard profile")
    profile = profiles.pop()
    if not isinstance(profile, URIRef):
        raise ValueError("The deals dashboard profile must have an IRI")
    if any(str(predicate).startswith(str(DASH)) and predicate not in PROFILE_PREDICATES
           for predicate in graph.predicates(profile)):
        raise ValueError("Unknown classification role in deals dashboard profile")
    if any(graph.triples((None, OWL.imports, None))) or any(graph.triples((None, OWL.sameAs, None))):
        raise ValueError("OWL imports and sameAs are unsupported in dashboard profiles")

    classifications = {}
    active_deal = None
    for role, (predicate, expected_class, label) in ROLES.items():
        assignments = set(graph.objects(profile, predicate))
        if not assignments:
            continue
        if len(assignments) != 1 or not isinstance(assignment := assignments.pop(), URIRef):
            raise ValueError(f"Unsupported or ambiguous assignment for dashboard role {role}")
        if assignment != expected_class:
            if role != "active_deal" or not str(assignment).startswith("urn:crm-pulse:") or str(assignment).startswith(str(DASH)):
                raise ValueError(f"Unsupported class for dashboard role {role}")
            active_deal = compile_deal_classification(graph, assignment)
            label = active_deal.label
        elif any(graph.predicate_objects(assignment)):
            raise ValueError(f"Built-in dashboard class may not be redefined: {role}")
        classifications[role] = {"role": role, "class_iri": str(assignment), "label": label}

    tabs = []
    for tab_id, blocks in DEALS_TABS:
        resolved = []
        for block in blocks:
            missing = set(block.roles).difference(classifications)
            if missing:
                if block.required:
                    raise ValueError(f"Missing classification for {block.id}: {', '.join(sorted(missing))}")
                continue
            resolved.append({"id": block.id, "component_id": block.component_id,
                             "classifications": [classifications[role] for role in block.roles]})
        tabs.append({"id": tab_id, "blocks": resolved})

    rules = list(graph.objects(profile, DASH.redDealRule))
    if len(rules) > 1:
        raise ValueError("В профиле можно назначить одно правило красных сделок")
    red_rule = compile_red_rule(graph, rules[0]) if rules else None
    if active_deal is None and (released or red_rule):
        active_deal = BUILTIN_ACTIVE_DEALS
    schema = {"schema_version": 1, "page": "deals", "generation": revision if active_deal else 0, "tabs": tabs}
    if red_rule:
        schema["red_rule"] = red_rule.as_dict()
    return DealsProfile(schema, active_deal, red_rule)


@lru_cache(maxsize=1)
def load_deals_profile() -> DealsProfile:
    path = RESOURCES_DIR / "deals-dashboard.ttl"
    with path.open("rb") as source:
        raw = source.read(256 * 1024 + 1)
    if len(raw) > 256 * 1024:
        raise ValueError("Deals dashboard profile exceeds 256 KiB")
    graph = Graph().parse(data=raw.decode("utf-8"), format="turtle")
    return compile_deals_profile(graph, sha256(raw).hexdigest())


def release_scope(store) -> str:
    data = json.dumps((store.backend, store.query_url, store.graph_prefix))
    return sha256(data.encode()).hexdigest()


@lru_cache(maxsize=4)
def compile_release(ttl: str, revision: str) -> DealsProfile:
    if len(ttl.encode("utf-8")) > 256 * 1024:
        raise ValueError("Dashboard release exceeds 256 KiB")
    return compile_deals_profile(Graph().parse(data=ttl, format="turtle"), revision, released=True)


def effective_deals_profile(store_factory, bundled_loader) -> DealsProfile:
    if releases_enabled() and (release := ReleaseStore().active()) and release["ttl"]:
        if release["scope"] != release_scope(store_factory()):
            raise ValueError("Dashboard release belongs to a different RDF projection")
        return compile_release(release["ttl"], release["id"])
    return bundled_loader()
