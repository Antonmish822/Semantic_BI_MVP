"""Derive private card source scope from the ordinary dashboard connection."""
import re

from common.employee_card_sources import repository_projection_id
from common.rdf_transport import rdf_store_config
from . import safe_sparql as safe


def source_context(query, *, repository_only=False):
    # Existing explicitly configured projection sources retain their contract.
    legacy = None if repository_only or safe.synthetic_repository_enabled() else safe.policy_from_env()
    if legacy is not None:
        return legacy, None
    try:
        config = rdf_store_config()
        prefix = config.graph_prefix
        if (config.backend != "graphdb" or not isinstance(prefix, str) or not prefix.endswith(":")
                or not re.fullmatch(r"(?:urn:[^<>\s\"{}]+|https?://[^<>\s\"{}]+)", prefix)):
            raise ValueError("Invalid employee graph prefix")
    except (ValueError, TypeError):
        raise safe.SafeQueryError("repository_configuration_invalid") from None
    rules = [("Activity", "responsible", "User"), ("Activity", "bindingLead", "Lead"),
             ("Activity", "createdAt", None), ("Activity", "subject", None), ("Activity", "status", None),
             ("Activity", "createdDay", None), ("Lead", "assignedTo", "User"), ("Lead", "title", None),
             ("Deal", "assignedTo", "User"), ("Deal", "title", None),
             ("User", "firstName", None), ("User", "lastName", None)]
    dimensions, dates = frozenset(), frozenset()
    match = safe._QUERY.fullmatch(safe._without_comments(query).replace("{{employee_id}}", "?employee_id"))
    if match and match["group"]:
        dimensions = frozenset({match["group"]})
        prefixes = dict(re.findall(r"PREFIX\s+([A-Za-z][\w-]*):\s*<([^<>\s]+)>", match["prefix"], re.I))
        try:
            for triple in safe._TRIPLE.finditer(match["body"]):
                if triple[3] == match["group"] and safe._expand(triple[2], prefixes) == safe._B24 + "createdDay":
                    dates = dimensions
        except (ValueError, KeyError):
            raise safe.SafeQueryError("invalid_query") from None
    context = safe.ProjectionPolicy(
        version="employee-repository-v1", graph_uri="urn:employee-card:repository",
        classes=frozenset(safe._B24 + name for name in ("Activity", "Lead", "Deal", "User")),
        predicates=frozenset(safe._B24 + pred for _, pred, _ in rules),
        property_rules=tuple((safe._B24 + cls, safe._B24 + pred, "entity" if target else "literal",
                              safe._B24 + target if target else None) for cls, pred, target in rules),
        dimensions=dimensions, date_dimensions=dates, min_group_size=0, max_rows=100,
        employee_detail_columns=frozenset({"activity", "activityDate", "subject", "lead", "leadTitle"}),
        employee_detail_graph_prefix=prefix, employee_repository=True,
        repository_id=repository_projection_id(config), entailment="none",
    )
    return context, config
