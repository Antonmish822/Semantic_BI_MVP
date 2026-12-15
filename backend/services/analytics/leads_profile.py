"""Compile role assignments for the existing Leads dashboard blocks."""

from dataclasses import dataclass
from functools import lru_cache

from services.analytics.deal_classification import B24, EntityClassification, compile_deal_classification, compile_lead_classification
from services.analytics.deal_risk import DASH
from services.analytics.lead_response_rule import LeadResponseRule, compile_lead_response_rule
from services.analytics.lead_response import read_lead_response, response_context
from services.analytics.role_profiles import compile_role_assignments, effective_role_profile, role_schema


LEAD_ROLES = {
    "reportable_lead": (DASH.reportableLeadClass, B24.Lead, "Все лиды", compile_lead_classification),
    "conversion_deal": (DASH.conversionDealClass, B24.ActiveDeal, "Сделки стадии P", compile_deal_classification),
}


@dataclass(frozen=True)
class LeadsProfile:
    generation: str | int = 0
    lead_class: EntityClassification | None = None
    conversion_class: EntityClassification | None = None
    response_rule: LeadResponseRule | None = None

    @property
    def schema(self) -> dict:
        selected = {"reportable_lead": self.lead_class, "conversion_deal": self.conversion_class}
        schema = role_schema("leads", self.generation, LEAD_ROLES, selected)
        if self.response_rule:
            schema["response_rule"] = self.response_rule.as_dict()
        return schema

    def pulse(self, store, now, context=None):
        if self.response_rule is None:
            return store.lead_pulse(now=now, lead_class=self.lead_class)
        context = context or response_context(store, now)
        return read_lead_response(store, self.lead_class, self.response_rule, context)


@lru_cache(maxsize=4)
def compile_leads_release(ttl: str, revision: str) -> LeadsProfile:
    graph, profile, classes = compile_role_assignments(ttl, DASH.LeadsProfile, LEAD_ROLES,
                                                      extra_predicates=(DASH.leadResponseRule,))
    rules = list(graph.objects(profile, DASH.leadResponseRule))
    if len(rules) > 1:
        raise ValueError("В выпуске должен быть один SLA")
    rule = compile_lead_response_rule(graph, rules[0]) if rules else None
    return LeadsProfile(revision, *classes, response_rule=rule)


def effective_leads_profile(store_factory) -> LeadsProfile:
    return effective_role_profile("leads", store_factory, compile_leads_release, LeadsProfile())
