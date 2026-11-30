"""Role assignments and read-only adapters for the existing Employees dashboard."""

from dataclasses import dataclass
from functools import lru_cache

from services.analytics.deal_classification import (B24, EntityClassification, compile_deal_classification,
                                                   compile_user_classification)
from services.analytics.deal_risk import DASH
from services.analytics.leads_profile import LEAD_ROLES
from services.analytics.role_profiles import compile_role_assignments, effective_role_profile, role_schema


EMPLOYEE_ROLES = {
    "reportable_user": (DASH.reportableUserClass, B24.User, "Все сотрудники", compile_user_classification),
    "portfolio_deal": (DASH.portfolioDealClass, B24.ActiveDeal, "Сделки стадии P", compile_deal_classification),
    **LEAD_ROLES,
}


@dataclass(frozen=True)
class EmployeesProfile:
    generation: str | int = 0
    user_class: EntityClassification | None = None
    portfolio_class: EntityClassification | None = None
    lead_class: EntityClassification | None = None
    conversion_class: EntityClassification | None = None

    @property
    def schema(self) -> dict:
        selected = {"reportable_user": self.user_class, "portfolio_deal": self.portfolio_class,
                    "reportable_lead": self.lead_class, "conversion_deal": self.conversion_class}
        return role_schema("employees", self.generation, EMPLOYEE_ROLES, selected)

    def portfolio(self, store, project, now=None):
        return store.employee_portfolio(project, now=now, user_class=self.user_class, portfolio_class=self.portfolio_class)

    def journal(self, store, project, employee="all"):
        return store.employee_recent_activities(project, employee, user_class=self.user_class)

    def trend(self, store, employee="all", now=None):
        return store.lead_employee_pulse(employee, now=now, user_class=self.user_class,
                                         lead_class=self.lead_class, conversion_class=self.conversion_class)


@lru_cache(maxsize=4)
def compile_employees_release(ttl: str, revision: str) -> EmployeesProfile:
    _, _, classes = compile_role_assignments(ttl, DASH.EmployeesProfile, EMPLOYEE_ROLES)
    return EmployeesProfile(revision, *classes)


def effective_employees_profile(store_factory) -> EmployeesProfile:
    return effective_role_profile("employees", store_factory, compile_employees_release, EmployeesProfile())
