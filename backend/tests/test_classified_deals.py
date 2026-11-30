import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient
from rdflib import Dataset, Graph, Literal, URIRef

from services.analytics import app as analytics
from services.analytics.activity_coverage import ActivityCoverage, read_activity_coverage
from services.analytics.classified_deals import EXPLICIT_DATASET, read_classified_deals
from services.analytics.dashboard_schema import B24, compile_deals_profile
from services.analytics.deal_risk import ActivityInactivity, RollingInactivity


PROFILE = """
@prefix app: <urn:crm-pulse:test:> .
@prefix b24: <https://example.org/bitrix24#> .
@prefix dash: <urn:crm-pulse:dashboard:> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
app:profile a dash:DealsProfile ; dash:activeDealClass app:ContractDeal .
app:ContractDeal a owl:Class ; rdfs:subClassOf b24:Deal ; rdfs:label "Согласование"@ru ;
    owl:equivalentClass [ owl:intersectionOf ( b24:Deal
        [ a owl:Restriction ; owl:onProperty b24:stageSemantic ; owl:hasValue "P" ]
        [ a owl:Restriction ; owl:onProperty b24:stageCode ; owl:hasValue "C1:CONTRACT" ]
    ) ] .
"""
REVISION = "c" * 64
AS_OF = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)


class FixtureStore:
    backend = "graphdb"
    graph_prefix = "urn:test:portal:"
    timeout = 1.0
    query_url = "http://rdf.test/repositories/demo"

    def __init__(self):
        self.dataset = Dataset()

    def select(self, query, *, explicit_only=False):
        assert explicit_only and EXPLICIT_DATASET in query
        rows = self.dataset.query(query.replace(EXPLICIT_DATASET, ""))
        return json.loads(rows.serialize(format="json"))["results"]["bindings"]

    def add(self, kind, entity, facts, *, graph_prefix=None):
        scope = graph_prefix if graph_prefix is not None else self.graph_prefix
        graph = self.dataset.graph(URIRef(f"{scope}{kind}:slice"))
        for field, value in facts.items():
            graph.add((entity, field, value if isinstance(value, URIRef) else Literal(value)))


