import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from rdflib import Graph, URIRef

from services.analytics.activity_coverage import ActivityCoverage
from services.analytics.deal_classification import B24, compile_lead_classification
from services.analytics.lead_response import (LeadObservation, ResponseContext, compare_lead_sla,
                                              read_lead_response, response_status)
from services.analytics.lead_response_rule import LeadResponseRule
from services.analytics.sla_calendar import WorkCalendar, WorkDeadlineIndex
from tests.test_classified_leads import CLASSES, LEAD, NOW, LeadStore


RULE = LeadResponseRule(120, "call", "either", True, "outgoing")


class LeadResponseChecks(unittest.TestCase):
    def test_status_uses_inclusive_deadline_and_independent_coverage(self):
        created = NOW - timedelta(hours=4)
        deadline = created + RULE.duration
        lead = LeadObservation("urn:test:lead", created, True, False, False, deadline=deadline)
        coverage = ActivityCoverage(created, deadline, "test")
        self.assertEqual(response_status(lead, deadline - timedelta(seconds=1), coverage), "open")
        self.assertEqual(response_status(lead, deadline, coverage), "breached")
        self.assertEqual(response_status(lead, NOW, None), "unknown")
        lead.first = deadline + timedelta(seconds=1)
        self.assertEqual(response_status(lead, NOW, None), "unknown")
        lead.ambiguous = deadline
        self.assertEqual(response_status(lead, NOW, coverage), "unknown")
        lead.first = deadline
        self.assertEqual(response_status(lead, NOW, None), "met")
        for field, value in (("deadline_minutes", True), ("deadline_minutes", 0), ("event_kind", "any")):
            with self.assertRaises(ValueError):
                LeadResponseRule.from_dict({**RULE.as_dict(), field: value})

    def test_one_definition_controls_kpi_trend_and_queue(self):
        store = LeadStore()
        created = NOW - timedelta(days=2)
        leads = {}
        for name in ("target", "late", "missing", "ambiguous", "duplicate-fields", "converted", "linked", "other", "open"):
            lead = leads[name] = URIRef(f"urn:test:lead:{name}")
            store.add("lead", lead, {B24.createdAt: NOW - timedelta(hours=1) if name == "open" else created,
                                     B24.statusCode: "NEW",
                                     B24.sourceCode: "PHONE" if name == "other" else "WEB", B24.title: name})
        store.add("lead:status-copy", leads["converted"], {B24.statusCode: "CONVERTED"})
        store.add("deal", URIRef("urn:test:deal:lost"), {B24.originLead: leads["linked"], B24.stageSemantic: "F"})

        def event(name, minutes, extras=None, *, foreign=False):
            uri = URIRef(f"urn:test:activity:{name}:{minutes}")
            fields = {B24.bindingLead: leads[name], B24.owner: leads[name], B24.ownerTypeId: "1",
                      B24.createdAt: created + timedelta(minutes=minutes), B24.typeId: "2",
                      B24.completed: "Y", B24.direction: "2", **(extras or {})}
            store.add("activity", uri, {key: value for key, value in fields.items() if value is not None},
                      graph_prefix="urn:test:foreign:" if foreign else None)
            return uri

        event("target", 40, {B24.direction: "1"})
        event("target", 60, {B24.completed: "N"})
        event("target", 120)
        event("late", 121)
        event("ambiguous", 100, {B24.direction: None})
        event("duplicate-fields", 90)
        store.add("activity", URIRef("urn:test:activity:duplicate-fields:90"), {B24.completed: "N"})
        event("missing", 20, foreign=True)
        lead_class = compile_lead_classification(Graph().parse(data=CLASSES, format="turtle"), LEAD)
        all_covered = ActivityCoverage(created, NOW, "test")

        def run(activities=None, deal_links=None):
            return read_lead_response(store, lead_class, RULE, ResponseContext(NOW, activities, deal_links))

        no_coverage = run()
        self.assertEqual(no_coverage["summary"]["created_30d"], 8)
        self.assertEqual(no_coverage["summary"]["sla_eligible_count"], 7)
        self.assertEqual(no_coverage["summary"]["sla_met_count"], 1)
        self.assertEqual(no_coverage["summary"]["sla_unknown_count"], 6)
        self.assertIsNone(no_coverage["summary"]["sla_ratio"])
        self.assertEqual(no_coverage["summary"]["response_sample_size"], 0)
        self.assertFalse(no_coverage["red_leads"])

        activities_only = run(all_covered)
        self.assertEqual(activities_only["summary"]["sla_unknown_count"], 2)
        self.assertEqual(activities_only["summary"]["response_sample_size"], 2)
        self.assertFalse(activities_only["red_leads"])
        verified = run(all_covered, all_covered)
        self.assertEqual(verified["summary"]["red_count"], 2)
        self.assertEqual({row["title"] for row in verified["red_leads"]}, {"late", "missing"})
        self.assertEqual(verified["summary"]["red_unknown_count"], 2)
        self.assertEqual(verified["response_trend"][-1]["sla_unknown_count"], 2)
        self.assertEqual(verified["response_trend"][-1]["sla_met_count"], 1)

    def test_sla_ratio_uses_only_matured_cohort_when_fully_known(self):
        created = NOW - timedelta(hours=5)
        store = LeadStore()
        answered = URIRef("urn:test:lead:answered")
        for uri, start in ((answered, created), (URIRef("urn:test:lead:missed"), created),
                           (URIRef("urn:test:lead:new"), NOW - timedelta(hours=1))):
            store.add("lead", uri, {B24.createdAt: start, B24.statusCode: "NEW"})
        store.add("activity", URIRef("urn:test:activity:one"),
                  {B24.bindingLead: answered, B24.createdAt: created + timedelta(minutes=45)})
        rule = LeadResponseRule(120, "any", "binding", False, "any")
        coverage = ActivityCoverage(created, NOW, "test")
        result = read_lead_response(store, None, rule, ResponseContext(NOW, coverage, coverage))
        self.assertEqual(result["summary"]["sla_ratio"], 0.5)
        self.assertEqual(result["summary"]["sla_eligible_count"], 2)
        self.assertEqual(result["summary"]["average_response_minutes"], 45)

    def test_calendar_changes_maturity_eligibility_and_breach_coverage_together(self):
        created = datetime.fromisoformat("2026-11-27T13:15:00+00:00")
        deadline = datetime.fromisoformat("2026-12-01T07:15:00+00:00")
        before_deadline = deadline - timedelta(seconds=1)
        now = deadline + timedelta(days=1)
        calendar = WorkCalendar.from_dict({
            "timezone": "Europe/Moscow",
            "intervals": [{"weekday": day, "start": "09:00", "end": "17:00"} for day in range(1, 6)],
            "holidays": ["2026-11-30"],
        })
        rule = LeadResponseRule(120, "any", "binding", False, "any", calendar)
        store = LeadStore()
        for name in ("early", "exact", "late"):
            lead = URIRef(f"urn:test:lead:{name}")
            store.add("lead", lead, {B24.createdAt: created, B24.statusCode: "NEW", B24.title: name})
            event_date = {"early": created + timedelta(days=1), "exact": deadline,
                          "late": deadline + timedelta(seconds=1)}[name]
            store.add("activity", URIRef(f"urn:test:activity:{name}"),
                      {B24.bindingLead: lead, B24.createdAt: event_date})
        linked_coverage = ActivityCoverage(created, now, "links")
        short_coverage = ActivityCoverage(created, before_deadline, "short")
        unknown = read_lead_response(store, None, rule, ResponseContext(now, short_coverage, linked_coverage))
        self.assertEqual(unknown["summary"]["sla_unknown_count"], 1)
        self.assertEqual(unknown["summary"]["sla_met_count"], 2)
        self.assertFalse(unknown["red_leads"])
        activities = ActivityCoverage(created, deadline, "full")
        confirmed = read_lead_response(store, None, rule, ResponseContext(now, activities, linked_coverage))
        self.assertEqual(confirmed["summary"]["sla_ratio"], 2 / 3)
        self.assertEqual([row["title"] for row in confirmed["red_leads"]], ["late"])
        self.assertEqual(confirmed["response_trend"][-3]["sla_eligible_count"], 0)
        self.assertEqual(confirmed["response_trend"][-2]["sla_eligible_count"], 3)
        self.assertEqual(confirmed["response_trend"][-1]["sla_ratio"], 2 / 3)

    def test_calendar_skips_breaks_and_handles_gap_and_repeated_hour(self):
        zone = "Europe/Berlin"

        def find_deadline(created, hours, intervals):
            calendar = WorkCalendar.from_dict({"timezone": zone, "intervals": intervals, "holidays": []})
            index = WorkDeadlineIndex(calendar, created, created + timedelta(days=1))
            return index.deadline(created, timedelta(hours=hours)).isoformat()

        friday = datetime.fromisoformat("2026-11-27T10:00:00+00:00")
        split = [{"weekday": 5, "start": "09:00", "end": "12:00"},
                 {"weekday": 5, "start": "13:00", "end": "18:00"}]
        self.assertEqual(find_deadline(friday, 3, split), "2026-11-27T14:00:00+00:00")
        spring = datetime.fromisoformat("2026-03-29T00:00:00+00:00")
        autumn = datetime.fromisoformat("2026-10-24T23:00:00+00:00")
        overnight = [{"weekday": 7, "start": "01:00", "end": "04:00"}]
        self.assertEqual(find_deadline(spring, 2, overnight), "2026-03-29T02:00:00+00:00")
        self.assertEqual(find_deadline(autumn, 3, overnight), "2026-10-25T02:00:00+00:00")
        gap = [{"weekday": 7, "start": "02:15", "end": "04:00"}]
        self.assertEqual(find_deadline(spring, 1, gap), "2026-03-29T02:00:00+00:00")
        repeated = [{"weekday": 7, "start": "02:00", "end": "02:30"}]
        self.assertEqual(find_deadline(autumn, 0.5, repeated), "2026-10-25T00:30:00+00:00")

    def test_comparison_uses_one_cohort_and_shared_read_for_different_event_links(self):
        created = datetime.fromisoformat("2026-11-27T13:15:00+00:00")
        deadline = datetime.fromisoformat("2026-12-01T07:15:00+00:00")
        as_of = deadline + timedelta(hours=1)
        store = LeadStore()
        for name, source, first, link in (
            ("owner", "WEB", created + timedelta(minutes=45), B24.owner),
            ("binding", "WEB", deadline, B24.bindingLead),
            ("future", "WEB", as_of + timedelta(seconds=1), B24.bindingLead),
            ("other", "PHONE", deadline, B24.bindingLead),
        ):
            lead = URIRef(f"urn:test:lead:{name}")
            store.add("lead", lead, {B24.createdAt: created, B24.sourceCode: source})
            store.add("activity", URIRef(f"urn:test:activity:{name}"),
                      {link: lead, B24.ownerTypeId: "1", B24.createdAt: first})
        cls = compile_lead_classification(Graph().parse(data=CLASSES, format="turtle"), LEAD)
        elapsed = LeadResponseRule(120, "any", "owner", False, "any")
        calendar = WorkCalendar.from_dict({
            "timezone": "Europe/Moscow",
            "intervals": [{"weekday": day, "start": "09:00", "end": "17:00"} for day in range(1, 6)],
            "holidays": ["2026-11-30"],
        })
        working = LeadResponseRule(120, "any", "either", False, "any", calendar)
        coverage = ActivityCoverage(created, as_of + timedelta(days=1), "verified")

        with patch.object(store, "select", wraps=store.select) as select:
            baseline, candidate = compare_lead_sla(store, cls, elapsed, working, as_of, coverage)
        self.assertEqual(select.call_count, 2)
        self.assertEqual([point["date"] for point in baseline], [point["date"] for point in candidate])
        self.assertEqual(len(baseline), 90)
        self.assertEqual(baseline[-1]["sla_ratio"], 1 / 3)
        self.assertEqual(candidate[-1]["sla_ratio"], 2 / 3)
        self.assertEqual(baseline[-2]["sla_eligible_count"], 3)
        self.assertEqual(candidate[-2]["sla_eligible_count"], 0)
        for rule, points in ((elapsed, baseline), (working, candidate)):
            self.assertEqual(read_lead_response(store, cls, rule, ResponseContext(as_of, coverage))["response_trend"], points)
        short_coverage = ActivityCoverage(created, deadline - timedelta(seconds=1), "partial")
        baseline, candidate = compare_lead_sla(store, cls, elapsed, working, as_of, short_coverage)
        self.assertEqual(baseline[-1]["sla_ratio"], 1 / 3)
        self.assertEqual(candidate[-1]["sla_met_count"], 2)
        self.assertEqual(candidate[-1]["sla_unknown_count"], 1)
        self.assertIsNone(candidate[-1]["sla_ratio"])

    def test_invalid_calendar_definitions_are_rejected(self):
        slot = {"weekday": 1, "start": "09:00", "end": "18:00"}
        valid = {"timezone": "Europe/Moscow", "intervals": [slot], "holidays": []}
        for patch in (
            {"timezone": "../Europe/Moscow"}, {"timezone": "Fake/Zone"},
            {"intervals": []}, {"intervals": [{**slot, "weekday": True}]},
            {"intervals": [{**slot, "end": "08:00"}]}, {"intervals": [slot, {**slot, "start": "10:00"}]},
            {"holidays": ["2027-02-29"]}, {"holidays": ["2027-01-01T00:00:00"]},
        ):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                LeadResponseRule.from_dict({**RULE.as_dict(), "calendar": {**valid, **patch}})
