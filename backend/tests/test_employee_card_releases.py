import os
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from rdflib import Dataset, Literal, Namespace, URIRef

from ontology_admin import OntologyError, parse_ttl, save_text
from services.analytics.domain import RDFStoreClient
from services.analytics.employees_profile import EmployeesProfile
from services.ontology import app as ontology
from services.ontology.employee_card_editor import _resolve_employee
from services.ontology.employee_card_schema import compile_card, read_identity


SECRET = "editor-secret-" * 3
SOURCE = "1" * 32
OTHER = "2" * 32
REVISION = "3" * 64
PROJECTION = "4" * 64
EMPLOYEE = "https://example.org/bitrix24/user/"


def turtle(slug, employee, source, table=False):
    block = ('def:Block a card:Table ; rdfs:label "Таблица" ; '
             'card:columns ( [ card:column "count" ; rdfs:label "Количество" ] ) .' if table else
             'def:Block a card:Number ; rdfs:label "Количество" ; card:valueColumn "count" .')
    return f"""
@prefix card: <urn:crm-pulse:employee-card:> .
@prefix def: <urn:crm-pulse:dashboard-class:> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<urn:bitrix24:ontology:{slug}> a owl:Ontology .
def:Card a card:EmployeeCard ; card:forEmployee <{EMPLOYEE}{employee}> ;
    card:source def:Query ; card:blocks (def:Block) .
def:Query a card:PublishedQuerySource ; card:queryId "{source}" ;
    card:parameter [ card:name "employee_id" ; card:from card:SelectedEmployeeId ] .
{block}
"""


