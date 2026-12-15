import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from rdflib import Dataset, Literal, Namespace, URIRef, XSD
from rdflib.plugins.sparql.operators import register_custom_function, unregister_custom_function


B24 = Namespace("https://example.org/bitrix24#")
PREFIX = "urn:fixture:cards:"
NOW = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
PERIOD = {"date_from": "2026-11-30T12:00:00Z", "date_to": "2026-12-10T12:00:00Z"}


def response_query():
    text = (Path(__file__).parents[1] / "resources/employee-lead-response.rq").read_text()
    return (text.replace("__LEAD_PREFIX__", Literal(PREFIX + "lead:").n3())
            .replace("__ACTIVITY_PREFIX__", Literal(PREFIX + "activity:").n3())
            .replace("__EMPLOYEE_SELECTOR__", 'GRAPH ?employee_graph { ?employee b24:lastName "Шульгин" . } '
                     f'FILTER(STRSTARTS(STR(?employee_graph), "{PREFIX}user:"))'))


def executed_response_query():
    query = response_query().replace('GRAPH ?employee_graph',
                                    'VALUES ?employee { <https://example.org/bitrix24/user/42> } GRAPH ?employee_graph')
    return query.replace('VALUES (?period_start ?period_end) {\n        ({{date_from}}^^xsd:dateTime {{date_to}}^^xsd:dateTime)\n      }',
                         'BIND(NOW() AS ?period_end)\n      BIND(?period_end - "P10D"^^xsd:dayTimeDuration AS ?period_start)')


