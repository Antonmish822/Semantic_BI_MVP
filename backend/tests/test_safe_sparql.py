from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from mcp.safe_sparql import ProjectionPolicy, SafeQueryError, execute, validate_and_build
from mcp.mcp_server import MCPHandler


QUERY = """PREFIX b: <https://synthetic.example/vocab#>
SELECT (COUNT(DISTINCT ?deal) AS ?count)
WHERE { ?deal a b:Deal . ?deal b:status ?status . }
GROUP BY ?status LIMIT 2"""


def policy() -> ProjectionPolicy:
    return ProjectionPolicy(
        version="test-policy-v1",
        graph_uri="urn:synthetic:projection",
        classes=frozenset({"https://synthetic.example/vocab#Deal"}),
        predicates=frozenset({"https://synthetic.example/vocab#status"}),
        property_rules=(("https://synthetic.example/vocab#Deal", "https://synthetic.example/vocab#status", "literal", None),),
        dimensions=frozenset({"?status"}),
        dimension_values={"?status": frozenset({"open", "won", "lost"})},
        min_group_size=10,
        max_rows=2,
        snapshot_id="synthetic-2026-11-23",
        generated_at=datetime.now(timezone.utc).isoformat(),
    )


class SafeSparqlTests(unittest.TestCase):
    def test_response_recipe_is_relevant_and_its_template_is_valid(self):
        import agent_service
        from mcp.employee_card_response import describe_response_query
        with patch.dict(os.environ, {"GRAPH_PREFIX": "urn:fixture:current:"}):
            self.assertEqual(agent_service._employee_response_recipe_context("Сколько сделок?"), "")
            content = agent_service._employee_response_recipe_context("Теперь покажи шаблон", [
                {"role": "user", "content": "Нужна средняя реакция по лидам Шульгина"}])
            query = content[content.index("PREFIX b24:"):].replace("__LAST_NAME__", "Шульгин")
            metadata = describe_response_query(query, "42")
            self.assertEqual(metadata["employee_identity"], {"last_name": "Шульгин"})
            self.assertEqual(metadata["parameters"], {"date_from": "dateTime", "date_to": "dateTime"})

    def test_agent_has_full_response_recipe_when_select_is_unavailable(self):
        from fastapi.testclient import TestClient
        import agent_service
        observed = []
        def fake_model(messages, **kwargs):
            observed.extend(messages)
            return {"choices": [{"message": {"content": "Шаблон подготовлен, выполнение не запускалось."}}]}
        with patch.dict(os.environ, {"AGENT_ALLOW_SPARQL": "0", "AGENT_DEBUG": "0", "AUTH_ENABLED": "0",
                "GRAPH_PREFIX": "urn:fixture:current:", "MCP_SAFE_SPARQL_SYNTHETIC_REPOSITORY": "0"}), \
                patch.object(agent_service, "_mcp_tools_list", return_value=[{"name": "list_queries"}]), \
                patch.object(agent_service, "_mcp_tool_call") as mcp, \
                patch.object(agent_service, "_polza_chat", side_effect=fake_model):
            response = TestClient(agent_service.app).post("/api/agent", json={"message":
                "Составь параметризованный SPARQL-шаблон среднего времени реакции по лидам Шульгина, используя проверяемый шаблон."})
        self.assertEqual(response.status_code, 200, response.text)
        context = "\n".join(item["content"] for item in observed if item["role"] == "system")
        self.assertIn("AVG(?response_value)", context)
        self.assertIn("{{date_from}}^^xsd:dateTime", context)
        self.assertIn("unanswered_count", context)
        self.assertIn("urn:fixture:current:lead:", context)
        self.assertIn("не является именованным запросом", context)
        self.assertNotIn("__LEAD_PREFIX__", context)
        mcp.assert_not_called()

    def test_card_repository_transport_uses_rdf_endpoint_and_optional_rdf_credentials(self):
        import io
        from common.rdf_transport import rdf_store_config
        from mcp.safe_sparql import _transport
        config = rdf_store_config({"RDF_URL": "http://rdf-fixture:7200", "GRAPHDB_REPOSITORY": "crm"})
        with patch.dict(os.environ, {"MCP_SAFE_SPARQL_URL": "http://other-fixture",
                "MCP_SAFE_SPARQL_REPOSITORY": "wrong", "MCP_SAFE_SPARQL_USERNAME": "wrong",
                "MCP_SAFE_SPARQL_PASSWORD": "wrong"}), patch("urllib.request.build_opener") as opener:
            for username in ("", "rdf-user"):
                from dataclasses import replace
                response = io.BytesIO(b'{"results":{"bindings":[]}}')
                response.headers = {"Content-Type": "application/sparql-results+json"}
                opener.return_value.open.return_value = response
                _transport("SELECT ?s WHERE { ?s ?p ?o } LIMIT 1", explicit_only=True,
                           store_config=replace(config, username=username, password="rdf-password" if username else ""))
                request = opener.return_value.open.call_args.args[0]
                self.assertEqual(request.full_url, "http://rdf-fixture:7200/repositories/crm")
                if username:
                    import base64
                    credentials = base64.b64decode(request.get_header("Authorization").split()[1]).decode()
                    self.assertEqual(credentials, "rdf-user:rdf-password")
                else:
                    self.assertIsNone(request.get_header("Authorization"))

    def test_explicit_detail_transport_disables_inference(self):
        import io
        from urllib.parse import parse_qs
        from mcp.safe_sparql import _transport
        response = io.BytesIO(b'{"results":{"bindings":[]}}')
        response.headers = {"Content-Type": "application/sparql-results+json"}
        with patch.dict(os.environ, {"MCP_SAFE_SPARQL_URL": "http://fixture",
                "MCP_SAFE_SPARQL_REPOSITORY": "cards", "MCP_SAFE_SPARQL_USERNAME": "fixture",
                "MCP_SAFE_SPARQL_PASSWORD": "fixture"}), \
                patch("urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = response
            self.assertEqual(_transport("SELECT ?s WHERE { ?s ?p ?o } LIMIT 1", explicit_only=True)[0], [])
            body = parse_qs(opener.return_value.open.call_args.args[0].data.decode())
            self.assertEqual(body["infer"], ["false"])

    def test_builds_new_query_with_server_dataset_and_ceiling(self):
        generated, limit = validate_and_build(QUERY, policy())
        self.assertIn("FROM <urn:synthetic:projection>", generated)
        self.assertIn("COUNT(DISTINCT ?deal)", generated)
        self.assertTrue(generated.endswith("LIMIT 3"))
        self.assertEqual(limit, 2)
        self.assertNotEqual(generated, QUERY)

    def test_allows_only_declared_class_joins(self):
        query = """PREFIX b: <https://synthetic.example/vocab#>
SELECT (COUNT(DISTINCT ?deal) AS ?count)
WHERE { ?deal a b:Deal . ?deal b:assignedTo ?employee . ?employee a b:Employee . ?deal b:status ?status . }
GROUP BY ?status LIMIT 2"""
        joined_policy = ProjectionPolicy(
            version="test-policy-v1", graph_uri="urn:synthetic:projection",
            classes=frozenset({"https://synthetic.example/vocab#Deal", "https://synthetic.example/vocab#Employee"}),
            predicates=frozenset({"https://synthetic.example/vocab#assignedTo", "https://synthetic.example/vocab#status"}),
            property_rules=(("https://synthetic.example/vocab#Deal", "https://synthetic.example/vocab#assignedTo", "entity", "https://synthetic.example/vocab#Employee"),
                            ("https://synthetic.example/vocab#Deal", "https://synthetic.example/vocab#status", "literal", None)),
            dimensions=frozenset({"?status"}), dimension_values={"?status": frozenset({"open"})},
            snapshot_id="synthetic-2026-11-23", generated_at=datetime.now(timezone.utc).isoformat())
        generated, _ = validate_and_build(query, joined_policy)
        self.assertIn("<https://synthetic.example/vocab#assignedTo> ?employee", generated)
        invalid = query.replace("?employee a b:Employee", "?employee a b:Deal")
        with self.assertRaises(SafeQueryError):
            validate_and_build(invalid, joined_policy)

    def test_invalid_or_unsupported_queries_never_call_transport(self):
        bad = [
            "SELECT * WHERE { ?s ?p ?o }",
            "SELECT (COUNT(DISTINCT ?d) AS ?n) FROM <urn:other> WHERE { ?d a <https://synthetic.example/vocab#Deal> . }",
            QUERY.replace("?deal a b:Deal .", "?deal a b:Deal/b:status ."),
            QUERY.replace("?deal b:status", "?other b:status"),
            QUERY.replace("GROUP BY ?status", "FILTER(?status = 'open') GROUP BY ?status"),
            QUERY.replace("GROUP BY ?status", "GROUP BY ?status OFFSET 2"),
            QUERY.replace("WHERE {", "WHERE { SERVICE <https://remote.example/sparql> {" ).replace("GROUP BY ?status LIMIT", "} } GROUP BY ?status LIMIT"),
        ]
        for query in bad:
            called = []
            with self.subTest(query=query[:40]), self.assertRaises(SafeQueryError):
                execute(query, policy(), lambda generated: called.append(generated))
            self.assertEqual(called, [])

    def test_aggregate_suppresses_small_groups_and_marks_truncation(self):
        rows = [
            {"count": {"type": "literal", "value": "12"}, "status": {"type": "literal", "value": "open"}},
            {"count": {"type": "literal", "value": "4"}, "status": {"type": "literal", "value": "won"}},
            {"count": {"type": "literal", "value": "13"}, "status": {"type": "literal", "value": "lost"}},
        ]
        result = execute(QUERY, policy(), lambda generated: (rows, 128))
        self.assertEqual(result["bindings"], [{"count": 12, "status": "open"}])
        self.assertTrue(result["truncated"])

    def test_unknown_dimension_value_is_denied(self):
        row = [{"count": {"type": "literal", "value": "12"}, "status": {"type": "literal", "value": "customer@example.com"}}]
        with self.assertRaises(SafeQueryError) as caught:
            execute(QUERY, policy(), lambda generated: (row, 64))
        self.assertEqual(caught.exception.status, "scope_denied")

    def test_disabled_path_refuses_before_transport(self):
        with self.assertRaises(SafeQueryError) as caught:
            execute(QUERY, None, lambda generated: self.fail("transport must not run"))
        self.assertEqual(caught.exception.status, "disabled")

    def test_timeout_is_a_failure_without_partial_result(self):
        def timeout(generated):
            raise SafeQueryError("timeout")
        with self.assertRaises(SafeQueryError) as caught:
            execute(QUERY, policy(), timeout)
        self.assertEqual(caught.exception.status, "timeout")

    def test_audit_events_contain_only_metadata(self):
        row = {"count": {"type": "literal", "value": "12"}, "status": {"type": "literal", "value": "open"}}
        with patch("common.runtime.profile_event") as event:
            execute(QUERY, policy(), lambda generated: ([row], 42), request_id="synthetic-request")
        fields = event.call_args.kwargs
        self.assertEqual(fields["request_id"], "synthetic-request")
        self.assertEqual(fields["policy_version"], "test-policy-v1")
        self.assertNotIn("query", fields)
        self.assertNotIn("bindings", fields)

    def test_actual_mcp_list_and_direct_call_are_server_gated(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), MCPHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {"MCP_ENABLE_SAFE_SPARQL": "0", "MCP_SAFE_SPARQL_POLICY_JSON": "", "MCP_AUTH_TOKEN": "synthetic-token"}):
                url = f"http://127.0.0.1:{server.server_port}/mcp"
                def rpc(payload, authenticated=True):
                    headers = {"Content-Type": "application/json"}
                    if authenticated:
                        headers["Authorization"] = "Bearer synthetic-token"
                    request = Request(url, data=json.dumps(payload).encode(), headers=headers)
                    with urlopen(request, timeout=2) as response:
                        return json.loads(response.read())
                with self.assertRaises(HTTPError) as unauthorized:
                    rpc({"jsonrpc": "2.0", "id": 0, "method": "tools/list"}, authenticated=False)
                self.assertEqual(unauthorized.exception.code, 401)
                listed = rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
                self.assertNotIn("sparql_select", {item["name"] for item in listed})
                called = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                              "params": {"name": "sparql_select", "arguments": {"query": QUERY}}})
                body = json.loads(called["result"]["content"][0]["text"])
                self.assertEqual(body["status"], "disabled")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_actual_mcp_call_uses_synthetic_projection_transport(self):
        upstream_state = {}
        class UpstreamHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                from urllib.parse import parse_qs
                upstream_state["query"] = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())["query"][0]
                body = json.dumps({"head": {"vars": ["status", "count"]}, "results": {"bindings": [
                    {"status": {"type": "literal", "value": "open"}, "count": {"type": "literal", "value": "12"}},
                ]}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/sparql-results+json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, fmt, *args):
                pass
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
        upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        upstream_thread.start()
        mcp = ThreadingHTTPServer(("127.0.0.1", 0), MCPHandler)
        mcp_thread = threading.Thread(target=mcp.serve_forever, daemon=True)
        mcp_thread.start()
        generated_at = datetime.now(timezone.utc).isoformat()
        config = {
            "version": "synthetic-v1", "snapshot_id": "synthetic-snapshot", "generated_at": generated_at,
            "entailment": "none", "graph_uri": "urn:synthetic:allowed",
            "classes": ["https://synthetic.example/vocab#Deal"],
            "predicates": ["https://synthetic.example/vocab#status"],
            "property_rules": [{"domain": "https://synthetic.example/vocab#Deal", "predicate": "https://synthetic.example/vocab#status", "range_kind": "literal"}],
            "dimensions": ["?status"], "dimension_values": {"?status": ["open"]},
            "min_group_size": 10, "max_rows": 2,
        }
        try:
            env = {"MCP_ENABLE_SAFE_SPARQL": "1", "MCP_AUTH_TOKEN": "synthetic-mcp-token",
                   "MCP_SAFE_SPARQL_POLICY_JSON": json.dumps(config),
                   "MCP_SAFE_SPARQL_URL": f"http://127.0.0.1:{upstream.server_port}",
                   "MCP_SAFE_SPARQL_REPOSITORY": "safe_synthetic_projection",
                   "MCP_SAFE_SPARQL_USERNAME": "projection_reader", "MCP_SAFE_SPARQL_PASSWORD": "synthetic-test"}
            with patch.dict(os.environ, env):
                url = f"http://127.0.0.1:{mcp.server_port}/mcp"
                def rpc(payload):
                    request = Request(url, data=json.dumps(payload).encode(), headers={
                        "Content-Type": "application/json", "Authorization": "Bearer synthetic-mcp-token",
                    })
                    with urlopen(request, timeout=2) as response:
                        return json.loads(response.read())
                listed = rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
                self.assertIn("sparql_select", {item["name"] for item in listed})
                called = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                              "params": {"name": "sparql_select", "arguments": {"query": QUERY}}})
            body = json.loads(called["result"]["content"][0]["text"])
            self.assertEqual(body["bindings"], [{"count": 12, "status": "open"}])
            self.assertIn("FROM <urn:synthetic:allowed>", upstream_state["query"])
            self.assertNotIn("PREFIX b:", upstream_state["query"])
        finally:
            mcp.shutdown()
            mcp.server_close()
            mcp_thread.join(timeout=2)
            upstream.shutdown()
            upstream.server_close()
            upstream_thread.join(timeout=2)

    def test_agent_ui_and_second_model_payload_only_receive_aggregate(self):
        from fastapi.testclient import TestClient
        import agent_service

        outputs = [
            {"choices": [{"message": {"content": json.dumps({"tool_call": {"name": "sparql_select", "arguments": {"query": QUERY}}})}}]},
            {"choices": [{"message": {"content": "Всего найдено 12."}}]},
        ]
        observed_messages = []
        def fake_model(messages, **kwargs):
            observed_messages.append(json.dumps(messages, ensure_ascii=False))
            return outputs.pop(0)
        safe_result = {"content": [{"type": "text", "text": json.dumps({"status": "ok", "bindings": [{"count": 12}], "truncated": False, "effective_limit": 2, "snapshot_id": "synthetic-2026-11-23", "entailment": "none"})}]}
        policy_json = json.dumps({"dimension_values": {"?status": ["open"]}})
        with patch.dict(os.environ, {"AGENT_ALLOW_SPARQL": "1", "AGENT_DEBUG": "0", "MCP_SAFE_SPARQL_POLICY_JSON": policy_json}), \
             patch.object(agent_service, "_mcp_tools_list", return_value=[{"name": "sparql_select", "inputSchema": {}}]), \
             patch.object(agent_service, "_mcp_tool_call", return_value=safe_result), \
             patch.object(agent_service, "_polza_chat", side_effect=fake_model):
            response = TestClient(agent_service.app).post("/api/agent", json={"message": "Сколько в группе?"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["tool_result"], safe_result)
        self.assertIn("count", observed_messages[1])
        self.assertNotIn("customer@example.com", observed_messages[1])
        self.assertEqual(data["tool"], {"name": "sparql_select"})

    def test_agent_p2_sends_verified_compact_facts_and_preserves_api_result(self):
        from fastapi.testclient import TestClient
        import agent_service

        outputs = [
            {"choices": [{"message": {"content": json.dumps({"tool_call": {"name": "sparql_select", "arguments": {"query": QUERY}}})}}]},
            {"choices": [{"message": {"content": "За период найдено 12 сделок; результат полный."}}]},
        ]
        observed = []
        def fake_model(messages, **kwargs):
            observed.append(json.dumps(messages, ensure_ascii=False))
            return outputs.pop(0)
        safe_result = {"content": [{"type": "text", "text": json.dumps({"status": "ok", "bindings": [{"count": 12, "status": "open"}], "truncated": False, "effective_limit": 2, "snapshot_id": "synthetic-snapshot", "entailment": "none"})}]}
        with patch.dict(os.environ, {"AGENT_CONTEXT_MODE": "p2", "AGENT_ALLOW_SPARQL": "1", "AGENT_DEBUG": "0", "MCP_SAFE_SPARQL_POLICY_JSON": json.dumps({"dimension_values": {"?status": ["open"]}})}), \
             patch.object(agent_service, "_mcp_tools_list", return_value=[{"name": "sparql_select", "inputSchema": {}}]), \
             patch.object(agent_service, "_mcp_tool_call", return_value=safe_result) as tool_call, \
             patch.object(agent_service, "_polza_chat", side_effect=fake_model):
            response = TestClient(agent_service.app).post("/api/agent", json={"message": "Сколько открытых сделок?"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["tool_result"], safe_result)
        self.assertIn("verified_facts", observed[1])
        self.assertIn("synthetic-snapshot", observed[1])
        self.assertIn("truncated", observed[1])
        self.assertEqual(tool_call.call_count, 1)

    def test_agent_p1_compacts_schema_and_reuses_duplicate_call(self):
        from fastapi.testclient import TestClient
        import agent_service

        outputs = [
            {"choices": [{"message": {"content": json.dumps({"tool_call": {"name": "explain_schema", "arguments": {}}})}}]},
            {"choices": [{"message": {"content": json.dumps({"tool_call": {"name": "explain_schema", "arguments": {}}})}}]},
            {"choices": [{"message": {"content": "Граф схемы доступен с опубликованной связью."}}]},
        ]
        observed = []
        def fake_model(messages, **kwargs):
            observed.append(json.dumps(messages, ensure_ascii=False))
            return outputs.pop(0)
        full_schema = {"content": [{"type": "text", "text": json.dumps({"published_schema_status": "ok", "schema_truncated": False, "prefixes": {"graph_prefix": "urn:synthetic:"}, "data_graph_scope": {"graph_prefix": "urn:synthetic:"}, "ontology_schemas": [{"slug": "test", "graph_uri": "urn:ontology:test", "fingerprint": "sha256:test", "status": "ok", "classes": [{"uri": "urn:test:Deal", "types": ["urn:rdf:Class"], "comments": ["large comment"]}], "properties": [{"uri": "urn:test:status", "kind": "datatype", "domains": [{"kind": "uri", "value": "urn:test:Deal"}], "ranges": [], "axioms": ["large axiom"]}], "turtle": "very large turtle"}], "entity_properties_source": "CSV observations"})}]}
        with patch.dict(os.environ, {"AGENT_CONTEXT_MODE": "p1", "AGENT_ALLOW_SPARQL": "0", "AGENT_DEBUG": "0"}), \
             patch.object(agent_service, "_mcp_tools_list", return_value=[{"name": "explain_schema", "inputSchema": {}}]), \
             patch.object(agent_service, "_mcp_tool_call", return_value=full_schema) as tool_call, \
             patch.object(agent_service, "_polza_chat", side_effect=fake_model):
            response = TestClient(agent_service.app).post("/api/agent", json={"message": "Покажи связи сделок"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(tool_call.call_count, 1)
        self.assertIn("urn:test:status", observed[1])
        self.assertIn("urn:ontology:test", observed[1])
        self.assertNotIn("very large turtle", observed[1])
        self.assertNotIn("large comment", observed[1])
        self.assertIn("very large turtle", response.json()["tool_result"]["content"][0]["text"])

    def test_agent_p2_bounds_history_and_keeps_latest_reference(self):
        from fastapi.testclient import TestClient
        import agent_service
        observed = []
        def fake_model(messages, **kwargs):
            observed.append(json.dumps(messages, ensure_ascii=False))
            return {"choices": [{"message": {"content": "Понял уточнение."}}]}
        history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"старый контекст {i}: " + ("данные " * 100)} for i in range(12)]
        history[-1] = {"role": "assistant", "content": "Последний фильтр уточнён: только сделки со статусом open."}
        with patch.dict(os.environ, {"AGENT_CONTEXT_MODE": "p2", "AGENT_HISTORY_MAX_BYTES": "1024", "AGENT_DEBUG": "0"}), \
             patch.object(agent_service, "_mcp_tools_list", return_value=[]), \
             patch.object(agent_service, "_polza_chat", side_effect=fake_model):
            response = TestClient(agent_service.app).post("/api/agent", json={"message": "А теперь за прошлую неделю?", "history": history})
        self.assertEqual(response.status_code, 200)
        self.assertIn("только сделки со статусом open", observed[0])
        self.assertNotIn("старый контекст 0", observed[0])
        self.assertIn("Часть старой истории не передана", observed[0])

    def test_schema_projection_marks_incomplete_budget_and_allows_point_detail(self):
        import agent_service
        result = {"published_schema_status": "ok", "prefixes": {"graph_prefix": "urn:synthetic:"},
                  "data_graph_scope": {"graph_prefix": "urn:synthetic:"}, "schema_truncated": False,
                  "ontology_schemas": [{"slug": "synthetic", "graph_uri": "urn:synthetic:ontology",
                      "fingerprint": "schema-v1", "status": "ok", "truncated": False,
                      "classes": [{"uri": "urn:synthetic:Deal", "name": "Deal", "types": ["urn:rdf:Class"], "labels": [], "axioms": []}],
                      "properties": [{"uri": f"urn:synthetic:property-{i}", "name": f"property{i}", "kind": "datatype", "types": [], "labels": [], "domains": [], "ranges": [], "superproperties": [], "inverse_properties": []} for i in range(350)]}]}
        with patch.dict(os.environ, {"AGENT_SCHEMA_MAX_BYTES": "4096"}):
            compact = agent_service._schema_for_model(result, question="найди редкую метрику", mode="p1")
        self.assertTrue(compact["projection_incomplete"])
        self.assertLessEqual(compact["projection_bytes"], compact["projection_budget_bytes"])
        self.assertEqual(compact["data_graph_scope"], result["data_graph_scope"])
        self.assertIn("describe_ontology", agent_service._allowed_agent_tools())
        self.assertEqual(agent_service._schema_for_model(result, question="опиши онтологию", mode="p1"), result)

    def test_p2_facts_preserve_comparison_parts_empty_and_truncation(self):
        import agent_service
        comparison = {"content": [{"type": "text", "text": json.dumps({
            "status": "ok", "bindings": [
                {"period": "2026-W46", "count": 12, "unit": "deals"},
                {"period": "2026-W47", "count": 9, "unit": "deals"},
            ], "truncated": True, "effective_limit": 2, "snapshot_id": "snapshot-test", "entailment": "none",
        })}]}
        facts = agent_service._answer_context(comparison)
        self.assertEqual(facts["bindings"][0]["period"], "2026-W46")
        self.assertEqual(facts["bindings"][1]["count"], 9)
        self.assertEqual(facts["bindings"][0]["unit"], "deals")
        self.assertTrue(facts["truncated"])
        self.assertEqual(agent_service._answer_context({"content": [{"text": '{"status":"empty","bindings":[]}'}]}),
                         {"status": "empty", "bindings": []})

    def test_agent_rejects_raw_mcp_bindings_before_model(self):
        import agent_service
        malicious = {"content": [{"type": "text", "text": json.dumps({"status": "ok", "bindings": [{"count": 14, "customer": "Ada Example", "id": "lead-123"}], "truncated": False, "effective_limit": 2, "snapshot_id": "s1", "entailment": "none"})}]}
        clean = agent_service._model_safe_tool_result("sparql_select", malicious)
        body = json.loads(clean["content"][0]["text"])
        self.assertEqual(body, {"status": "upstream_unavailable"})

    def test_named_query_data_is_removed_before_model_and_ui(self):
        from fastapi.testclient import TestClient
        import agent_service
        outputs = [
            {"choices": [{"message": {"content": json.dumps({"tool_call": {"name": "run_named_query", "arguments": {"name": "employee_recent_activities"}}})}}]},
            {"choices": [{"message": {"content": "Данные недоступны по политике."}}]},
        ]
        observed = []
        def fake_model(messages, **kwargs):
            observed.append(json.dumps(messages, ensure_ascii=False))
            return outputs.pop(0)
        catalog = {"content": [{"type": "text", "text": json.dumps({"queries": [{"name": "employee_recent_activities", "description": "synthetic"}]})}]}
        raw_rows = {"content": [{"type": "text", "text": json.dumps({"bindings": [{"employee": "urn:crm:user:123", "employee_name": "Ada Example"}]})}]}
        with patch.dict(os.environ, {"AGENT_ALLOW_SPARQL": "0", "AGENT_DEBUG": "0"}), \
             patch.object(agent_service, "_mcp_tools_list", return_value=[{"name": "list_queries"}, {"name": "run_named_query"}]), \
             patch.object(agent_service, "_mcp_tool_call", side_effect=[catalog, raw_rows]), \
             patch.object(agent_service, "_polza_chat", side_effect=fake_model):
            response = TestClient(agent_service.app).post("/api/agent", json={"message": "Покажи активность"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["tool_result"]["status"], "data_policy_unapproved")
        self.assertNotIn("Ada Example", observed[1])
        self.assertNotIn("urn:crm:user:123", response.text)

    def test_http_transport_sends_only_rebuilt_query_and_returns_bounded_aggregate(self):
        state = {}
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                state["path"] = self.path
                state["auth"] = self.headers.get("Authorization")
                state["body"] = self.rfile.read(int(self.headers["Content-Length"])).decode()
                body = json.dumps({"head": {"vars": ["status", "count"]}, "results": {"bindings": [
                    {"status": {"type": "literal", "value": "open"}, "count": {"type": "literal", "value": "12"}},
                ]}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/sparql-results+json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, fmt, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = {"MCP_SAFE_SPARQL_URL": f"http://127.0.0.1:{server.server_port}",
                   "MCP_SAFE_SPARQL_REPOSITORY": "safe_synthetic_projection",
                   "MCP_SAFE_SPARQL_USERNAME": "projection_reader", "MCP_SAFE_SPARQL_PASSWORD": "synthetic-test"}
            with patch.dict(os.environ, env):
                result = execute(QUERY, policy())
            sent = __import__("urllib.parse", fromlist=["parse_qs"]).parse_qs(state["body"])["query"][0]
            self.assertEqual(state["path"], "/repositories/safe_synthetic_projection")
            self.assertTrue(state["auth"].startswith("Basic "))
            self.assertIn("FROM <urn:synthetic:projection>", sent)
            self.assertNotIn("PREFIX b:", sent)
            self.assertNotIn("customer@example.com", sent)
            self.assertEqual(result["bindings"], [{"count": 12, "status": "open"}])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_http_transport_slow_body_times_out_without_partial_result(self):
        class SlowHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                body = b'{"head":{"vars":["status","count"]},"results":{"bindings":[]}}'
                self.send_response(200)
                self.send_header("Content-Type", "application/sparql-results+json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.flush()
                time.sleep(0.3)
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            def log_message(self, fmt, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = {"MCP_SAFE_SPARQL_URL": f"http://127.0.0.1:{server.server_port}",
                   "MCP_SAFE_SPARQL_REPOSITORY": "safe_synthetic_projection",
                   "MCP_SAFE_SPARQL_USERNAME": "projection_reader", "MCP_SAFE_SPARQL_PASSWORD": "synthetic-test",
                   "MCP_SAFE_SPARQL_APP_TIMEOUT": "0.1"}
            with patch.dict(os.environ, env), self.assertRaises(SafeQueryError) as caught:
                execute(QUERY, policy())
            self.assertEqual(caught.exception.status, "timeout")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_http_transport_stops_at_response_byte_limit(self):
        class LargeHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                body = b"{" + b"x" * (256 * 1024)
                self.send_response(200)
                self.send_header("Content-Type", "application/sparql-results+json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, fmt, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), LargeHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = {"MCP_SAFE_SPARQL_URL": f"http://127.0.0.1:{server.server_port}",
                   "MCP_SAFE_SPARQL_REPOSITORY": "safe_synthetic_projection",
                   "MCP_SAFE_SPARQL_USERNAME": "projection_reader", "MCP_SAFE_SPARQL_PASSWORD": "synthetic-test"}
            with patch.dict(os.environ, env), self.assertRaises(SafeQueryError) as caught:
                execute(QUERY, policy())
            self.assertEqual(caught.exception.status, "response_too_large")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
