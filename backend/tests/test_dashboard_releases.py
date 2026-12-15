from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from rdflib import Graph

from common.dashboard_releases import ReleaseStore
from ontology_admin import save_text
from services.analytics import app as analytics
from services.analytics.dashboard_schema import compile_deals_profile
from services.analytics.deal_risk import ActivityInactivity, RollingInactivity
from services.ontology import app as ontology, dashboard_editor


SLUG = "dashboard-contract"
IRI = "urn:crm-pulse:dashboard-class:ContractDeal"
ADMIN = {"Authorization": "Bearer admin-token", "Origin": "http://testserver"}
TRUSTED = {"Origin": "http://testserver", "X-Dashboard-Secret": "s" * 32, "X-Authenticated-User": "ordinary-user"}
TTL = f"""
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix b24: <https://example.org/bitrix24#> .
<urn:bitrix24:ontology:{SLUG}> a owl:Ontology .
<{IRI}> a owl:Class ; rdfs:label "Согласование"@ru ;
    owl:equivalentClass [ owl:intersectionOf (b24:Deal
        [ a owl:Restriction ; owl:onProperty b24:stageSemantic ; owl:hasValue "P" ]
        [ a owl:Restriction ; owl:onProperty b24:stageCode ; owl:hasValue "C58:NEW" ]
    ) ] .
"""
BUNDLED_TTL = """
@prefix b24: <https://example.org/bitrix24#> .
@prefix dash: <urn:crm-pulse:dashboard:> .
dash:profile a dash:DealsProfile ; dash:activeDealClass b24:ActiveDeal .
"""


class FixtureStore:
    backend = "graphdb"
    graph_prefix = "urn:test:portal:"
    query_url = "http://rdf.test/repositories/demo"
    timeout = 4

    def lead_pulse(self, *, now=None, lead_class=None):
        return {"summary": {"created_30d": 3 if lead_class else 9}, "red_leads": [], "as_of": now.isoformat() if now else ""}

    def lead_conversion_trend(self, category="all", *, now=None, lead_class=None, conversion_class=None):
        return {"conversion_trend": [{"sample_size": 2 if conversion_class else 5, "average_conversion_minutes": 10}]}

    def employee_portfolio(self, project, *, now=None, user_class=None, portfolio_class=None):
        return {"as_of": now.isoformat(), "employees": [{"active_deals": 2 if portfolio_class else 3,
                "activities_24h": 1, "activities_7d": 1, "activities_30d": 1, "inactive_deals_7d": 0}]}

    def employee_recent_activities(self, project, employee, *, user_class=None):
        return {"employees": [1] if user_class else [1, 2], "activities": []}

    def lead_employee_pulse(self, employee, *, now=None, user_class=None, lead_class=None, conversion_class=None):
        return {"as_of": now.isoformat(), "employees": [], "employee_trend": [{
            "response_sample_size": 2, "conversion_sample_size": 1,
            "average_response_minutes": None, "average_conversion_minutes": None,
        }]}


def classified_payload(store, classification, block, project, as_of, *, red_rule=None, coverage=None):
    total = 6 if len(classification.conditions) > 1 else 9
    if block == "deals.activity_distribution":
        return {"buckets": [{"label": "0–5 дней", "key": 0, "deal_count": total}]}
    summary = {"active_deals": total, "red_deals_count": 2}
    if red_rule:
        summary.update(red_deals_count=3, red_deals_unknown_count=1)
    return {"summary": summary}


