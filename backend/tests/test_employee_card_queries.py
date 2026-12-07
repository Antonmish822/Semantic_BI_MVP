import hashlib
import json
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from rdflib import Dataset, Literal, Namespace, RDF, URIRef, XSD

import agent_service
from mcp.mcp_server import MCPHandler
from query_library import delete_published_query, publish_query


B24 = Namespace("https://example.org/bitrix24#")
GRAPH = "urn:fixture:cards"
SECRET = "internal-test-" * 3
MCP_SECRET = "mcp-internal-test-" * 2
QUERY = """
PREFIX b24: <https://example.org/bitrix24#>
SELECT (COUNT(DISTINCT ?activity) AS ?total)
WHERE {
  ?activity a b24:Activity .
  ?activity b24:responsible {{employee_id}} .
}
"""
FIXED_ROWS = """
PREFIX b24: <https://example.org/bitrix24#>
SELECT ?activity ?activityDate ?subject ?lead ?leadTitle
WHERE {
  ?activity a b24:Activity .
  ?activity b24:bindingLead ?lead .
  ?activity b24:createdAt ?activityDate .
  OPTIONAL { ?activity b24:subject ?subject . }
  ?lead a b24:Lead .
  ?lead b24:assignedTo ?employee .
  OPTIONAL { ?lead b24:title ?leadTitle . }
  VALUES ?employee { <https://example.org/bitrix24/user/42> }
}
ORDER BY DESC(?activityDate)
LIMIT 10
"""


