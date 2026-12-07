import json
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import agent_service as agent
from mcp.chat_tables import ChatTables
from mcp import mcp_server, safe_sparql

REAL = {
    "GRAPHDB_REPOSITORY": "bitrix24", "MCP_SAFE_SPARQL_REPOSITORY": "bitrix24",
    "GATEWAY_AGENT_SECRET": "fixture", "MCP_AUTH_TOKEN": "fixture", "MCP_PRIVATE_SELECT": "1", "MCP_ENABLE_SAFE_SPARQL": "1",
    "MCP_SAFE_SPARQL_URL": "http://graphdb:7200", "MCP_SAFE_SPARQL_USERNAME": "semantic_bi_agent_reader",
    "MCP_SAFE_SPARQL_PASSWORD": "fixture", "AGENT_ALLOW_SPARQL": "1",
}
ROWS = 'SELECT ?title WHERE { GRAPH ?g { ?deal <https://example.org/bitrix24#title> ?title } } LIMIT 1'
RANK = ('SELECT ?code (COUNT(DISTINCT ?deal) AS ?count) WHERE { GRAPH ?g { '
        '?deal <https://example.org/bitrix24#categoryCode> ?code ; <https://example.org/bitrix24#stageSemantic> "P" } } '
        'GROUP BY ?code ORDER BY DESC(?count) LIMIT 5')


class PrivateAgentTests(unittest.TestCase):
    def test_api_plans_once_per_question_and_never_resends_results_or_history(self):
        questions = ['Покажи одну сделку', 'Топ категорий по активным сделкам']
        outputs = iter([ROWS, RANK])
        def model(messages, **kwargs):
            self.assertEqual(len(messages), 2)
            self.assertEqual(messages[0]['role'], 'system')
            self.assertIn(messages[1]['content'], questions)
            self.assertNotIn('CRM_CANARY', json.dumps(messages))
            return {'choices': [{'message': {'content': json.dumps({'query': next(outputs)})}}]}
        def query(name, arguments, request_id):
            return mcp_server._handle_tool_call(name, arguments, request_id)
        def database(sparql, **kwargs):
            self.assertFalse(kwargs['anonymous'])
            values = {'title': 'CRM_CANARY'} if sparql == ROWS else {'code': 'CRM_CANARY', 'count': '235'}
            return [{k: {'type': 'literal', 'value': v} for k, v in values.items()}], 400

        with patch.dict(os.environ, REAL, clear=True), patch.object(agent, '_polza_chat', side_effect=model) as provider, \
                patch.object(agent, '_mcp_tools_list', side_effect=lambda *a: mcp_server._tool_schemas()), \
                patch.object(agent, '_mcp_tool_call', side_effect=query), patch.object(safe_sparql, '_transport', side_effect=database):
            for question in questions:
                raw = json.dumps({'message': question, 'session_id': 'same',
                                  'history': [{'role': 'assistant', 'content': 'CRM_CANARY'}]}).encode()
                response = agent._run_agent(raw, 'test', 'signed-in-user')
                self.assertEqual(response.status_code, 200, response.body)
                data = json.loads(response.body)
                self.assertIn('CRM_CANARY', data['result_table']['rows'][0])
                self.assertEqual(data['history'], [])
                self.assertEqual(response.headers['cache-control'], 'no-store')
                with TestClient(agent.app) as client:
                    ref = {"result_ref": data["result_ref"]}
                    headers = {"X-Gateway-Secret": "fixture", "X-Authenticated-User": "signed-in-user"}
                    restored = client.post("/api/agent/result", json=ref, headers=headers)
                    self.assertEqual(restored.status_code, 200)
                    self.assertEqual(restored.json(), data["result_table"])
                    self.assertEqual(restored.headers["cache-control"], "no-store")
                    for user, status in [("someone-else", 404), ("anonymous", 401)]:
                        denied = client.post("/api/agent/result", json=ref, headers={**headers, "X-Authenticated-User": user})
                        self.assertEqual(denied.status_code, status)
                        self.assertNotIn("CRM_CANARY", denied.text)
                    self.assertEqual(client.post("/api/agent/result", json=ref).status_code, 403)
            self.assertEqual(provider.call_count, 2)

    def test_table_snapshot_expires_and_storage_is_bounded(self):
        cache = ChatTables()
        cache.per_owner = 1
        cache.max_entries = 2
        table = {"columns": ["name"], "rows": [["sample"]]}
        with patch("mcp.chat_tables.time.monotonic", return_value=100):
            first = cache.save("one", table)
            second = cache.save("one", table)
            self.assertIsNone(cache.read("one", first))
            self.assertEqual(json.loads(cache.read("one", second)), table)
            third = cache.save("two", table)
            cache.save("three", table)
            self.assertIsNone(cache.read("one", second))
            cache.max_bytes = len(cache.read("two", third))
            fourth = cache.save("four", table)
            self.assertIsNone(cache.read("two", third))
            self.assertIsNotNone(cache.read("four", fourth))
        with patch("mcp.chat_tables.time.monotonic", return_value=100 + cache.ttl):
            self.assertIsNone(cache.read("four", fourth))


    def test_incomplete_credentials_wrong_role_and_anonymous_mode_fail_closed(self):
        for override in [{'MCP_SAFE_SPARQL_USERNAME':'semantic_bi_prod'}, {'MCP_SAFE_SPARQL_PASSWORD':''},
                         {'MCP_SAFE_SPARQL_SYNTHETIC_ANONYMOUS':'1'}, {'MCP_SAFE_SPARQL_SYNTHETIC_REPOSITORY':'1'}]:
            with self.subTest(override=override), patch.dict(os.environ, {**REAL, **override}, clear=True):
                self.assertIsNone(safe_sparql.select_mode())
                with self.assertRaises(safe_sparql.SafeQueryError):
                    safe_sparql.execute_private_select(ROWS, request_id='test')

    def test_missing_user_and_tool_errors_do_not_call_provider_with_results(self):
        with patch.dict(os.environ, REAL, clear=True), patch.object(agent, '_polza_chat') as provider:
            self.assertEqual(agent._run_agent(b'{"message":"test"}', 'test').status_code, 401)
            provider.assert_not_called()
            provider.return_value = {'choices':[{'message':{'content':json.dumps({'query':ROWS})}}]}
            with patch.object(agent, '_mcp_tools_list', return_value=mcp_server._tool_schemas()), \
                    patch.object(agent, '_mcp_tool_call', return_value={'content':[{'text':'CRM_CANARY'}]}):
                response = agent._run_agent(b'{"message":"test"}', 'test', 'user')
                self.assertEqual(response.status_code, 400)
                self.assertNotIn(b'CRM_CANARY', response.body)
                provider.assert_called_once()