class EmployeeResponseMetricTests(unittest.TestCase):
    def test_agent_executed_query_uses_the_card_period_and_preserves_fixed_employee(self):
        from mcp.employee_card_response import describe_response_query, execute_response_query
        from mcp.safe_sparql import SafeQueryError
        query = executed_response_query()
        self.assertNotIn("{{date_from}}", query)
        info = describe_response_query(query, "42")
        self.assertEqual(info["employee_identity"], {"iri": "https://example.org/bitrix24/user/42"})
        self.assertEqual(info["parameters"], {"date_from": "dateTime", "date_to": "dateTime"})
        self.assertEqual(info["period_origin"], "query")
        commented = describe_response_query(query + "\n# Параметры рецепта: {{date_from}} {{date_to}}", "42")
        self.assertEqual(commented["period_origin"], "query")
        self.add_lead("old", NOW - timedelta(days=8), [30])
        self.add_lead("recent", NOW - timedelta(days=1), [90])
        result = execute_response_query(query, "42", {**PERIOD, "date_from": "2026-12-05T00:00:00Z"},
                                        as_of=NOW, transport=self.select)
        self.assertEqual(result["bindings"][0]["response_minutes"], 90)
        for invalid, employee in ((query, "73"), (query.replace(' - "P10D"', ' + "P10D"'), "42"),
                                  (query.replace('BIND(NOW() AS ?as_of)', 'BIND(NOW() AS ?period_end) BIND(NOW() AS ?as_of)'), "42")):
            with self.assertRaises(SafeQueryError):
                describe_response_query(invalid, employee)

    def test_documented_query_and_card_compile_for_both_period_forms(self):
        from mcp.employee_card_response import describe_response_query
        from ontology_admin import parse_ttl
        from services.ontology.employee_card_schema import read_identity, compile_card
        root = Path(__file__).parents[2]
        query = (root / "docs/examples/employee-response-query.rq").read_text()
        ttl = (root / "docs/examples/dashboard-employee-response-shulgin.ttl").read_text()
        with patch.dict("os.environ", {"GRAPH_PREFIX": "urn:bitrix24:entity:garpix-bitrix24-ru-v2-parallel:"}):
            info = describe_response_query(query, "42")
            query_id = "1" * 32
            info.update(id=query_id, revision="b" * 64, title="Средняя реакция")
            graph = parse_ttl(ttl, "dashboard-employee-response-shulgin")
            card, _ = read_identity(graph)
            result = compile_card(graph, card, {"iri": "https://example.org/bitrix24/user/42", "label": "Шульгин"}, lambda *args: info)
            self.assertEqual(len(result["sources"]), 2)
            self.assertEqual(result["sources"][0]["period"], {"kind": "relative", "days": 10})
            self.assertEqual(result["sources"][1]["period"]["kind"], "absolute")
            self.assertEqual(result["blocks"][0]["format"], "minutes")

    def test_public_synthetic_check_allows_only_required_pure_time_functions(self):
        from mcp.safe_sparql import build_synthetic_select, SafeQueryError
        query = response_query().replace("{{date_from}}", '"2026-11-30T12:00:00Z"').replace("{{date_to}}", '"2026-12-10T12:00:00Z"')
        generated, _ = build_synthetic_select(query)
        self.assertIn("asMillis", generated)
        with self.assertRaises(SafeQueryError):
            build_synthetic_select(query.replace("ofn:asMillis", "ofn:eval"))

    def setUp(self):
        self.dataset = Dataset()
        self.env = patch.dict("os.environ", {"RDF_URL": "http://fixture", "GRAPHDB_REPOSITORY": "cards",
                              "GRAPH_PREFIX": PREFIX, "MCP_SAFE_SPARQL_POLICY_JSON": ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.fn = URIRef("http://www.ontotext.com/sparql/functions/asMillis")
        def as_millis(duration):
            from rdflib.plugins.sparql.sparql import SPARQLError
            if not isinstance(duration, Literal) or not isinstance(duration.toPython(), timedelta):
                raise SPARQLError("Expected a duration")
            return Literal(int(duration.toPython().total_seconds() * 1000))
        register_custom_function(self.fn, as_millis)
        self.addCleanup(unregister_custom_function, self.fn)

    def add_lead(self, key, created, minutes=None, employee="42"):
        lead = URIRef(f"urn:fixture:lead:{key}")
        user = URIRef(f"https://example.org/bitrix24/user/{employee}")
        graph = self.dataset.graph(URIRef(PREFIX + "lead:" + key))
        graph.add((lead, B24.createdAt, Literal(created, datatype=XSD.dateTime)))
        graph.add((lead, B24.assignedTo, user))
        self.dataset.graph(URIRef(PREFIX + "user:" + employee)).add((user, B24.lastName, Literal("Шульгин")))
        for i, minute in enumerate(minutes or []):
            activity = URIRef(f"urn:fixture:activity:{key}:{i}")
            ag = self.dataset.graph(URIRef(PREFIX + f"activity:{key}:{i}"))
            ag.add((activity, B24.bindingLead, lead))
            ag.add((activity, B24.createdAt, Literal(created + timedelta(minutes=minute), datatype=XSD.dateTime)))
        return lead

    def select(self, query):
        query = query.replace("FROM <http://www.ontotext.com/disable-sameAs>", "")
        data = self.dataset.query(query).serialize(format="json")
        return json.loads(data)["results"]["bindings"], len(data)

    def test_metric_averages_first_activity_per_lead_and_counts_unanswered(self):
        from mcp.employee_card_response import execute_response_query, describe_response_query
        self.add_lead("one", NOW - timedelta(days=8), [-1, 30, 120])
        self.add_lead("two", NOW - timedelta(days=7), [90])
        self.add_lead("unanswered", NOW - timedelta(days=6))
        self.add_lead("outside", NOW - timedelta(days=11), [1000])
        self.add_lead("end", NOW, [0])
        self.add_lead("foreign", NOW - timedelta(days=5), [1000], employee="73")
        info = describe_response_query(response_query(), "42")
        self.assertEqual(info["columns"]["response_minutes"], "number")
        self.assertEqual(info["parameters"], {"date_from": "dateTime", "date_to": "dateTime"})
        result = execute_response_query(response_query(), "42", PERIOD, as_of=NOW, transport=self.select)
        self.assertEqual(result["bindings"], [{"response_minutes": 60.0, "sample_size": 2,
                                               "cohort_size": 3, "unanswered_count": 1}])

    def test_empty_average_is_null_but_zero_reaction_is_zero(self):
        from mcp.employee_card_response import execute_response_query
        self.add_lead("unanswered", NOW - timedelta(days=1))
        result = execute_response_query(response_query(), "42", PERIOD, as_of=NOW, transport=self.select)
        self.assertIsNone(result["bindings"][0]["response_minutes"])
        self.assertEqual(result["bindings"][0]["unanswered_count"], 1)
        self.add_lead("instant", NOW - timedelta(days=2), [0])
        result = execute_response_query(response_query(), "42", PERIOD, as_of=NOW, transport=self.select)
        self.assertEqual(result["bindings"][0]["response_minutes"], 0)
        self.assertEqual(result["bindings"][0]["sample_size"], 1)

    def test_period_changes_the_cohort_and_invalid_scope_never_runs(self):
        from mcp.employee_card_response import execute_response_query, describe_response_query
        from mcp.safe_sparql import SafeQueryError
        self.add_lead("old", NOW - timedelta(days=8), [30])
        self.add_lead("recent", NOW - timedelta(days=1), [90])
        result = execute_response_query(response_query(), "42", {**PERIOD, "date_from": "2026-12-05T00:00:00Z"},
                                        as_of=NOW, transport=self.select)
        self.assertEqual(result["bindings"][0]["response_minutes"], 90)
        for query in (response_query().replace(PREFIX, "urn:foreign:"),
                      response_query().replace("MIN(?activity_at)", "MAX(?activity_at)"),
                      response_query().replace("b24:assignedTo", "b24:responsible")):
            with self.assertRaises(SafeQueryError):
                describe_response_query(query, "42")
        for period in ({"date_from": PERIOD["date_to"], "date_to": PERIOD["date_from"]},
                       {**PERIOD, "date_from": "2026-12-01T10:00:00"}):
            with self.assertRaises(SafeQueryError):
                execute_response_query(response_query(), "42", period, as_of=NOW,
                                       transport=lambda _: self.fail("Invalid period reached RDF"))
