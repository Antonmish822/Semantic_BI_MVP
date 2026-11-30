import unittest
from datetime import timedelta

from rdflib import Graph, URIRef

from services.analytics.deal_classification import B24, compile_user_classification
from services.analytics.employees_profile import EmployeesProfile, compile_employees_release
from tests.test_classified_leads import CLASSES, DEAL, LEAD, NOW, LeadStore


USER = URIRef("urn:crm-pulse:dashboard-class:ActiveUser")
USER_CLASS = f"""
<{USER}> a owl:Class ; rdfs:label "Действующие сотрудники"@ru ;
  owl:equivalentClass [ owl:intersectionOf (b24:User
    [ a owl:Restriction ; owl:onProperty b24:active ; owl:hasValue true ]) ] .
"""
PROFILE = CLASSES + USER_CLASS + f"""
@prefix dash: <urn:crm-pulse:dashboard:> .
dash:profile a dash:EmployeesProfile ; dash:reportableUserClass <{USER}> ;
  dash:portfolioDealClass <{DEAL}> ; dash:reportableLeadClass <{LEAD}> ;
  dash:conversionDealClass <{DEAL}> .
"""


class ClassifiedEmployeesChecks(unittest.TestCase):
    def test_selected_roles_apply_to_existing_blocks_with_distinct_relationships(self):
        profile = compile_employees_release(PROFILE, "employee-release")
        store = LeadStore()
        a = URIRef("urn:test:user:active")
        b = URIRef("urn:test:user:inactive")
        store.add("user", a, {B24.active: "true", B24.fullName: "Активный"})
        store.add("user", b, {B24.active: False, B24.fullName: "Неактивный"})
        store.add("user", b, {B24.active: True}, graph_prefix=store.graph_prefix + "foreign:")

        website, phone, other = (URIRef(f"urn:test:lead:{name}") for name in ("web", "phone", "other"))
        start = NOW - timedelta(days=2)
        for lead, employee, source in ((website, a, "WEB"), (phone, a, "PHONE"), (other, b, "WEB")):
            store.add("lead", lead, {B24.createdAt: start, B24.assignedTo: employee, B24.sourceCode: source})
            store.add("activity", URIRef(f"{lead}:response"), {B24.createdAt: start + timedelta(hours=1),
                      B24.responsible: employee, B24.owner: lead, B24.ownerTypeId: "1"})

        p = URIRef("urn:test:deal:work")
        s = URIRef("urn:test:deal:won")
        extra = URIRef("urn:test:deal:other-category")
        for deal, owner, semantic, category, hours in (
            (p, a, "P", "1", 4), (s, a, "S", "1", 2), (extra, a, "S", "2", 3),
            (URIRef("urn:test:deal:inactive-user"), b, "S", "1", 2),
        ):
            store.add("deal", deal, {B24.assignedTo: owner, B24.stageSemantic: semantic, B24.categoryCode: category,
                      B24.createdAt: start + timedelta(hours=hours), B24.originLead: website})
        store.add("activity", URIRef("urn:test:activity:active-person"),
                  {B24.responsible: a, B24.owner: p, B24.ownerTypeId: "2", B24.createdAt: NOW - timedelta(hours=1)})
        store.add("activity", URIRef("urn:test:activity:inactive-person"),
                  {B24.responsible: b, B24.owner: s, B24.ownerTypeId: "2", B24.createdAt: NOW - timedelta(hours=1)})

        portfolio = profile.portfolio(store, "1", NOW)["employees"]
        self.assertEqual([row["uri"] for row in portfolio], [str(a)])
        self.assertEqual(portfolio[0]["active_deals"], 1)
        self.assertEqual(portfolio[0]["activities_7d"], 1)
        self.assertEqual(portfolio[0]["inactive_deals_7d"], 0)
        self.assertEqual(profile.portfolio(store, "all", NOW)["employees"][0]["active_deals"], 2)

        journal = profile.journal(store, "1")
        self.assertEqual([person["id"] for person in journal["employees"]], [str(a)])
        self.assertEqual([item["uri"] for item in journal["activities"]], ["urn:test:activity:active-person"])
        self.assertEqual(len(profile.journal(store, "all")["activities"]), 3)
        self.assertFalse(profile.journal(store, "1", str(b))["activities"])

        trend = profile.trend(store, now=NOW)
        self.assertEqual([person["id"] for person in trend["employees"]], [str(a)])
        self.assertEqual(trend["employee_trend"][-1]["response_sample_size"], 1)
        self.assertEqual(trend["employee_trend"][-1]["average_response_minutes"], 60)
        self.assertEqual(trend["employee_trend"][-1]["conversion_sample_size"], 1)
        self.assertEqual(trend["employee_trend"][-1]["average_conversion_minutes"], 120)
        self.assertEqual(profile.trend(store, str(b), NOW)["employee_trend"][-1]["response_sample_size"], 0)

    def test_allows_department_code_and_rejects_unrelated_or_invalid_properties(self):
        define = CLASSES + USER_CLASS
        matching = define.replace("b24:active ; owl:hasValue true", 'b24:department ; owl:hasValue "42"')
        user = compile_user_classification(Graph().parse(data=matching, format="turtle"), USER)
        self.assertEqual(dict(user.conditions), {B24.department: "42"})
        for invalid in (define.replace("owl:hasValue true", 'owl:hasValue "Y"'),
                        define.replace("b24:active", "b24:firstName"),
                        define.replace("b24:User", "b24:Lead")):
            with self.assertRaises(ValueError):
                compile_user_classification(Graph().parse(data=invalid, format="turtle"), USER)

    def test_staff_class_filters_before_portfolio_top_twenty(self):
        store = LeadStore()
        active = URIRef("urn:test:user:last")
        for index in range(22):
            user = active if index == 21 else URIRef(f"urn:test:user:former:{index}")
            name = "Z" if user == active else f"A{index:02}"
            deal = URIRef(f"urn:test:deal:{index}")
            store.add("user", user, {B24.fullName: name, B24.active: user == active})
            store.add("deal", deal, {B24.assignedTo: user, B24.categoryCode: "1", B24.stageSemantic: "P"})
            store.add("activity", URIRef(f"urn:test:activity:{index}"),
                      {B24.responsible: user, B24.owner: deal, B24.ownerTypeId: "2", B24.createdAt: NOW})
        baseline = store.employee_portfolio("all", now=NOW)["employees"]
        self.assertEqual(len(baseline), 20)
        self.assertNotIn(str(active), {row["uri"] for row in baseline})

        classification = compile_user_classification(Graph().parse(data=CLASSES + USER_CLASS, format="turtle"), USER)
        profile = EmployeesProfile(user_class=classification)
        self.assertEqual([row["uri"] for row in profile.portfolio(store, "all", NOW)["employees"]], [str(active)])