class EmployeeCardReleaseTests(unittest.TestCase):
    def test_missing_query_and_invalid_query_report_different_errors(self):
        import httpx
        from services.ontology.employee_card_editor import _describe_source
        for code, body, expected in ((404, {"status": "source_not_found"}, "не найден в каталоге"),
                                      (422, {"status": "invalid_query"}, "формату источника"),
                                      (422, {"status": "scope_denied"}, "сотрудника или графов")):
            response = httpx.Response(code, json=body, request=httpx.Request("POST", "http://agent/prepare"))
            with self.subTest(code=code, body=body), patch("services.ontology.employee_card_editor.httpx.post", return_value=response):
                with self.assertRaises(OntologyError) as error:
                    _describe_source(SOURCE, "42")
                self.assertIn(expected, str(error.exception))

    def test_metric_period_is_pinned_and_same_query_with_different_periods_is_independent(self):
        ttl = f'''@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix card: <urn:crm-pulse:employee-card:> .
@prefix def: <urn:fixture:> .
<urn:bitrix24:ontology:dashboard-employee-42> a owl:Ontology .
def:Card a card:EmployeeCard ; card:forEmployee <{EMPLOYEE}42> ; card:blocks (def:A def:B) .
def:Q1 a card:PublishedQuerySource ; card:queryId "{SOURCE}" ;
 card:parameter [ card:name "date_from" ; card:from card:PeriodStart ], [ card:name "date_to" ; card:from card:PeriodEnd ] ;
 card:period [ card:lastDays 10 ] .
def:Q2 a card:PublishedQuerySource ; card:queryId "{SOURCE}" ;
 card:parameter [ card:name "date_from" ; card:from card:PeriodStart ], [ card:name "date_to" ; card:from card:PeriodEnd ] ;
 card:period [ card:lastDays 30 ] .
def:A a card:Number ; rdfs:label "10 дней" ; card:source def:Q1 ; card:valueColumn "response_minutes" ; card:format card:Minutes .
def:B a card:Number ; rdfs:label "30 дней" ; card:source def:Q2 ; card:valueColumn "response_minutes" ; card:format card:Minutes .'''
        contract = {"id": SOURCE, "revision": REVISION, "projection_id": PROJECTION, "effective_limit": 1,
                    "parameters": {"date_from": "dateTime", "date_to": "dateTime"}, "columns": {"response_minutes": "number"},
                    "nullable_columns": ["response_minutes"], "mode": "repository"}
        graph = parse_ttl(ttl, "dashboard-employee-42")
        card, identity = read_identity(graph)
        result = compile_card(graph, card, {"iri": identity["iri"], "label": "Шульгин"}, lambda *args: contract)
        self.assertEqual(len(result["sources"]), 2)
        self.assertNotEqual(result["blocks"][0]["source_id"], result["blocks"][1]["source_id"])
        self.assertEqual(result["sources"][0]["period"], {"kind": "relative", "days": 10})
        self.assertEqual(result["blocks"][0]["format"], "minutes")
        for invalid in (ttl.replace("card:lastDays 10", "card:lastDays 0"),
                        ttl.replace("card:from card:PeriodEnd", "card:from card:SelectedEmployeeId")):
            g = parse_ttl(invalid, "dashboard-employee-42")
            with self.assertRaises(OntologyError):
                compile_card(g, card, {"iri": identity["iri"], "label": "Шульгин"}, lambda *args: contract)

    def test_disabled_source_reports_configuration_reason_without_echoing_upstream(self):
        import httpx
        from services.ontology.employee_card_editor import _describe_source
        cases = [
            ({"status": "disabled", "reason": "synthetic_mode_enabled"}, "MCP_SAFE_SPARQL_SYNTHETIC_REPOSITORY=0"),
            ({"status": "disabled", "reason": "projection_policy_invalid"}, "MCP_SAFE_SPARQL_POLICY_JSON"),
            ({"status": "disabled", "reason": "card_secrets_invalid"}, "EMPLOYEE_CARD_INTERNAL_SECRET"),
            ({"status": "disabled"}, "Проверка источников карточек отключена"),
            ({"status": "unknown", "error": "sensitive-upstream-body"}, "Не удалось проверить источник"),
        ]
        for body, expected in cases:
            with self.subTest(body=body), patch("services.ontology.employee_card_editor.httpx.post", return_value=
                    httpx.Response(503, json=body, request=httpx.Request("POST", "http://agent/prepare"))):
                with self.assertRaises(OntologyError) as error:
                    _describe_source(SOURCE, "42")
                self.assertIn(expected, str(error.exception))
                self.assertNotIn("sensitive-upstream-body", str(error.exception))

    def test_source_surname_must_resolve_to_the_card_employee(self):
        from services.ontology.employee_card_editor import _describe_source
        from types import SimpleNamespace
        result = {"id": SOURCE, "employee_identity": {"last_name": "Шульгин"}, "parameters": {}}
        response = SimpleNamespace(status_code=200, json=lambda: result, raise_for_status=lambda: None)
        with patch("services.ontology.employee_card_editor.httpx.post", return_value=response), \
                patch("services.ontology.employee_card_editor._resolve_employee",
                      return_value={"iri": EMPLOYEE + "42", "label": "Шульгин"}) as resolve:
            self.assertEqual(_describe_source(SOURCE, "42"), result)
            resolve.assert_called_with({"last_name": "Шульгин"})
            with self.assertRaises(OntologyError):
                _describe_source(SOURCE, "73")
            resolve.side_effect = OntologyError(422, "Найдено несколько сотрудников")
            with self.assertRaises(OntologyError):
                _describe_source(SOURCE, "42")

    def test_fixed_employee_source_without_parameter_is_valid_only_for_matching_contract(self):
        from ontology_admin import parse_ttl, OntologyError
        slug = "dashboard-employee-42"
        ttl = turtle(slug, "42", SOURCE, table=True)
        ttl = ttl.replace(';\n    card:parameter [ card:name "employee_id" ; card:from card:SelectedEmployeeId ] .', '.')
        graph = parse_ttl(ttl, slug)
        _, identity = read_identity(graph)
        contract = {"id": SOURCE, "revision": REVISION, "parameters": {}, "columns": {"subject": "string"},
                    "effective_limit": 10, "projection_id": PROJECTION}
        ttl = ttl.replace('card:column "count"', 'card:column "subject"')
        graph = parse_ttl(ttl, slug)
        card, _ = read_identity(graph)
        compiled = compile_card(graph, card, {"iri": identity["iri"], "label": "Шульгин"},
                                lambda _, employee_id: contract if employee_id == "42" else None)
        self.assertEqual(compiled["sources"][0]["parameters"], {})
        self.assertEqual(compiled["blocks"][0]["columns"][0]["column"], "subject")
        with self.assertRaises(OntologyError):
            compile_card(parse_ttl(turtle(slug, "42", SOURCE), slug), card,
                         {"iri": identity["iri"], "label": "Шульгин"}, lambda _: contract)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        env = patch.dict(os.environ, {
            "DASHBOARD_SCHEMA_ENABLED": "1", "DASHBOARD_RELEASES_ENABLED": "1",
            "DASHBOARD_INTERNAL_SECRET": SECRET, "EMPLOYEE_CARD_INTERNAL_SECRET": "card-secret-" * 3,
            "EMPLOYEE_CARD_AGENT_URL": "http://agent-service:8091",
            "DASHBOARD_RELEASE_DB": str(self.directory / "releases.sqlite3"), "PUBLIC_ORIGIN": "http://testserver",
        })
        env.start()
        self.addCleanup(env.stop)
        directory = patch.object(ontology, "ONTOLOGY_DIR", self.directory)
        directory.start()
        self.addCleanup(directory.stop)
        self.client = TestClient(ontology.app)
        self.addCleanup(self.client.close)

    def call(self, action, saved, actor="someone", code=200, **extra):
        slug, sha = saved
        response = self.client.post(f"/api/dashboard-classifications/employee-card-{action}",
                                    headers={"x-dashboard-secret": SECRET, "x-authenticated-user": actor,
                                             "Origin": "http://testserver"},
                                    json={"slug": slug, "source_sha": sha, **extra})
        self.assertEqual(response.status_code, code, response.text)
        return response.json()

    def save(self, employee, query=SOURCE, *, table=False, sha=None):
        slug = f"dashboard-employee-{employee}"
        return slug, save_text(self.directory, slug, turtle(slug, employee, query, table), sha, create=sha is None)

    def test_isolated_releases_conflicts_and_pinned_sources(self):
        def describe(query_id):
            return {"id": query_id, "revision": REVISION, "parameters": {"employee_id": "employee_id"},
                    "columns": {"count": "integer"}, "effective_limit": 100, "projection_id": PROJECTION}

        one = self.save(42)
        two = self.save(73, table=True)
        with patch("services.ontology.employee_card_editor._data_scope", return_value="crm"), \
                patch("services.ontology.employee_card_editor._resolve_employee",
                      side_effect=lambda identity: {"iri": identity["iri"], "label": "Сотрудник"}), \
                patch("services.ontology.employee_card_editor._describe_source", side_effect=describe):
            first = self.call("preview", one)
            second = self.call("preview", two)
            concurrent = self.call("preview", one)
            self.assertEqual(first["card"]["blocks"][0]["kind"], "number")
            self.assertEqual(second["card"]["blocks"][0]["kind"], "table")
            self.call("activate", one, actor="other", preview_id=first["preview_id"], code=409)
            a = self.call("activate", one, preview_id=first["preview_id"])["release_id"]
            self.call("activate", one, preview_id=concurrent["preview_id"], code=409)
            b = self.call("activate", two, preview_id=second["preview_id"])["release_id"]
            edited = self.save(42, OTHER, sha=one[1])
            self.assertEqual(self.call("history", edited)["card"]["sources"][0]["id"], SOURCE)
            candidate = self.call("preview", edited)
            self.assertEqual(candidate["card"]["sources"][0]["id"], OTHER)
            c = self.call("activate", edited, preview_id=candidate["preview_id"])["release_id"]
            self.assertEqual(self.call("history", edited)["card"]["sources"][0]["id"], OTHER)
            self.call("rollback", two, target=a, expected_release=b, code=409)
            self.call("rollback", edited, target=a, expected_release=c)
            self.assertEqual(self.call("history", edited)["card"]["sources"][0]["id"], SOURCE)
            self.assertEqual(self.call("history", two)["active_release"], b)

    def test_preview_requires_saved_revision_and_rejects_source_in_request(self):
        saved = self.save(42)
        denied = self.client.post("/api/dashboard-classifications/employee-card-preview",
                                  json={"slug": saved[0], "source_sha": saved[1]})
        self.assertEqual(denied.status_code, 403)
        self.call("preview", (saved[0], "0" * 64), code=409)
        self.call("preview", saved, query_id=OTHER, code=400)

    def test_existing_name_binding_keeps_its_history_after_crm_rename(self):
        slug = "dashboard-employee-ivanova"
        text = turtle(slug, 42, SOURCE).replace(f"card:forEmployee <{EMPLOYEE}42>", 'card:employeeLastName "Иванова"')
        saved = slug, save_text(self.directory, slug, text, None, create=True)
        contract = {"id": SOURCE, "revision": REVISION, "parameters": {"employee_id": "employee_id"},
                    "columns": {"count": "integer"}, "effective_limit": 100, "projection_id": PROJECTION}
        with patch("services.ontology.employee_card_editor._data_scope", return_value="crm"), \
                patch("services.ontology.employee_card_editor._resolve_employee",
                      return_value={"iri": EMPLOYEE + "42", "label": "Иванова"}) as resolve, \
                patch("services.ontology.employee_card_editor._describe_source", return_value=contract):
            preview = self.call("preview", saved)["preview_id"]
            active = self.call("activate", saved, preview_id=preview)["release_id"]
            resolve.return_value = {"iri": EMPLOYEE + "42", "label": "Петрова"}
            self.assertEqual(self.call("history", saved)["active_release"], active)
            resolve.assert_called_with({"iri": EMPLOYEE + "42"})
            self.call("rollback", saved, target="bundled", expected_release=active)
            resolve.assert_called_with({"iri": EMPLOYEE + "42"})

    def test_expired_source_contract_prevents_activation_and_restore(self):
        saved = self.save(42)
        contract = {"id": SOURCE, "revision": REVISION, "parameters": {"employee_id": "employee_id"},
                    "columns": {"count": "integer"}, "effective_limit": 100, "projection_id": PROJECTION}
        with patch("services.ontology.employee_card_editor._data_scope", return_value="crm"), \
                patch("services.ontology.employee_card_editor._resolve_employee",
                      return_value={"iri": EMPLOYEE + "42", "label": "Сотрудник"}), \
                patch("services.ontology.employee_card_editor._describe_source", return_value=contract):
            preview = self.call("preview", saved)["preview_id"]
            active = self.call("activate", saved, preview_id=preview)["release_id"]
            next_preview = self.call("preview", saved)["preview_id"]
            contract["projection_id"] = "9" * 64
            self.call("activate", saved, preview_id=next_preview, code=409)
            cleared = self.call("rollback", saved, target="bundled", expected_release=active)["release_id"]
            contract["projection_id"] = PROJECTION
            contract["revision"] = "9" * 64
            self.call("rollback", saved, target=active, expected_release=cleared, code=409)
            self.assertIsNone(self.call("history", saved)["card"])

    def test_compiler_rejects_unknown_column_and_duplicate_block(self):
        slug = "dashboard-employee-42"
        def compile_text(text):
            graph = parse_ttl(text, slug)
            card, identity = read_identity(graph)
            return compile_card(graph, card, identity, lambda query_id: {
                "id": query_id, "revision": REVISION, "parameters": {"employee_id": "employee_id"},
                "columns": {"count": "integer"}, "effective_limit": 100, "projection_id": PROJECTION,
            })

        text = turtle(slug, 42, SOURCE)
        with self.assertRaisesRegex(OntologyError, "Колонка"):
            compile_text(text.replace('valueColumn "count"', 'valueColumn "unavailable"'))
        with self.assertRaisesRegex(OntologyError, "повтор"):
            compile_text(text.replace("(def:Block)", "(def:Block def:Block)"))
        with self.assertRaisesRegex(OntologyError, "Недопустимое свойство"):
            compile_text(text.replace('card:from card:SelectedEmployeeId', 'card:value "42"'))

    def test_name_lookup_is_exact_and_confined_to_employee_graphs(self):
        b24 = Namespace("https://example.org/bitrix24#")
        dataset = Dataset()
        for id_, prefix, first, last in (
            ("42", "urn:fixture:user:", "Анна", " ИВАНОВА "),
            ("73", "urn:fixture:user:", "Мария", "Иванова"),
            ("88", "urn:other:user:", "Анна", "Иванова"),
        ):
            graph = dataset.graph(URIRef(prefix + id_))
            graph.add((URIRef(EMPLOYEE + id_), b24.firstName, Literal(first)))
            graph.add((URIRef(EMPLOYEE + id_), b24.lastName, Literal(last)))
            graph.add((URIRef(EMPLOYEE + id_), b24.fullName, Literal(f"{first} {last.strip()}")))

        def select(query, *, explicit_only):
            self.assertTrue(explicit_only)
            query = query.replace("FROM <http://www.ontotext.com/disable-sameAs>", "")
            return json.loads(dataset.query(query).serialize(format="json"))["results"]["bindings"]

        with patch("services.ontology.employee_card_editor.create_store_client") as create, \
                patch("services.ontology.employee_card_editor.effective_employees_profile", return_value=EmployeesProfile()):
            create.return_value.graph_prefix = "urn:fixture:"
            create.return_value.select.side_effect = select
            create.return_value._user_clauses.side_effect = lambda profile: RDFStoreClient._user_clauses(create.return_value, profile)
            self.assertEqual(_resolve_employee({"last_name": "Иванова", "first_name": "АННА"})["iri"], EMPLOYEE + "42")
            with self.assertRaisesRegex(OntologyError, "несколько"):
                _resolve_employee({"last_name": "Иванова"})
            with self.assertRaisesRegex(OntologyError, "не найден"):
                _resolve_employee({"iri": EMPLOYEE + "88"})