class ClassifiedDealsChecks(unittest.TestCase):
    def setUp(self):
        self.profile = compile_deals_profile(Graph().parse(data=PROFILE, format="turtle"), REVISION)

    def test_custom_class_compiles_and_unsafe_or_unsupported_expressions_are_rejected(self):
        self.assertEqual(self.profile.schema["generation"], REVISION)
        self.assertEqual(dict(self.profile.active_deal.conditions), {B24.stageCode: "C1:CONTRACT", B24.stageSemantic: "P"})
        self.assertEqual(self.profile.active_deal.label, "Согласование")
        for source in (
            PROFILE.replace("b24:stageCode", "b24:title"),
            PROFILE.replace('"C1:CONTRACT"', '"C1:CONTRACT"@ru'),
            PROFILE.replace("owl:intersectionOf", "owl:unionOf"),
            PROFILE + 'app:profile owl:imports <https://example.com/external> .',
            PROFILE.replace('"C1:CONTRACT"', '"bad code"'),
        ):
            with self.subTest(source=source), self.assertRaises(ValueError):
                compile_deals_profile(Graph().parse(data=source, format="turtle"), REVISION)

    def test_deal_intersection_does_not_require_an_explicit_subclass_axiom(self):
        implicit = PROFILE.replace("rdfs:subClassOf b24:Deal ; ", "")
        typed = implicit.replace('"P"', '"P"^^<http://www.w3.org/2001/XMLSchema#string>')
        typed = typed.replace('"C1:CONTRACT"', '"C1:CONTRACT"^^<http://www.w3.org/2001/XMLSchema#string>')
        profile = compile_deals_profile(Graph().parse(data=typed, format="turtle"), REVISION)
        self.assertEqual(profile.active_deal, self.profile.active_deal)

        for source in (
            implicit.replace("owl:intersectionOf ( b24:Deal", "owl:intersectionOf ( b24:Lead"),
            implicit + "app:ContractDeal rdfs:subClassOf b24:Lead .",
        ):
            with self.subTest(source=source), self.assertRaises(ValueError):
                compile_deals_profile(Graph().parse(data=source, format="turtle"), REVISION)

    def test_kpi_red_list_and_distribution_use_the_same_scoped_class(self):
        store = FixtureStore()
        old = AS_OF - timedelta(days=15)
        deals = {}
        for index in range(1, 12):
            deal = deals[index] = URIRef(f"urn:test:deal:{index}")
            created = AS_OF - timedelta(hours=4) if index == 5 else old
            data = {B24.categoryCode: "2" if index == 11 else "1", B24.createdAt: created,
                    B24.stageSemantic: "S" if index == 10 else "P",
                    B24.stageCode: "OTHER" if index in {7, 8, 9} else "C1:CONTRACT",
                    B24.title: f"Deal {index}"}
            if index != 4:
                data[B24.lastActivityTime] = created
            store.add("deal", deal, data)
        store.add("deal", URIRef("urn:test:outside"), {B24.categoryCode: "1", B24.stageSemantic: "P",
                  B24.stageCode: "C1:CONTRACT"}, graph_prefix=store.graph_prefix + "fake:")
        store.add("activity", URIRef("urn:test:binding-late"),
                  {B24.bindingDeal: deals[2], B24.createdAt: old + timedelta(days=2)})
        store.add("activity", URIRef("urn:test:owner-late"),
                  {B24.owner: deals[3], B24.ownerTypeId: "2", B24.createdAt: old + timedelta(days=2)})
        person = URIRef("urn:test:user:one")
        store.add("activity", URIRef("urn:test:binding-early"),
                  {B24.bindingDeal: deals[6], B24.createdAt: old + timedelta(hours=1),
                   B24.subject: "First activity", B24.responsible: person})
        store.add("user", person, {B24.fullName: "Synthetic user"})
        store.add("activity", URIRef("urn:test:foreign-activity"),
                  {B24.bindingDeal: deals[6], B24.createdAt: old + timedelta(days=2)}, graph_prefix="urn:test:other:")

        classification = self.profile.active_deal
        summary = read_classified_deals(store, classification, "deals.kpi", "1", AS_OF)["summary"]
        self.assertEqual(summary, {"active_deals": 6, "created_24h": 1, "created_7d": 1,
                                   "created_30d": 6, "red_deals_count": 2})
        red = read_classified_deals(store, classification, "deals.red_deals", "1", AS_OF)["red_deals"]
        self.assertEqual([row["uri"] for row in red], [str(deals[1]), str(deals[6])])
        self.assertEqual(red[1]["title"], "Deal 6")
        self.assertEqual(red[1]["binding_activity_subject"], "First activity")
        self.assertEqual(red[1]["binding_activity_responsible"], "Synthetic user")
        distribution = read_classified_deals(store, classification, "deals.activity_distribution", "1", AS_OF)
        self.assertEqual(distribution["total_deals"], 6)
        self.assertEqual({bucket["key"]: bucket["deal_count"] for bucket in distribution["buckets"]},
                         {0: 1, 5: 0, 10: 0, 15: 4, 20: 0, 25: 0, 30: 0, None: 1})
        other = read_classified_deals(store, classification, "deals.kpi", "2", AS_OF)["summary"]
        self.assertEqual(other["active_deals"], 1)

    def test_data_route_checks_profile_revision_before_querying_and_rejects_unknown_blocks(self):
        with TestClient(analytics.app) as client, \
                patch.dict("os.environ", {"DASHBOARD_SCHEMA_ENABLED": "1"}), \
                patch.object(analytics, "load_deals_profile", return_value=self.profile), \
                patch.object(analytics, "create_store_client", return_value=FixtureStore()) as create:
            self.assertEqual(client.get("/api/dashboard-blocks/deals.kpi?generation=old").status_code, 409)
            self.assertEqual(client.get(f"/api/dashboard-blocks/deals.recent_activities?generation={REVISION}").status_code, 404)
            self.assertEqual(client.get(f"/api/dashboard-blocks/deals.kpi?generation={REVISION}&as_of=bad").status_code, 400)
            create.assert_not_called()
            result = client.get(f"/api/dashboard-blocks/deals.kpi?generation={REVISION}&project=7")
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["summary"]["active_deals"], 0)

    def test_rolling_rule_boundaries_incomplete_dates_and_cohort(self):
        store = FixtureStore()
        old = AS_OF - timedelta(days=14)
        cutoff = AS_OF - timedelta(days=7)
        deals = {
            "at-boundary": (cutoff, cutoff),
            "old": (old, old),
            "active": (old, cutoff + timedelta(seconds=1)),
            "recent": (cutoff + timedelta(seconds=1), None),
            "missing-last": (old, None),
            "missing-created": (None, old),
            "unusable": (old, "2026-11-10T10:00:00"),
            "invalid": (old, "broken"),
            "future": (old, AS_OF + timedelta(seconds=1)),
            "before-deal": (cutoff, old),
            "conflicting": (old, old),
            "outside": (old, old),
        }
        for name, (created, last) in deals.items():
            deal = URIRef(f"urn:test:deal:{name}")
            facts = {B24.categoryCode: "1", B24.stageSemantic: "P",
                     B24.stageCode: "OTHER" if name == "outside" else "C1:CONTRACT"}
            if created:
                facts[B24.createdAt] = created
            if last:
                facts[B24.lastActivityTime] = last
            store.add("deal", deal, facts)
        store.add("deal", URIRef("urn:test:deal:conflicting"), {B24.lastActivityTime: cutoff})
        store.add("deal", URIRef("urn:test:deal:old"), {B24.lastActivityTime: AS_OF}, graph_prefix="urn:test:outside:")
        rule = RollingInactivity(min_age_days=7, inactivity_days=7)
        summary = read_classified_deals(store, self.profile.active_deal, "deals.kpi", "1", AS_OF,
                                        red_rule=rule)["summary"]
        queue = read_classified_deals(store, self.profile.active_deal, "deals.red_deals", "1", AS_OF,
                                      red_rule=rule)["red_deals"]
        self.assertEqual(summary["active_deals"], 11)
        self.assertEqual(summary["red_deals_unknown_count"], 7)
        self.assertEqual(summary["red_deals_count"], len(queue))
        self.assertEqual([row["uri"] for row in queue], ["urn:test:deal:at-boundary", "urn:test:deal:old"])

    def test_activity_rule_reads_only_matching_facts_and_requires_coverage_to_prove_absence(self):
        store = FixtureStore()
        old = AS_OF - timedelta(days=15)
        cutoff = AS_OF - timedelta(days=7)
        for number in range(1, 13):
            created = AS_OF - timedelta(days={10: 2, 12: 5}.get(number, 15))
            store.add("deal", URIRef(f"urn:test:deal:{number}"), {B24.categoryCode: "1",
                      B24.stageSemantic: "P", B24.stageCode: "C1:CONTRACT", B24.createdAt: created})

        def activity(number, *, date=cutoff, kind="2", completed="Y", relation="binding", foreign=False):
            deal = URIRef(f"urn:test:deal:{number}")
            links = {B24.bindingDeal: deal} if relation == "binding" else {B24.owner: deal, B24.ownerTypeId: 2}
            facts = {**links, B24.createdAt: date, B24.typeId: kind, B24.completed: completed}
            store.add("activity", URIRef(f"urn:test:event:{number}"), {k: v for k, v in facts.items() if v is not None},
                      graph_prefix="urn:test:foreign:" if foreign else None)

        activity(2)
        activity(3, date=AS_OF, kind=1, completed=True, relation="owner")
        activity(4, completed="N")
        activity(5, kind="4")
        activity(6, kind=None)
        activity(7, foreign=True)
        activity(8, date="bad timestamp")
        activity(9, date=cutoff - timedelta(seconds=1))
        activity(11)
        store.add("activity", URIRef("urn:test:event:11"), {B24.completed: "N"})
        rule = ActivityInactivity(4, 7, "call_or_meeting", "either", True)

        def read(block, coverage=None, red_rule=rule):
            return read_classified_deals(store, self.profile.active_deal, block, "1", AS_OF,
                                         red_rule=red_rule, coverage=coverage)

        uncertain = read("deals.kpi")
        self.assertEqual(uncertain["summary"]["red_deals_count"], 0)
        self.assertEqual(uncertain["summary"]["red_deals_unknown_count"], 9)
        self.assertEqual(uncertain["coverage_revision"], "unverified")
        covered = ActivityCoverage(cutoff, AS_OF, "a" * 64)
        summary = read("deals.kpi", covered)
        queue = read("deals.red_deals", covered)["red_deals"]
        self.assertTrue(summary["activity_coverage_verified"])
        self.assertEqual(summary["summary"]["red_deals_unknown_count"], 3)
        self.assertEqual(summary["summary"]["red_deals_count"], len(queue))
        self.assertEqual({row["uri"] for row in queue}, {f"urn:test:deal:{index}" for index in (1, 4, 5, 7, 9, 12)})
        partial = ActivityCoverage(cutoff + timedelta(days=1), AS_OF, "b" * 64)
        self.assertFalse(read("deals.kpi", partial)["activity_coverage_verified"])
        self.assertEqual([row["uri"] for row in read("deals.red_deals", partial)["red_deals"]], ["urn:test:deal:12"])
        owner_calls = read("deals.red_deals", covered, ActivityInactivity(4, 7, "call", "owner", True))["red_deals"]
        self.assertIn("urn:test:deal:2", [row["uri"] for row in owner_calls])
        self.assertIn("urn:test:deal:3", [row["uri"] for row in owner_calls])

    def test_activity_coverage_loads_only_valid_matching_projection_and_never_extends_the_window(self):
        store = FixtureStore()
        start = AS_OF - timedelta(days=30)
        through = AS_OF - timedelta(minutes=1)
        data = {"version": 1, "query_url": store.query_url, "graph_prefix": store.graph_prefix,
                "covered_from": start.isoformat(), "covered_through": through.isoformat()}
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "activity-coverage.json"
            with patch.dict("os.environ", {"DASHBOARD_ACTIVITY_COVERAGE_FILE": str(path)}):
                self.assertIsNone(read_activity_coverage(store, AS_OF))
                path.write_text(json.dumps(data))
                first = read_activity_coverage(store, AS_OF)
                self.assertEqual(first.evaluation_time(AS_OF), through)
                self.assertEqual(first.evaluation_time(AS_OF + timedelta(minutes=5)), AS_OF + timedelta(minutes=5))
                for changes in ({"query_url": "http://other"}, {"graph_prefix": "urn:other:"},
                                {"version": True}, {"covered_from": "2026-11-01T00:00:00"},
                                {"covered_through": (AS_OF + timedelta(seconds=1)).isoformat()},
                                {"covered_from": AS_OF.isoformat()}):
                    path.write_text(json.dumps({**data, **changes}))
                    self.assertIsNone(read_activity_coverage(store, AS_OF), changes)

    def test_activity_queue_pins_time_and_coverage_revision(self):
        event_source = PROFILE + """
app:profile dash:redDealRule [ a dash:ActivityDealInactivity ;
    dash:minAgeDays 4 ; dash:inactivityDays 7 ; dash:eventKind "call" ; dash:linkMode "either" ; dash:completedOnly true ] .
"""
        profile = compile_deals_profile(Graph().parse(data=event_source, format="turtle"), REVISION)
        now = datetime.now(timezone.utc)
        coverage = ActivityCoverage(now - timedelta(days=40), now - timedelta(seconds=3), "a" * 64)
        store = FixtureStore()
        store.add("deal", URIRef("urn:test:deal:one"), {B24.categoryCode: "1", B24.stageSemantic: "P",
                  B24.stageCode: "C1:CONTRACT", B24.createdAt: now - timedelta(days=30)})
        with TestClient(analytics.app) as client, patch.dict("os.environ", {"DASHBOARD_SCHEMA_ENABLED": "1"}), \
                patch.object(analytics, "load_deals_profile", return_value=profile), \
                patch.object(analytics, "create_store_client", return_value=store), \
                patch.object(analytics, "read_activity_coverage", return_value=coverage) as reader:
            kpi = client.get("/api/dashboard-blocks/deals.kpi", params={"generation": REVISION}).json()
            self.assertEqual(kpi["as_of"], coverage.through.isoformat())
            self.assertEqual(kpi["coverage_revision"], coverage.revision)
            queue = "/api/dashboard-blocks/deals.red_deals"
            params = {"generation": REVISION, "as_of": kpi["as_of"], "coverage_rev": kpi["coverage_revision"]}
            self.assertEqual(client.get(queue, params=params).status_code, 200)
            reader.return_value = None
            self.assertEqual(client.get(queue, params=params).status_code, 409)