class DashboardReleaseChecks(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.db = self.directory / "releases.sqlite3"
        self.ontology = TestClient(ontology.app)
        self.analytics = TestClient(analytics.app)
        self.addCleanup(self.ontology.close)
        self.addCleanup(self.analytics.close)
        patches = [
            patch.dict("os.environ", {"DASHBOARD_SCHEMA_ENABLED": "1", "DASHBOARD_RELEASES_ENABLED": "1",
                                     "DASHBOARD_INTERNAL_SECRET": "s" * 32,
                                     "DASHBOARD_RELEASE_DB": str(self.db), "ONTOLOGY_ADMIN_TOKEN": "admin-token",
                                     "PUBLIC_ORIGIN": ""}),
            patch.object(ontology, "ONTOLOGY_DIR", self.directory),
            patch.object(ontology, "create_store_client", return_value=FixtureStore()),
            patch.object(dashboard_editor, "create_store_client", return_value=FixtureStore()),
            patch.object(analytics, "create_store_client", return_value=FixtureStore()),
            patch.object(dashboard_editor, "read_classified_deals", side_effect=classified_payload),
        ]
        bundled = compile_deals_profile(Graph().parse(data=BUNDLED_TTL, format="turtle"), "test")
        patches += [patch.object(app, "load_deals_profile", return_value=bundled) for app in (dashboard_editor, analytics)]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.sha = save_text(self.directory, SLUG, TTL, None, create=True)

    def post(self, action, payload, headers=TRUSTED):
        return self.ontology.post("/api/dashboard-classifications/" + action, headers=headers, json=payload)

    def preview(self, headers=TRUSTED, **changes):
        response = self.post("preview", {**self.draft(), **changes}, headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def draft(self):
        return {"slug": SLUG, "source_sha": self.sha, "class_iri": IRI, "project": "all", "include_activities": True}

    def schema(self):
        result = self.analytics.get("/api/dashboard-schema?page=deals")
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def test_preview_activation_shared_read_and_rollback(self):
        result = self.post("classes", {"slug": SLUG, "source_sha": self.sha})
        self.assertEqual(result.json(), {"classes": [{"iri": IRI, "label": "Согласование"},
                                                     {"iri": "https://example.org/bitrix24#ActiveDeal",
                                                      "label": "Все активные сделки (стандартный класс)"}],
                                         "red_rules": [], "issues": []})
        self.assertFalse(self.db.exists())
        preview = self.preview()
        self.assertEqual((preview["before"]["active_deals"], preview["after"]["active_deals"]), (9, 6))
        self.assertEqual(preview["added"], ["deals.recent_activities"])
        self.assertEqual(self.schema()["generation"], 0)
        activation = {"preview_id": preview["preview_id"]}
        result = self.post("activate", activation)
        self.assertEqual(result.status_code, 200, result.text)
        release = result.json()["release_id"]
        self.assertEqual(self.post("activate", activation).json()["release_id"], release)
        self.assertEqual(self.schema()["generation"], release)
        self.assertEqual(len(ReleaseStore(self.db).history()), 1)
        other_user = {**TRUSTED, "X-Authenticated-User": "another-user"}
        history = self.post("history", {}, other_user).json()
        self.assertNotIn("actor", history["history"][0])
        self.assertEqual(self.post("rollback", {"expected_release": release, "target": "bundled"}, other_user).status_code, 200)
        self.assertEqual(self.schema()["generation"], 0)
        self.assertIsNone(ReleaseStore(self.db).history()[0]["sha"])

    def test_named_rule_in_standard_cohort_is_pinned_and_can_be_restored(self):
        rule_iri = "urn:crm-pulse:dashboard-class:NoActivity7d"
        source = TTL + f"""
@prefix dash: <urn:crm-pulse:dashboard:> .
<{rule_iri}> a dash:RollingDealInactivity ;
    rdfs:label "Простой семь дней"@ru ; dash:minAgeDays 7 ; dash:inactivityDays 7 .
"""
        self.sha = save_text(self.directory, SLUG, source, self.sha)
        rule = RollingInactivity(7, 7).as_dict()
        choices = self.post("classes", {"slug": SLUG, "source_sha": self.sha}).json()
        self.assertEqual(choices["red_rules"], [{"iri": rule_iri, "label": "Простой семь дней", "rule": rule}])
        first = self.preview(red_rule=rule_iri, class_iri="https://example.org/bitrix24#ActiveDeal")
        self.assertIsNone(first["before_rule"])
        self.assertEqual(first["candidate_rule"], rule)
        self.assertEqual(first["before"]["active_deals"], first["after"]["active_deals"])
        self.assertEqual(first["after"]["red_deals_unknown_count"], 1)
        release = self.post("activate", {"preview_id": first["preview_id"]}).json()["release_id"]
        self.sha = save_text(self.directory, SLUG, source.replace("dash:inactivityDays 7", "dash:inactivityDays 30"), self.sha)
        self.assertEqual(self.schema()["red_rule"], rule)
        self.assertEqual(self.preview()["candidate_rule"], rule)
        standard = self.preview(red_rule="standard")
        self.assertEqual(standard["before_rule"], rule)
        self.assertIsNone(standard["candidate_rule"])
        current = self.post("activate", {"preview_id": standard["preview_id"]}).json()["release_id"]
        self.assertNotIn("red_rule", self.schema())
        self.assertEqual(self.post("rollback", {"expected_release": current, "target": release}).status_code, 200)
        self.assertEqual(self.schema()["red_rule"], rule)

    def test_inline_rule_validation_and_draft_cannot_override_the_assignment(self):
        rule = RollingInactivity(0, 12).as_dict()
        self.assertEqual(self.preview(red_rule=rule)["candidate_rule"], rule)
        for invalid in ({**rule, "min_age_days": True}, {**rule, "inactivity_days": 0},
                        {**rule, "inactivity_days": 366}, {**rule, "inactivity_days": 7.0},
                        {**rule, "sparql": "SELECT"}, "urn:crm-pulse:dashboard-class:Missing"):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.post("preview", {**self.draft(), "red_rule": invalid}).status_code, 422)
        self.sha = save_text(self.directory, SLUG, TTL + """
@prefix dash: <urn:crm-pulse:dashboard:> .
dash:saved-deals dash:redDealRule [ a dash:RollingDealInactivity ; dash:minAgeDays 0 ; dash:inactivityDays 1 ] .
""", self.sha)
        self.assertEqual(self.post("preview", {**self.draft(), "red_rule": "standard"}).status_code, 422)

    def test_agent_rule_with_explicit_card_date_is_selectable_despite_placeholder_class(self):
        rule_iri = "urn:crm-pulse:dashboard-class:RollingDealInactivity_20_10"
        unsupported_iri = "urn:crm-pulse:dashboard-class:UnsupportedDate"
        source = TTL.replace('owl:hasValue "P"', 'owl:hasValue "${STAGE_SEMANTIC_VALUE}"') + f"""
@prefix dash: <urn:crm-pulse:dashboard:> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
dash:RollingDealInactivity a owl:Class .
dash:activityDateProperty a owl:ObjectProperty .
dash:minAgeDays a owl:DatatypeProperty .
dash:inactivityDays a owl:DatatypeProperty .
<{rule_iri}> a dash:RollingDealInactivity ;
    rdfs:label "Красные сделки, возраст 20 и простой 10 суток"@ru ;
    dash:activityDateProperty b24:lastActivityTime ;
    dash:minAgeDays "20"^^xsd:integer ; dash:inactivityDays "10"^^xsd:integer .
<{unsupported_iri}> a dash:RollingDealInactivity ;
    dash:activityDateProperty b24:createdAt ;
    dash:minAgeDays 20 ; dash:inactivityDays 10 .
"""
        self.sha = save_text(self.directory, SLUG, source, self.sha)
        choices = self.post("classes", {"slug": SLUG, "source_sha": self.sha}).json()
        self.assertEqual([item["iri"] for item in choices["classes"]], ["https://example.org/bitrix24#ActiveDeal"])
        self.assertEqual([item["iri"] for item in choices["red_rules"]], [rule_iri])
        self.assertEqual(len(choices["issues"]), 2)
        self.assertIn('"P"', choices["issues"][0]["message"])
        self.assertIn("b24:lastActivityTime", choices["issues"][1]["message"])
        draft = {"class_iri": choices["classes"][0]["iri"]}
        self.assertEqual(self.preview(**draft, red_rule=rule_iri)["candidate_rule"], RollingInactivity(20, 10).as_dict())
        invalid = self.post("preview", {**self.draft(), **draft, "red_rule": unsupported_iri})
        self.assertEqual(invalid.status_code, 422)
        self.assertIn("b24:lastActivityTime", invalid.json()["error"])

    def test_event_rule_compiles_from_ontology_and_is_pinned_in_release(self):
        rule_iri = "urn:crm-pulse:dashboard-class:NoCalls"
        self.sha = save_text(self.directory, SLUG, TTL + f"""
@prefix dash: <urn:crm-pulse:dashboard:> .
<{rule_iri}> a dash:ActivityDealInactivity ;
    dash:minAgeDays 14 ; dash:inactivityDays 7 ; dash:eventKind "call" ;
    dash:linkMode "binding" ; dash:completedOnly true .
""", self.sha)
        expected = ActivityInactivity(14, 7, "call", "binding", True).as_dict()
        choices = self.post("classes", {"slug": SLUG, "source_sha": self.sha}).json()
        self.assertEqual(choices["red_rules"][0]["rule"], expected)
        self.assertEqual(self.preview(red_rule=expected)["candidate_rule"], expected)
        preview = self.preview(red_rule=rule_iri)
        self.assertEqual(preview["candidate_rule"], expected)
        self.assertEqual(self.post("activate", {"preview_id": preview["preview_id"]}).status_code, 200)
        self.assertEqual(self.schema()["red_rule"], expected)
        for field, value in (("event_kind", "unknown"), ("link_mode", "any_graph"), ("completed_only", 1)):
            self.assertEqual(self.post("preview", {**self.draft(), "red_rule": {**expected, field: value}}).status_code, 422)

    def test_leads_release_has_separate_history_and_generation(self):
        from tests.test_classified_leads import CLASSES, LEAD

        self.sha = save_text(self.directory, SLUG, TTL + CLASSES, self.sha)
        deal_preview = self.preview()
        deal_release = self.post("activate", {"preview_id": deal_preview["preview_id"]}).json()["release_id"]
        draft = {"page": "leads", "slug": SLUG, "source_sha": self.sha}
        choices = self.post("classes", draft).json()
        self.assertIn(str(LEAD), [item["iri"] for item in choices["reportable_lead"]])
        payload = {**draft, "category": "all", "conversion_class_iri": IRI, "lead_class_iri": str(LEAD)}
        preview = self.post("preview", payload).json()
        self.assertEqual(preview["before"]["created_30d"], 9)
        self.assertEqual(preview["after"]["created_30d"], 3)
        self.assertEqual(preview["after"]["conversion_sample_size"], 2)
        self.assertEqual(self.post("activate", {"preview_id": preview["preview_id"]}).status_code, 409)
        lead_release = self.post("activate", {"page": "leads", "preview_id": preview["preview_id"]}).json()["release_id"]
        schema = self.analytics.get("/api/dashboard-schema?page=leads").json()
        self.assertEqual(schema["generation"], lead_release)
        self.assertEqual(schema["classifications"]["reportable_lead"]["iri"], str(LEAD))
        self.assertEqual(self.schema()["generation"], deal_release)
        self.assertEqual(self.analytics.get(f"/api/lead-pulse?generation={deal_release}").status_code, 409)
        self.assertEqual(self.analytics.get(f"/api/lead-pulse?generation={lead_release}").json()["summary"]["created_30d"], 3)
        self.assertEqual(self.post("rollback", {"page": "leads", "target": deal_release,
                                               "expected_release": lead_release}).status_code, 409)
        self.assertEqual(self.post("rollback", {"page": "leads", "target": "bundled",
                                               "expected_release": lead_release}).status_code, 200)
        self.assertEqual(self.analytics.get("/api/dashboard-schema?page=leads").json()["generation"], 0)
        self.assertEqual(self.schema()["generation"], deal_release)

    def test_employees_release_scopes_all_endpoints_and_rolls_back_independently(self):
        from tests.test_classified_employees import USER, USER_CLASS

        self.sha = save_text(self.directory, SLUG, TTL + USER_CLASS, self.sha)
        source = {"page": "employees", "slug": SLUG, "source_sha": self.sha}
        choices = self.post("classes", source).json()
        self.assertEqual(choices["reportable_user"][1]["iri"], str(USER))
        draft = {**source, "category": "all", "user_class_iri": str(USER), "portfolio_class_iri": IRI,
                 "lead_class_iri": choices["reportable_lead"][0]["iri"],
                 "conversion_class_iri": choices["conversion_deal"][0]["iri"]}
        result = self.post("preview", draft)
        self.assertEqual(result.status_code, 200, result.text)
        preview = result.json()
        self.assertEqual((preview["before"]["journal_employees"], preview["after"]["journal_employees"]), (2, 1))
        self.assertEqual(preview["after"]["active_deals"], 2)
        wrong = self.post("activate", {"page": "leads", "preview_id": preview["preview_id"]})
        self.assertEqual(wrong.status_code, 409)
        release = self.post("activate", {"page": "employees", "preview_id": preview["preview_id"]}).json()["release_id"]
        schema = self.analytics.get("/api/dashboard-schema?page=employees").json()
        self.assertEqual(schema["generation"], release)
        with patch.object(analytics, "get_categories", return_value=[]):
            portfolio = self.analytics.get("/api/employee-portfolio", params={"generation": release}).json()
            self.assertEqual(portfolio["employees"][0]["active_deals"], 2)
            journal = self.analytics.get("/api/employee-recent-activities", params={"generation": release}).json()
        self.assertEqual(journal["employees"], [1])
        trend = self.analytics.get("/api/lead-employee-pulse", params={"generation": release, "as_of": portfolio["as_of"]})
        self.assertEqual(trend.status_code, 200, trend.text)
        self.assertEqual(trend.json()["as_of"], portfolio["as_of"])
        rollback = self.post("rollback", {"page": "employees", "target": "bundled", "expected_release": release})
        self.assertEqual(rollback.status_code, 200, rollback.text)
        self.assertEqual(self.analytics.get(f"/api/employee-portfolio?generation={release}").status_code, 409)
        self.assertEqual(self.analytics.get("/api/dashboard-schema?page=leads").json()["generation"], 0)

    def test_lead_sla_is_a_named_versioned_definition_and_can_return_to_standard(self):
        from tests.test_lead_response import RULE

        iri = "urn:crm-pulse:dashboard-class:LeadResponse"
        work_iri = "urn:crm-pulse:dashboard-class:WorkResponse"
        calendar = {"timezone": "Europe/Moscow", "holidays": ["2027-01-01"], "intervals": [
            {"weekday": 1, "start": "09:00", "end": "13:00"},
            {"weekday": 1, "start": "14:00", "end": "18:00"},
        ]}
        work_rule = {**RULE.as_dict(), "calendar": calendar}
        self.sha = save_text(self.directory, SLUG, TTL + f"""
@prefix dash: <urn:crm-pulse:dashboard:> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<{iri}> a dash:LeadResponseSla ; rdfs:label "Завершённый звонок"@ru ;
  dash:deadlineMinutes 120 ; dash:eventKind "call" ; dash:linkMode "either" ;
  dash:completedOnly true ; dash:direction "outgoing" .
<{work_iri}> a dash:LeadResponseSla ; rdfs:label "Рабочий SLA"@ru ;
  dash:deadlineMinutes 120 ; dash:eventKind "call" ; dash:linkMode "either" ;
  dash:completedOnly true ; dash:direction "outgoing" ; dash:workCalendar [
    a dash:WorkingCalendar ; dash:timeZone "Europe/Moscow" ;
    dash:workInterval [ dash:weekday 1 ; dash:startsAt "09:00" ; dash:endsAt "13:00" ],
                      [ dash:weekday 1 ; dash:startsAt "14:00" ; dash:endsAt "18:00" ] ;
    dash:holiday "2027-01-01"^^xsd:date
  ] .
""", self.sha)
        source = {"page": "leads", "slug": SLUG, "source_sha": self.sha}
        choices = self.post("classes", source).json()
        self.assertEqual({rule["iri"]: rule["rule"] for rule in choices["response_rules"]},
                         {iri: RULE.as_dict(), work_iri: work_rule})
        draft = {**source, "category": "all",
                 "lead_class_iri": choices["reportable_lead"][0]["iri"],
                 "conversion_class_iri": choices["conversion_deal"][0]["iri"]}
        invalid = self.post("preview", {**draft, "response_rule": {**RULE.as_dict(), "event_kind": "meeting"}})
        self.assertEqual(invalid.status_code, 422)
        with patch("services.analytics.leads_profile.read_lead_response", return_value={
            "summary": {"sla_met_count": 1, "sla_unknown_count": 2}, "red_leads": [],
        }) as read:
            response = self.post("preview", {**draft, "response_rule": iri})
            self.assertEqual(response.status_code, 200, response.text)
            preview = response.json()
            self.assertEqual(preview["candidate_response_rule"], RULE.as_dict())
            self.assertEqual(preview["after"]["sla_unknown_count"], 2)
            release = self.post("activate", {"page": "leads", "preview_id": preview["preview_id"]}).json()["release_id"]
            schema = self.analytics.get("/api/dashboard-schema?page=leads").json()
            self.assertEqual(schema["response_rule"], RULE.as_dict())
            self.assertEqual(self.analytics.get(f"/api/lead-pulse?generation={release}").json()["summary"]["sla_met_count"], 1)
            self.assertEqual(read.call_args.args[2], RULE)
            self.assertEqual(self.post("preview", draft).json()["candidate_response_rule"], RULE.as_dict())
            self.assertIsNone(self.post("preview", {**draft, "response_rule": "standard"}).json()["candidate_response_rule"])
            named = self.post("preview", {**draft, "response_rule": work_iri}).json()
            manual = self.post("preview", {**draft, "response_rule": work_rule}).json()
            self.assertEqual(named["candidate_response_rule"], work_rule)
            self.assertEqual(manual["candidate_response_rule"], work_rule)
            activated = self.post("activate", {"page": "leads", "preview_id": named["preview_id"]})
            self.assertEqual(activated.status_code, 200, activated.text)
            self.assertEqual(self.analytics.get("/api/dashboard-schema?page=leads").json()["response_rule"], work_rule)
            self.assertEqual(self.post("preview", draft).json()["candidate_response_rule"], work_rule)
            rolled_back = self.post("rollback", {"page": "leads", "target": release,
                                                  "expected_release": activated.json()["release_id"]})
            self.assertEqual(rolled_back.status_code, 200, rolled_back.text)
            self.assertEqual(self.analytics.get("/api/dashboard-schema?page=leads").json()["response_rule"], RULE.as_dict())

    def test_compare_sla_reads_saved_versions_and_one_coverage_without_activating(self):
        from services.analytics.activity_coverage import ActivityCoverage
        from tests.test_classified_leads import CLASSES, LEAD
        from tests.test_lead_response import RULE

        self.sha = save_text(self.directory, SLUG, TTL + CLASSES, self.sha)
        draft = {"page": "leads", "slug": SLUG, "source_sha": self.sha, "category": "all",
                 "lead_class_iri": str(LEAD), "conversion_class_iri": "https://example.org/bitrix24#ActiveDeal"}
        with patch("services.analytics.leads_profile.read_lead_response",
                   return_value={"summary": {}, "red_leads": []}):
            preview = self.post("preview", {**draft, "response_rule": RULE.as_dict()})
            self.assertEqual(preview.status_code, 200, preview.text)
            published = self.post("activate", {"page": "leads", "preview_id": preview.json()["preview_id"]})
            self.assertEqual(published.status_code, 200, published.text)
        release_id = published.json()["release_id"]
        rolled_back = self.post("rollback", {"page": "leads", "target": "bundled", "expected_release": release_id})
        self.assertEqual(rolled_back.status_code, 200, rolled_back.text)
        save_text(self.directory, SLUG, TTL, self.sha)
        payload = {"page": "leads", "first_release": release_id, "second_release": "bundled", "day": "2025-11-30"}
        coverage = ActivityCoverage(datetime(2025, 11, 1, tzinfo=timezone.utc),
                                    datetime(2025, 12, 1, tzinfo=timezone.utc), "test")
        with patch.object(dashboard_editor, "read_activity_coverage", return_value=coverage) as read_coverage, \
                patch.object(dashboard_editor, "compare_lead_sla", return_value=([{"sla_ratio": None}], [{"sla_ratio": 1}])) as compare:
            response = self.post("compare-sla", payload)
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()
            self.assertEqual(result["cohort"]["iri"], str(LEAD))
            self.assertEqual(result["as_of"], "2025-11-30T23:59:59.999999+00:00")
            self.assertEqual(result["series"][0]["rule"], RULE.as_dict())
            self.assertTrue(result["series"][1]["standard"])
            _, lead_class, first, second, as_of, used_coverage = compare.call_args.args
            self.assertEqual(lead_class.iri, LEAD)
            self.assertEqual(first, RULE)
            self.assertEqual(second.link_mode, "owner")
            self.assertEqual(as_of.isoformat(), result["as_of"])
            self.assertIs(used_coverage, coverage)
            self.assertGreater(read_coverage.call_args.args[1], coverage.through)
            self.assertEqual(self.post("compare-sla", payload, ADMIN).status_code, 403)
            self.assertEqual(self.post("compare-sla", {**payload, "page": "deals"}).status_code, 404)
            self.assertEqual(self.post("compare-sla", {**payload, "second_release": "f" * 64}).status_code, 404)
            self.assertEqual(self.post("compare-sla", {**payload, "second_release": release_id}).status_code, 400)
            self.assertEqual(self.post("compare-sla", {**payload, "day": "2025-02-29"}).status_code, 400)
            today = datetime.now(timezone.utc).date().isoformat()
            self.assertEqual(self.post("compare-sla", {**payload, "day": today}).status_code, 400)
            other_store = FixtureStore()
            other_store.graph_prefix = "urn:test:other:"
            with patch.object(dashboard_editor, "create_store_client", return_value=other_store):
                self.assertEqual(self.post("compare-sla", payload).status_code, 409)
            compare.assert_called_once()
        history = self.post("history", {"page": "leads"}).json()
        self.assertEqual(history["active_release"], rolled_back.json()["release_id"])
        self.assertEqual(len(history["history"]), 2)

    def test_permissions_source_staleness_and_competing_previews(self):
        draft = {"slug": SLUG, "source_sha": self.sha}
        self.assertEqual(self.post("classes", draft, ADMIN).status_code, 403)
        self.assertEqual(self.post("classes", draft, {**TRUSTED, "X-Authenticated-User": "auth-disabled"}).status_code, 403)
        self.assertEqual(self.post("classes", draft, {**TRUSTED, "X-Dashboard-Secret": "wrong"}).status_code, 403)
        self.assertEqual(self.post("classes", draft, {**TRUSTED, "Origin": "http://different.test"}).status_code, 403)
        first = self.preview()
        viewer = {**TRUSTED, "X-Authenticated-User": "another-user"}
        second = self.preview(viewer)
        payload = {"preview_id": first["preview_id"]}
        self.assertEqual(self.post("activate", payload, viewer).status_code, 409)
        result = self.post("activate", payload)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.post("activate", {"preview_id": second["preview_id"]}, viewer).status_code, 409)
        third = self.preview()
        save_text(self.directory, SLUG, TTL + "\n# newer revision", self.sha)
        self.assertEqual(self.post("activate", {"preview_id": third["preview_id"]}).status_code, 409)
        self.assertEqual(self.schema()["generation"], result.json()["release_id"])

    def test_managed_ontology_is_blocked_from_graphdb_publication(self):
        self.assertEqual(self.ontology.post(f"/api/ontologies/{SLUG}/publish",
                                           json={"expected_sha256": self.sha}, headers=TRUSTED).status_code, 401)
        with patch("ontology_admin.graph_request") as graph_request:
            response = self.ontology.post(f"/api/ontologies/{SLUG}/publish", json={"expected_sha256": self.sha}, headers=ADMIN)
        self.assertEqual(response.status_code, 409)
        graph_request.assert_not_called()
