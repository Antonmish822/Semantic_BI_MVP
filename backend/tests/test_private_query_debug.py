import json
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import agent_service as agent
from mcp import mcp_server, safe_sparql
from test_private_agent import REAL, ROWS


class PrivateQueryDebugTests(unittest.TestCase):
    def setUp(self):
        self.headers = {"X-Gateway-Secret": "fixture", "X-Authenticated-User": "signed-in-user"}
        self.client = TestClient(agent.app)
        self.environment = patch.dict(os.environ, REAL, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_saved_select_returns_rows_without_calling_model(self):
        def call(name, arguments, *args):
            return mcp_server._handle_tool_call(name, arguments, "test")
        with patch.object(agent, "_polza_chat") as provider, \
                patch.object(agent, "_mcp_tools_list", return_value=mcp_server._tool_schemas()), \
                patch.object(agent, "_mcp_tool_call", side_effect=call), \
                patch.object(safe_sparql, "_transport", return_value=(
                    [{"title": {"type": "literal", "value": "CRM_CANARY"}}], 20)) as db:
            response = self.client.post("/api/agent/query", json={"query": ROWS}, headers=self.headers)
            self.assertEqual(response.status_code, 200, response.text)
            result = json.loads(response.json()["tool_result"]["content"][0]["text"])
            self.assertEqual(result["mode"], safe_sparql.PRIVATE_MODE)
            self.assertEqual(result["bindings"][0]["title"]["value"], "CRM_CANARY")
            self.assertEqual(response.headers["cache-control"], "no-store")
            provider.assert_not_called()
            db.assert_called_once()

    def test_writes_external_service_and_anonymous_access_are_blocked(self):
        def call(name, arguments, *args):
            return mcp_server._handle_tool_call(name, arguments, "test")
        with patch.object(agent, "_polza_chat") as provider, \
                patch.object(agent, "_mcp_tools_list", return_value=mcp_server._tool_schemas()), \
                patch.object(agent, "_mcp_tool_call", side_effect=call), \
                patch.object(safe_sparql, "_transport") as db:
            for query in ["DELETE WHERE { ?s ?p ?o }", "SELECT * WHERE { SERVICE <https://example.org> { ?s ?p ?o } }"]:
                response = self.client.post("/api/agent/query", json={"query": query}, headers=self.headers)
                self.assertNotEqual(json.loads(response.json()["tool_result"]["content"][0]["text"])["status"], "ok")
            response = self.client.post("/api/agent/query", json={"query": ROWS},
                                        headers={**self.headers, "X-Authenticated-User": "anonymous"})
            self.assertEqual(response.status_code, 401)
            self.assertEqual(self.client.post("/api/agent/query", json={"query": ROWS}).status_code, 403)
            provider.assert_not_called()
            db.assert_not_called()

    def test_unexpected_mode_or_malformed_rows_are_not_returned(self):
        with patch.object(agent, "_mcp_tools_list", return_value=mcp_server._tool_schemas()), \
                patch.object(agent, "_mcp_tool_call") as call:
            for data in [
                {"status": "ok", "bindings": [{"title": "CRM_CANARY"}]},
                {"status": "ok", "mode": "synthetic", "bindings": [], "effective_limit": 1, "truncated": False},
            ]:
                call.return_value = {"content": [{"type": "text", "text": json.dumps(data)}]}
                response = self.client.post("/api/agent/query", json={"query": ROWS}, headers=self.headers)
                self.assertNotIn("CRM_CANARY", response.text)
                self.assertNotEqual(response.status_code, 200)
            with patch.object(agent, "_mcp_tools_list", return_value=[
                {"name": "sparql_select", "_meta": {"scope_mode": "projection"}}]):
                response = self.client.post("/api/agent/query", json={"query": ROWS}, headers=self.headers)
                self.assertEqual(response.status_code, 403)