class EmployeeCardQueryChecks(unittest.TestCase):
    def test_metric_period_parameters_cross_private_agent_mcp_contract(self):
        from tests.test_employee_card_response import response_query, PERIOD
        query_id = publish_query(self.catalog, "Средняя реакция", "", response_query())["id"]
        with patch.dict("os.environ", {"RDF_URL": "http://fixture", "GRAPHDB_REPOSITORY": "cards",
                                       "GRAPH_PREFIX": "urn:fixture:cards:"}):
            prepared = self.request("prepare", query_id, {"employee_id": "42"})
            self.assertEqual(prepared.status_code, 200, prepared.text)
            info = prepared.json()
            self.assertEqual(info["nullable_columns"], ["response_minutes"])
            payload = {"employee_id": "42", "revision": info["revision"], "projection_id": info["projection_id"], "parameters": PERIOD}
            result = {"status": "ok", "columns": info["columns"], "projection_id": info["projection_id"],
                      "bindings": [{"response_minutes": 60, "sample_size": 2, "cohort_size": 3, "unanswered_count": 1}],
                      "truncated": False, "effective_limit": 1}
            with patch("mcp.mcp_server.execute_response_query", return_value=result) as execute:
                response = self.request("execute", query_id, payload)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(execute.call_args.args[2], PERIOD)
                self.assertEqual(execute.call_args.args[1], "42")
                self.assertEqual(self.request("execute", query_id, {**payload, "parameters": {}}).status_code, 422)

    def test_repository_aggregate_uses_entity_graph_classes_without_stored_rdf_types(self):
        prefix = "urn:fixture:cards:"
        user = URIRef("https://example.org/bitrix24/user/42")
        for kind in ("activity", "lead", "deal"):
            subject = URIRef(f"urn:fixture:{kind}:untyped")
            graph = self.dataset.graph(URIRef(prefix + kind + ":1"))
            graph.add((subject, B24.responsible if kind == "activity" else B24.assignedTo, user))
            if kind == "activity":
                graph.add((subject, B24.status, Literal("done")))
        with patch.dict("os.environ", {"MCP_SAFE_SPARQL_POLICY_JSON": "", "RDF_URL": "http://fixture",
                "GRAPHDB_REPOSITORY": "cards", "GRAPH_PREFIX": prefix}):
            for kind in ("Activity", "Lead", "Deal"):
                query = QUERY if kind == "Activity" else QUERY.replace("b24:Activity", "b24:" + kind).replace("b24:responsible", "b24:assignedTo")
                query_id = publish_query(self.catalog, kind, "", query)["id"]
                source = self.request("prepare", query_id, {}).json()
                result = self.request("execute", query_id, {"revision": source["revision"], "employee_id": "42"})
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["bindings"], [{"count": 1}])
            grouped = "# Счётчик\n" + QUERY.replace("\n}", "\n ?activity b24:status ?status .\n} GROUP BY ?status")
            query_id = publish_query(self.catalog, "Комментарии и группировка", "", grouped)["id"]
            self.assertEqual(self.request("prepare", query_id, {}).status_code, 200)

    def test_repository_aggregates_keep_zero_and_small_counts_without_a_policy(self):
        for triple in self.dataset.graph(URIRef(GRAPH)):
            kind = "user" if str(triple[0]).startswith("https://example.org/bitrix24/user/") else "activity"
            self.dataset.graph(URIRef("urn:fixture:cards:" + kind + ":all")).add(triple)
        grouped = QUERY.replace("\n}", "\n ?activity b24:status ?status .\n} GROUP BY ?status")
        query_id = publish_query(self.catalog, "Активности", "", QUERY)["id"]
        grouped_id = publish_query(self.catalog, "По статусам", "", grouped)["id"]
        with patch.dict("os.environ", {"MCP_SAFE_SPARQL_POLICY_JSON": "", "RDF_URL": "http://fixture",
                "GRAPHDB_REPOSITORY": "cards", "GRAPH_PREFIX": "urn:fixture:cards:"}):
            for employee, count in (("42", 12), ("99", 2), ("100", 0)):
                contract = self.request("prepare", query_id, {}).json()
                response = self.request("execute", query_id, {"revision": contract["revision"], "employee_id": employee,
                                                              "projection_id": contract["projection_id"]})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["bindings"], [{"count": count}])
            contract = self.request("prepare", grouped_id, {}).json()
            response = self.request("execute", grouped_id, {"revision": contract["revision"], "employee_id": "73"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["bindings"], [{"count": 12, "status": "done"}, {"count": 3, "status": "planned"}])

    def test_cards_without_policy_use_dashboard_repository_for_any_prefix_and_synthetic_flag(self):
        prefix = "urn:fixture:cards:"
        query = Path(__file__).with_name("fixtures").joinpath("employee_lead_activities.rq").read_text()
        user = URIRef("https://example.org/bitrix24/user/42")
        lead = URIRef(prefix + "lead:42")
        activity = URIRef(prefix + "activity:42")
        self.dataset.graph(URIRef(prefix + "user:42")).add((user, B24.lastName, Literal("Шульгин")))
        self.dataset.graph(lead).add((lead, B24.assignedTo, user))
        ag = self.dataset.graph(activity)
        ag.add((activity, B24.bindingLead, lead))
        ag.add((activity, B24.createdAt, Literal("2026-12-01T10:00:00Z", datatype=XSD.dateTime)))
        query_id = publish_query(self.catalog, "Активности", "", query)["id"]
        env = {"MCP_SAFE_SPARQL_POLICY_JSON": "", "MCP_ENABLE_SAFE_SPARQL": "0",
               "MCP_SAFE_SPARQL_URL": "http://wrong-projection", "MCP_SAFE_SPARQL_REPOSITORY": "wrong",
               "MCP_SAFE_SPARQL_USERNAME": "", "MCP_SAFE_SPARQL_PASSWORD": "",
               "RDF_BACKEND": "graphdb", "RDF_URL": "http://dashboard-fixture:7200",
               "GRAPHDB_REPOSITORY": "current-crm", "GRAPH_PREFIX": prefix,
               "RDF_USERNAME": "", "RDF_PASSWORD": ""}
        for synthetic in ("0", "1"):
            with self.subTest(synthetic=synthetic), patch.dict("os.environ", {**env, "MCP_SAFE_SPARQL_SYNTHETIC_REPOSITORY": synthetic}):
                prepared = self.request("prepare", query_id, {"employee_id": "42"})
                self.assertEqual(prepared.status_code, 200, prepared.text)
                source = prepared.json()
                self.assertEqual(source["mode"], "repository")
                self.assertEqual(set(source["columns"]), {"activity", "activityDate", "subject", "lead", "leadTitle"})
                result = self.request("execute", query_id, {"revision": source["revision"], "employee_id": "42",
                                                            "projection_id": source["projection_id"]})
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(len(result.json()["bindings"]), 1)
                config = self.transport.call_args.kwargs["store_config"]
                self.assertEqual(config.base_url, env["RDF_URL"])
                self.assertEqual(config.repository, "current-crm")
                before = self.transport.call_count
                for changed in ({"GRAPH_PREFIX": "urn:fixture:other:"}, {"GRAPHDB_REPOSITORY": "another-crm"}):
                    with patch.dict("os.environ", changed):
                        conflict = self.request("execute", query_id, {"revision": source["revision"], "employee_id": "42",
                                                                      "projection_id": source["projection_id"]})
                        self.assertEqual(conflict.status_code, 409)
                self.assertEqual(self.transport.call_count, before)

    def test_original_multigraph_query_is_scoped_and_returns_optional_fields(self):
        policy = json.loads(self.env["MCP_SAFE_SPARQL_POLICY_JSON"])
        policy["classes"].append(str(B24.Lead))
        rules = [("Activity", "bindingLead", "Lead"), ("Activity", "createdAt", None),
                 ("Activity", "subject", None), ("Lead", "assignedTo", "User"),
                 ("Lead", "title", None), ("User", "lastName", None)]
        for domain, predicate, target in rules:
            policy["predicates"].append(str(B24[predicate]))
            policy["property_rules"].append({"domain": str(B24[domain]), "predicate": str(B24[predicate]),
                "range_kind": "entity" if target else "literal", **({"range_class": str(B24[target])} if target else {})})
        policy["employee_detail_columns"] = ["activity", "activityDate", "subject", "lead", "leadTitle"]
        policy["employee_detail_graph_prefix"] = "urn:fixture:cards:"
        query = Path(__file__).with_name("fixtures").joinpath("employee_lead_activities.rq").read_text()
        for employee_id, scope, subject in (("42", "urn:fixture:cards:", "Звонок"),
                                            ("73", "urn:fixture:cards:", "Чужая активность"),
                                            ("42", "urn:foreign:", "Другой портал")):
            user = URIRef(f"https://example.org/bitrix24/user/{employee_id}")
            lead = URIRef(f"{scope}lead:{employee_id}")
            activity = URIRef(f"{scope}activity:{employee_id}")
            self.dataset.graph(URIRef(f"{scope}user:{employee_id}")).add((user, B24.lastName, Literal("Шульгин")))
            lead_graph = self.dataset.graph(lead)
            lead_graph.add((lead, B24.assignedTo, user))
            if employee_id == "42":
                lead_graph.add((lead, B24.title, Literal("Лид")))
            ag = self.dataset.graph(activity)
            ag.add((activity, B24.bindingLead, lead))
            ag.add((activity, B24.createdAt, Literal("2026-12-01T10:00:00Z", datatype=XSD.dateTime)))
            ag.add((activity, B24.subject, Literal(subject)))
        query_id = publish_query(self.catalog, "Действия по лидам Шульгина", "", query)["id"]
        empty_lead = URIRef("urn:fixture:cards:lead:empty")
        empty_activity = URIRef("urn:fixture:cards:activity:empty")
        self.dataset.graph(empty_lead).add((empty_lead, B24.assignedTo, URIRef("https://example.org/bitrix24/user/42")))
        ag = self.dataset.graph(empty_activity)
        ag.add((empty_activity, B24.bindingLead, empty_lead))
        ag.add((empty_activity, B24.createdAt, Literal("2026-12-02T10:00:00Z", datatype=XSD.dateTime)))
        with patch.dict("os.environ", {"MCP_SAFE_SPARQL_POLICY_JSON": json.dumps(policy)}):
            response = self.request("prepare", query_id, {"employee_id": "42"})
            self.assertEqual(response.status_code, 200, response.text)
            contract = response.json()
            self.assertEqual(contract["employee_identity"], {"last_name": "Шульгин"})
            result = self.request("execute", query_id, {"employee_id": "42", "revision": contract["revision"],
                                                        "projection_id": contract["projection_id"]})
            self.assertEqual(result.status_code, 200, result.text)
            rows = result.json()["bindings"]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["subject"], "")
            self.assertEqual(rows[0]["leadTitle"], "")
            self.assertEqual(rows[1]["subject"], "Звонок")
            self.assertEqual(rows[1]["lead"], "urn:fixture:cards:lead:42")
            from mcp.employee_card_details import compile_detail_query, detail_projection_id
            from mcp.safe_sparql import SafeQueryError, policy_from_env, employee_projection_id
            parsed_policy = policy_from_env()
            changes = [
                query.replace('"urn:fixture:cards:"', '"urn:foreign:"'),
                query.replace('FILTER(STRSTARTS(STR(?leadGraph), "urn:fixture:cards:"))', ''),
                query.replace('b24:assignedTo', 'b24:responsible'),
                query.replace('b24:lastName "Шульгин"', 'b24:lastName ?name'),
                query.replace('WHERE {', 'WHERE { SERVICE <http://example.org/sparql> { ?s ?p ?o }'),
                query.replace('WHERE {', 'WHERE { FILTER(true)'),
                query.replace('LIMIT 10', 'LIMIT 100'),
                query.replace('LIMIT 10', 'OFFSET 1 LIMIT 10'),
                query.replace('WHERE {', 'WHERE { { SELECT ?activityDate WHERE {', 1)
                     .replace('ORDER BY DESC(?activityDate)', '} } ORDER BY DESC(?activityDate)'),
                query.replace('OPTIONAL { ?activity b24:subject ?subject . }', '')
                     .replace('\n}\nORDER', '\n OPTIONAL { GRAPH ?optionalGraph { ?activity b24:subject ?subject . } } '
                              'FILTER(STRSTARTS(STR(?optionalGraph), "urn:fixture:cards:"))\n}\nORDER'),
            ]
            for rejected in changes:
                with self.subTest(query=rejected), self.assertRaises(SafeQueryError):
                    compile_detail_query(rejected, parsed_policy, employee_id="42")
            # Variable names, prefix labels, whitespace and triple order do not define the contract.
            alternative = query.replace('b24:', 'crm:').replace('?activityDate', '?when').replace('?subject', '?topic')
            compiled = compile_detail_query(alternative, parsed_policy, employee_id="42")
            self.assertIn("when", compiled.columns)
            self.assertIn("topic", compiled.columns)
            self.assertNotEqual(detail_projection_id(parsed_policy), contract["revision"])
            self.assertEqual(detail_projection_id(parsed_policy), employee_projection_id(parsed_policy))
            before = self.transport.call_count
            changed_policy = {**policy, "employee_detail_graph_prefix": "urn:fixture:other:"}
            with patch.dict("os.environ", {"MCP_SAFE_SPARQL_POLICY_JSON": json.dumps(changed_policy)}):
                conflict = self.request("execute", query_id, {"employee_id": "42", "revision": contract["revision"],
                                                              "projection_id": contract["projection_id"]})
                self.assertEqual(conflict.status_code, 409)
            self.assertEqual(self.transport.call_count, before)

    def test_fixed_employee_detail_rows_are_pinned_to_employee_and_field_policy(self):
        from mcp.employee_card_details import compile_detail_query
        from mcp.safe_sparql import policy_from_env, SafeQueryError

        policy = json.loads(self.env["MCP_SAFE_SPARQL_POLICY_JSON"])
        policy["classes"].append(str(B24.Lead))
        policy["predicates"].extend(str(B24[name]) for name in
                                    ("bindingLead", "createdAt", "subject", "assignedTo", "title"))
        policy["property_rules"].extend([
            {"domain": str(B24.Activity), "predicate": str(B24.bindingLead),
             "range_kind": "entity", "range_class": str(B24.Lead)},
            {"domain": str(B24.Activity), "predicate": str(B24.createdAt), "range_kind": "literal"},
            {"domain": str(B24.Activity), "predicate": str(B24.subject), "range_kind": "literal"},
            {"domain": str(B24.Lead), "predicate": str(B24.assignedTo),
             "range_kind": "entity", "range_class": str(B24.User)},
            {"domain": str(B24.Lead), "predicate": str(B24.title), "range_kind": "literal"},
        ])
        policy["employee_detail_columns"] = ["activityDate", "subject", "leadTitle"]
        with patch.dict("os.environ", {"MCP_SAFE_SPARQL_POLICY_JSON": json.dumps(policy)}):
            compiled = compile_detail_query(FIXED_ROWS, policy_from_env(), employee_id="42")
            self.assertIn(f"FROM <{GRAPH}>", compiled.sparql)
            self.assertRegex(compiled.sparql, r"VALUES \?\w+ \{ <https://example.org/bitrix24/user/42> \}")
            self.assertEqual(compiled.columns["subject"], "string")
            with self.assertRaises(SafeQueryError):
                compile_detail_query(FIXED_ROWS, policy_from_env(), employee_id="73")
            with self.assertRaises(SafeQueryError):
                compile_detail_query(FIXED_ROWS.replace("LIMIT 10", "LIMIT 101"), policy_from_env(), employee_id="42")
        policy["employee_detail_columns"] = []
        with patch.dict("os.environ", {"MCP_SAFE_SPARQL_POLICY_JSON": json.dumps(policy)}):
            with self.assertRaises(SafeQueryError):
                compile_detail_query(FIXED_ROWS, policy_from_env(), employee_id="42")

    def test_fixed_detail_source_prepare_and_execute_require_matching_employee(self):
        policy = json.loads(self.env["MCP_SAFE_SPARQL_POLICY_JSON"])
        policy["classes"].append(str(B24.Lead))
        policy["predicates"].extend(str(B24[name]) for name in
                                    ("bindingLead", "createdAt", "subject", "assignedTo", "title"))
        policy["property_rules"].extend([
            {"domain": str(B24.Activity), "predicate": str(B24.bindingLead),
             "range_kind": "entity", "range_class": str(B24.Lead)},
            {"domain": str(B24.Activity), "predicate": str(B24.createdAt), "range_kind": "literal"},
            {"domain": str(B24.Activity), "predicate": str(B24.subject), "range_kind": "literal"},
            {"domain": str(B24.Lead), "predicate": str(B24.assignedTo),
             "range_kind": "entity", "range_class": str(B24.User)},
            {"domain": str(B24.Lead), "predicate": str(B24.title), "range_kind": "literal"},
        ])
        policy["employee_detail_columns"] = ["activityDate", "subject", "leadTitle"]
        graph = self.dataset.graph(URIRef(GRAPH))
        lead = URIRef("urn:fixture:lead:42")
        activity = URIRef("urn:fixture:activity:42")
        graph.add((lead, RDF.type, B24.Lead))
        graph.add((lead, B24.assignedTo, URIRef("https://example.org/bitrix24/user/42")))
        graph.add((lead, B24.title, Literal("Тестовый лид")))
        graph.add((activity, RDF.type, B24.Activity))
        graph.add((activity, B24.bindingLead, lead))
        graph.add((activity, B24.createdAt, Literal("2026-12-01T10:00:00Z", datatype=XSD.dateTime)))
        graph.add((activity, B24.subject, Literal("Звонок")))
        query_id = publish_query(self.catalog, "Действия по лидам", "", FIXED_ROWS)["id"]
        with patch.dict("os.environ", {"MCP_SAFE_SPARQL_POLICY_JSON": json.dumps(policy)}):
            self.assertEqual(self.request("prepare", query_id, {"employee_id": "73"}).status_code, 422)
            prepared = self.request("prepare", query_id, {"employee_id": "42"})
            self.assertEqual(prepared.status_code, 200, prepared.text)
            source = prepared.json()
            self.assertEqual(source["parameters"], {})
            self.assertEqual(source["columns"], {"activityDate": "string", "subject": "string", "leadTitle": "string"})
            result = self.request("execute", query_id, {"employee_id": "42", "revision": source["revision"],
                                                        "projection_id": source["projection_id"]})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["bindings"], [{"activityDate": "2026-12-01T10:00:00+00:00",
                                                           "subject": "Звонок", "leadTitle": "Тестовый лид"}])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.catalog = Path(directory.name)
        server = ThreadingHTTPServer(("127.0.0.1", 0), MCPHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.env = {
            "PUBLISHED_QUERY_DIR": directory.name,
            "EMPLOYEE_CARD_INTERNAL_SECRET": SECRET,
            "EMPLOYEE_CARD_MCP_SECRET": MCP_SECRET,
            "AGENT_MCP_URL": f"http://127.0.0.1:{server.server_port}",
            "MCP_AUTH_TOKEN": "fixture-mcp",
            "AGENT_MCP_AUTH_TOKEN": "",
            "MCP_ENABLE_SAFE_SPARQL": "1",
            "MCP_SAFE_SPARQL_SYNTHETIC_REPOSITORY": "0",
            "MCP_SAFE_SPARQL_POLICY_JSON": json.dumps({
                "graph_uri": GRAPH,
                "classes": [str(B24.Activity), str(B24.User)],
                "predicates": [str(B24.responsible), str(B24.status)],
                "property_rules": [
                    {"domain": str(B24.Activity), "predicate": str(B24.responsible),
                     "range_kind": "entity", "range_class": str(B24.User)},
                    {"domain": str(B24.Activity), "predicate": str(B24.status), "range_kind": "literal"},
                ],
                "dimensions": ["?activity_status"],
                "dimension_values": {"?activity_status": ["done", "planned"]},
                "snapshot_id": "fixture", "version": "fixture-v1", "entailment": "none",
                "generated_at": datetime.now(timezone.utc).isoformat(),
            }),
        }
        env_patch = patch.dict("os.environ", self.env)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.client = TestClient(agent_service.app)
        self.addCleanup(self.client.close)
        self.dataset = Dataset()
        graph = self.dataset.graph(URIRef(GRAPH))
        for employee_id, count in (("42", 12), ("73", 15), ("99", 2)):
            employee = URIRef(f"https://example.org/bitrix24/user/{employee_id}")
            graph.add((employee, RDF.type, B24.User))
            for index in range(count):
                activity = URIRef(f"urn:activity:{employee_id}:{index}")
                graph.add((activity, RDF.type, B24.Activity))
                graph.add((activity, B24.responsible, employee))
                graph.add((activity, B24.status, Literal("done" if index < 12 else "planned")))
        transport = patch("mcp.safe_sparql._transport", side_effect=self.select)
        self.transport = transport.start()
        self.addCleanup(transport.stop)

    def select(self, query, *, deadline=None, explicit_only=False, store_config=None):
        if explicit_only:
            self.assertIn("FROM <http://www.ontotext.com/disable-sameAs>", query)
            query = query.replace("FROM <http://www.ontotext.com/disable-sameAs>", "")
        data = self.dataset.query(query).serialize(format="json")
        return json.loads(data)["results"]["bindings"], len(data)

    def request(self, action, query_id, payload, authorized=True):
        headers = {"X-Employee-Card-Secret": SECRET} if authorized else {}
        return self.client.post(f"/internal/employee-cards/queries/{query_id}/{action}", json=payload, headers=headers)

    def test_published_query_runs_for_each_employee_and_preserves_suppression(self):
        query_id = publish_query(self.catalog, "Активности", "", QUERY)["id"]
        preview = self.request("prepare", query_id, {})
        self.assertEqual(preview.status_code, 200, preview.text)
        metadata = preview.json()
        self.assertEqual(metadata["id"], query_id)
        self.assertEqual(metadata["revision"], hashlib.sha256(QUERY.strip().encode()).hexdigest())
        self.assertEqual(metadata["columns"], {"count": "integer"})
        self.assertEqual(metadata["parameters"], {"employee_id": "employee_id"})
        self.assertEqual(metadata["status"], "ok")
        self.transport.assert_not_called()
        for employee_id, expected in (("42", [{"count": 12}]), ("73", [{"count": 15}]), ("99", [])):
            response = self.request("execute", query_id, {"revision": metadata["revision"], "employee_id": employee_id})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["bindings"], expected)
            self.assertEqual(response.json()["projection_id"], metadata["projection_id"])

    def test_reserved_scope_is_internal_and_does_not_require_policy(self):
        query_id = publish_query(self.catalog, "Активности", "", QUERY)["id"]
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "employee_cards/prepare", "params": {"query": QUERY}}
        with self.assertRaises(agent_service.HTTPError) as forbidden:
            agent_service._mcp_request(rpc)
        self.assertEqual(forbidden.exception.code, 403)
        with self.assertRaises(agent_service.HTTPError) as forbidden:
            agent_service._mcp_request(rpc, employee_card_secret=SECRET)
        self.assertEqual(forbidden.exception.code, 403)
        with patch.dict("os.environ", {"MCP_SAFE_SPARQL_SYNTHETIC_REPOSITORY": "1"}):
            response = self.request("prepare", query_id, {})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["mode"], "repository")
        with patch.dict("os.environ", {"MCP_SAFE_SPARQL_POLICY_JSON": ""}):
            response = self.request("prepare", query_id, {})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["mode"], "repository")
        self.transport.assert_not_called()

    def test_group_column_contract_matches_visible_rows(self):
        query = QUERY.replace("\n}", "\n  ?activity b24:status ?activity_status .\n} GROUP BY ?activity_status LIMIT 5")
        query_id = publish_query(self.catalog, "Активности по статусу", "", query)["id"]
        preview = self.request("prepare", query_id, {})
        self.assertEqual(preview.status_code, 200, preview.text)
        metadata = preview.json()
        self.assertEqual(metadata["columns"], {"count": "integer", "activity_status": "string"})
        self.assertEqual(metadata["effective_limit"], 5)
        response = self.request("execute", query_id, {"revision": metadata["revision"], "employee_id": "73"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["bindings"], [{"activity_status": "done", "count": 12}])

    def test_prepare_rejects_entity_in_place_of_group_column(self):
        query = QUERY.replace("?activity", "?activity_status") + " GROUP BY ?activity_status"
        query_id = publish_query(self.catalog, "Группировка по сущности", "", query)["id"]
        response = self.request("prepare", query_id, {})
        self.assertEqual(response.status_code, 422, response.text)
        self.transport.assert_not_called()

    def test_date_columns_and_projection_pin_are_enforced_at_mcp(self):
        policy = json.loads(self.env["MCP_SAFE_SPARQL_POLICY_JSON"])
        policy["predicates"].append(str(B24.createdDay))
        policy["property_rules"].append({"domain": str(B24.Activity), "predicate": str(B24.createdDay),
                                         "range_kind": "literal"})
        policy["dimensions"].append("?day")
        policy["date_dimensions"] = ["?day"]
        day = "2026-12-01"
        policy["dimension_values"]["?day"] = [day]
        graph = self.dataset.graph(URIRef(GRAPH))
        for activity in graph.subjects(RDF.type, B24.Activity):
            graph.add((activity, B24.createdDay, Literal(day, datatype=XSD.date)))
        query = QUERY.replace("\n}", "\n  ?activity b24:createdDay ?day .\n} GROUP BY ?day")
        query_id = publish_query(self.catalog, "Активности по дням", "", query)["id"]
        with patch.dict("os.environ", {"MCP_SAFE_SPARQL_POLICY_JSON": json.dumps(policy)}):
            prepared = self.request("prepare", query_id, {})
            self.assertEqual(prepared.status_code, 200, prepared.text)
            metadata = prepared.json()
            self.assertEqual(metadata["columns"], {"count": "integer", "day": "date"})
            payload = {"employee_id": "42", "revision": metadata["revision"], "projection_id": "0" * 64}
            forbidden = self.request("execute", query_id, payload)
            self.assertEqual(forbidden.status_code, 409, forbidden.text)
            self.transport.assert_not_called()
            payload["projection_id"] = metadata["projection_id"]
            result = self.request("execute", query_id, payload)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["bindings"], [{"count": 12, "day": day}])
            self.assertEqual(result.json()["columns"], metadata["columns"])

    def test_wrong_scope_stale_revision_and_missing_secret_do_not_run_query(self):
        # The counted activity is connected to the scoped activity by status only.
        unscoped = QUERY.replace(
            "?activity b24:responsible",
            "?other a b24:Activity .\n"
            "  ?activity b24:status ?shared_status .\n"
            "  ?other b24:status ?shared_status .\n"
            "  ?other b24:responsible",
        )
        bad_id = publish_query(self.catalog, "Неверная связь", "", unscoped)["id"]
        self.assertEqual(self.request("prepare", bad_id, {}).status_code, 422)
        query_id = publish_query(self.catalog, "Активности", "", QUERY)["id"]
        self.assertEqual(self.request("prepare", query_id, {}, authorized=False).status_code, 403)
        good = self.request("prepare", query_id, {}).json()
        self.assertEqual(self.request("execute", query_id, {"revision": "0" * 64, "employee_id": "42"}).status_code, 409)
        self.assertEqual(self.request("execute", query_id, {"revision": good["revision"], "employee_id": "42>"}).status_code, 422)
        with patch.dict("os.environ", {"EMPLOYEE_CARD_MCP_SECRET": ""}):
            self.assertEqual(self.request("execute", query_id, {"revision": good["revision"], "employee_id": "42"}).status_code, 503)
        delete_published_query(self.catalog, query_id)
        self.assertEqual(self.request("execute", query_id, {"revision": good["revision"], "employee_id": "42"}).status_code, 404)
        self.transport.assert_not_called()
