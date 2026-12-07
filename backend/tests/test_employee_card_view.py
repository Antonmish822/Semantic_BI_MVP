import json
import os
from contextlib import nullcontext
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from common.dashboard_releases import BUNDLED, ReleaseStore
from common.employee_card_sources import EMPLOYEE_IRI_PREFIX
from services.analytics.app import app
from services.analytics.dashboard_schema import release_scope


SECRET = "viewer-gateway-key-" * 3
PROJECTION = "a" * 64
QUERY_A = "1" * 32
QUERY_B = "2" * 32


def source(query_id):
    return {"id": query_id, "revision": "b" * 64, "projection_id": PROJECTION, "effective_limit": 30,
            "columns": {"count": "integer", "day": "date"}, "parameters": {"employee_id": "employee_id"}}


def block(iri, kind, query_id=QUERY_A, **extra):
    return {"iri": iri, "kind": kind, "label": iri, "source_id": query_id, **extra}


class EmployeeCardViewTests(unittest.TestCase):
    def test_metric_periods_are_independent_shared_blocks_execute_once_and_null_is_empty(self):
        from datetime import datetime, timezone
        from services.analytics.employee_cards import _render
        now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
        def metric(key, period):
            return {"id": QUERY_A, "key": key, "projection_id": PROJECTION, "effective_limit": 1,
                    "parameters": {"date_from": "dateTime", "date_to": "dateTime"}, "period": period,
                    "columns": {"response_minutes": "number", "sample_size": "integer"}, "nullable_columns": ["response_minutes"]}
        first = metric("ten", {"kind": "relative", "days": 10})
        second = metric("month", {"kind": "absolute", "start": "2026-11-01T00:00:00+00:00", "end": "2026-12-01T00:00:00+00:00"})
        card = {"sources": [first, second], "blocks": [
            block("average", "number", "ten", value_column="response_minutes", row_selection="single_value"),
            block("sample", "number", "ten", value_column="sample_size", row_selection="single_value"),
            block("other", "number", "month", value_column="response_minutes", row_selection="single_value")]}
        def execute(source, employee_id, parameters):
            self.assertEqual(employee_id, "42")
            if source["key"] == "ten":
                self.assertEqual(parameters, {"date_from": "2026-11-30T12:00:00+00:00", "date_to": "2026-12-10T12:00:00+00:00"})
            else:
                self.assertEqual(parameters["date_from"], "2026-11-01T00:00:00+00:00")
            return {"status": "ok", "columns": source["columns"], "projection_id": PROJECTION, "truncated": False,
                    "bindings": [{"response_minutes": None if source["key"] == "ten" else 0, "sample_size": 0}]}
        with patch("services.analytics.employee_cards._execute_source", side_effect=execute) as run:
            rows = {row["iri"]: row for row in _render(card, "42", now)}
            self.assertEqual(rows["average"]["status"], "empty")
            self.assertEqual(rows["sample"]["data"], {"value": 0})
            self.assertEqual(rows["other"]["data"], {"value": 0})
            self.assertEqual(run.call_count, 2)

    def test_repository_view_does_not_require_manual_projection_id(self):
        from common.employee_card_sources import repository_projection_id
        from services.analytics.employee_cards import _ready, _render
        from common.rdf_transport import rdf_store_config
        with patch.dict(os.environ, {"EMPLOYEE_CARD_VIEW_PROJECTION_ID": "", "RDF_URL": "http://fixture",
                                    "GRAPHDB_REPOSITORY": "cards", "GRAPH_PREFIX": "urn:fixture:"}):
            projection = repository_projection_id(rdf_store_config())
            source = {"id": QUERY_A, "mode": "repository", "projection_id": projection,
                      "parameters": {}, "columns": {"subject": "string"}, "effective_limit": 10}
            card = {"sources": [source], "blocks": [block("table", "table", columns=[{"column": "subject"}])]}
            self.assertTrue(_ready())
            result = {"status": "ok", "projection_id": projection, "columns": source["columns"],
                      "truncated": False, "bindings": [{"subject": "Звонок"}]}
            with patch("services.analytics.employee_cards._execute_source", return_value=result) as execute:
                self.assertEqual(list(_render(card, "42"))[0]["data"], [["Звонок"]])
                execute.assert_called_once()
                with patch.dict(os.environ, {"GRAPHDB_REPOSITORY": "other"}):
                    self.assertEqual(list(_render(card, "42"))[0]["status"], "source_unavailable")
                execute.assert_called_once()

    def test_fixed_employee_detail_rows_render_in_table_and_reject_wrong_projection(self):
        detail = source(QUERY_A)
        detail["parameters"] = {}
        detail["columns"] = {"activityDate": "string", "subject": "string", "leadTitle": "string"}
        detail["effective_limit"] = 10
        self.card["sources"] = [detail]
        self.card["blocks"] = [block("lead-activities", "table", columns=[
            {"column": "activityDate", "label": "Дата"}, {"column": "subject", "label": "Тема"},
            {"column": "leadTitle", "label": "Лид"}])]
        self.generation = self.publish()
        result = {"status": "ok", "projection_id": PROJECTION, "columns": detail["columns"],
                  "truncated": False, "bindings": [
                      {"activityDate": "2026-12-01T10:00:00+00:00", "subject": "Звонок", "leadTitle": "Лид"},
                      {"activityDate": "2026-12-01T09:00:00+00:00", "subject": "", "leadTitle": ""}]}
        with patch("services.analytics.employee_cards.create_store_client", return_value=self.store_client), \
                patch("services.analytics.employee_cards.effective_employees_profile", return_value=self.profile), \
                patch("services.analytics.employee_cards.find_employees", return_value=[self.card["employee"]]), \
                patch("services.analytics.employee_cards._execute_source", return_value=result) as execute:
            response = self.post()
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["blocks"][0]["data"], [
                ["2026-12-01T10:00:00+00:00", "Звонок", "Лид"],
                ["2026-12-01T09:00:00+00:00", "", ""]])
            execute.assert_called_once()
            with patch.dict(os.environ, {"EMPLOYEE_CARD_VIEW_PROJECTION_ID": "9" * 64}):
                self.assertEqual(self.post().json()["blocks"][0]["status"], "source_unavailable")
            execute.assert_called_once()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SimpleNamespace(backend="graphdb", query_url="http://fixture", graph_prefix="urn:fixture:", timeout=8)
        self.iri = EMPLOYEE_IRI_PREFIX + "42"
        self.profile = SimpleNamespace(generation=0, user_class=None)
        self.env = {
            "DASHBOARD_SCHEMA_ENABLED": "1", "DASHBOARD_RELEASES_ENABLED": "1",
            "EMPLOYEE_CARD_VIEW_PROJECTION_ID": PROJECTION, "EMPLOYEE_CARD_VIEW_SECRET": SECRET,
            "EMPLOYEE_CARD_INTERNAL_SECRET": "catalog-secret-" * 3, "EMPLOYEE_CARD_AGENT_URL": "http://agent",
            "DASHBOARD_RELEASE_DB": str(Path(tmp.name) / "releases.sqlite3"),
        }
        env = patch.dict(os.environ, self.env)
        env.start()
        self.addCleanup(env.stop)
        self.store = ReleaseStore(page="employee-cards", partition=f"{release_scope(store)}:{self.iri}")
        self.card = {"schema_version": 1, "employee": {"iri": self.iri, "label": "Сотрудник"},
                     "label": "Активности", "sources": [source(QUERY_A), source(QUERY_B)], "blocks": [
                         block("latest", "number", value_column="count", date_column="day", row_selection="latest_date"),
                         block("table", "table", columns=[{"column": "count", "label": "Количество"}]),
                         block("timeline", "line", date_column="day", value_column="count"),
                         block("other", "table", QUERY_B, columns=[{"column": "day", "label": "Дата"}]),
                     ]}
        self.generation = self.publish()
        self.headers = {"x-employee-card-view-secret": SECRET, "x-authenticated-user": "viewer"}
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.store_client = store

    def publish(self):
        preview, _ = self.store.stage("author", self.store.identifier(self.store.active()), json.dumps(self.card),
                                      "dashboard-employee-42", "f" * 64, "Активности", self.store.partition)
        return self.store.activate("author", preview, self.store.partition, lambda *_: nullcontext())

    def post(self, **overrides):
        return self.client.post("/api/employee-cards/42/data", headers=self.headers,
                                json={"card_release": self.generation, "profile_generation": 0, **overrides})

    def test_scoped_schema_shared_execution_and_isolated_source_failure(self):
        def execute(pinned, employee_id):
            self.assertEqual(employee_id, "42")
            if pinned["id"] == QUERY_B:
                return None
            return {"status": "ok", "projection_id": PROJECTION, "columns": pinned["columns"],
                    "truncated": False, "bindings": [{"count": 12, "day": "2026-12-03"},
                                                     {"count": 0, "day": "2026-12-01"}]}

        with patch("services.analytics.employee_cards.create_store_client", return_value=self.store_client), \
                patch("services.analytics.employee_cards.effective_employees_profile", return_value=self.profile), \
                patch("services.analytics.employee_cards.find_employees", return_value=[self.card["employee"]]), \
                patch("services.analytics.employee_cards._execute_source", side_effect=execute) as run:
            response = self.client.get("/api/employee-cards/42/schema", headers=self.headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["card_release"], self.generation)
            self.assertNotIn("sources", response.json())
            run.assert_not_called()
            response = self.post()
            self.assertEqual(response.status_code, 200, response.text)
            rows = {item["iri"]: item for item in response.json()["blocks"]}
            self.assertEqual(rows["latest"]["data"], {"value": 12, "date": "2026-12-03"})
            self.assertEqual(rows["table"]["data"], [[12], [0]])
            self.assertEqual(rows["timeline"]["data"], [{"label": "2026-12-01", "value": 0},
                                                        {"label": "2026-12-03", "value": 12}])
            self.assertEqual(rows["other"]["status"], "source_unavailable")
            self.assertEqual(run.call_count, 2)

    def test_rejects_stale_profile_other_employee_and_untrusted_access(self):
        with patch("services.analytics.employee_cards.create_store_client", return_value=self.store_client), \
                patch("services.analytics.employee_cards.effective_employees_profile", return_value=self.profile), \
                patch("services.analytics.employee_cards.find_employees", return_value=[self.card["employee"]]) as directory, \
                patch("services.analytics.employee_cards._execute_source") as run:
            self.assertEqual(self.client.get("/api/employee-cards/42/schema").status_code, 403)
            self.assertEqual(self.post(profile_generation="f" * 64).status_code, 409)
            self.assertEqual(self.post(employee_id="73").status_code, 422)
            self.assertEqual(self.post(card_release="0" * 64).status_code, 409)
            directory.return_value = []
            self.assertEqual(self.post().status_code, 404)
            run.assert_not_called()

    def test_roll_back_removes_link_and_wrong_projection_never_runs(self):
        from services.analytics.employee_cards import mark_available_cards
        request = SimpleNamespace(headers={"X-Employee-Card-View-Secret": SECRET, "x-authenticated-user": "viewer"})
        entries = [{"uri": self.iri}, {"uri": EMPLOYEE_IRI_PREFIX + "73"}]
        mark_available_cards(request, self.store_client, entries)
        self.assertEqual([row.get("card_available") for row in entries], [True, None])
        with patch("services.analytics.employee_cards.create_store_client", return_value=self.store_client), \
                patch("services.analytics.employee_cards.effective_employees_profile", return_value=self.profile), \
                patch("services.analytics.employee_cards.find_employees", return_value=[self.card["employee"]]), \
                patch("services.analytics.employee_cards._execute_source") as run, \
                patch.dict(os.environ, {"EMPLOYEE_CARD_VIEW_PROJECTION_ID": "9" * 64}):
            response = self.post()
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual({row["status"] for row in response.json()["blocks"]}, {"source_unavailable"})
            run.assert_not_called()
        self.store.rollback("author", self.generation, BUNDLED, self.store.partition, lambda *_: None)
        cleared = [{"uri": self.iri}]
        mark_available_cards(request, self.store_client, cleared)
        self.assertNotIn("card_available", cleared[0])

    def test_visibility_change_during_execution_discards_rows(self):
        with patch("services.analytics.employee_cards.create_store_client", return_value=self.store_client), \
                patch("services.analytics.employee_cards.effective_employees_profile", return_value=self.profile), \
                patch("services.analytics.employee_cards.find_employees", side_effect=[[self.card["employee"]], []]), \
                patch("services.analytics.employee_cards._execute_source", return_value=None):
            response = self.post()
            self.assertEqual(response.status_code, 404, response.text)
            self.assertNotIn("blocks", response.json())

    def test_bundled_portfolio_uses_existing_cache_without_storing_card_links(self):
        stored = {"available": True, "backend": "graphdb", "employees": [{"uri": self.iri}]}
        with patch("services.analytics.app._profile_generation", return_value=self.profile), \
                patch("services.analytics.app._dashboard_store", return_value=self.store_client), \
                patch("services.analytics.app.get_pulse", return_value=stored) as pulse, \
                patch("services.analytics.app.get_categories", return_value=[]):
            response = self.client.get("/api/employee-portfolio?generation=0", headers=self.headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["employees"][0]["card_available"])
            self.assertNotIn("card_available", stored["employees"][0])
            pulse.assert_called_once_with("all")
