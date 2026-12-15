"""Resolve canonical employees in the visible class of the current CRM projection."""
from rdflib import Literal, URIRef

from common.employee_card_sources import EMPLOYEE_IRI_PREFIX, valid_employee_id


def employee_iri(value):
    return isinstance(value, str) and value.startswith(EMPLOYEE_IRI_PREFIX) and valid_employee_id(
        value[len(EMPLOYEE_IRI_PREFIX):])


def _name_filter(field, value):
    return f'FILTER(LCASE(REPLACE(STR(?{field}), "^\\\\s+|\\\\s+$", "")) = {Literal(value.lower()).n3()})'


def find_employees(store, profile, identity):
    if "iri" in identity:
        if not employee_iri(identity["iri"]):
            return []
        match = f"VALUES ?employee {{ {URIRef(identity['iri']).n3()} }}"
    else:
        match = "?employee b24:lastName ?last . " + _name_filter("last", identity["last_name"])
        if "first_name" in identity:
            match += " ?employee b24:firstName ?first . " + _name_filter("first", identity["first_name"])
    clauses = store._user_clauses(profile.user_class)
    graph_scope = Literal(store.graph_prefix + "user:").n3()
    iri_pattern = Literal("^" + EMPLOYEE_IRI_PREFIX.replace(".", "[.]") + "[1-9][0-9]{0,18}$").n3()
    query = f"""PREFIX b24: <https://example.org/bitrix24#>
SELECT ?employee (MIN(STR(?full_name)) AS ?label)
FROM <http://www.ontotext.com/disable-sameAs>
WHERE {{
  GRAPH ?user_graph {{
    ?employee ?identity_field ?identity_value .
    VALUES ?identity_field {{ b24:firstName b24:lastName b24:fullName b24:active b24:department }}
    {match}
    OPTIONAL {{ ?employee b24:fullName ?full_name }}
  }}
  FILTER(STRSTARTS(STR(?user_graph), {graph_scope}))
  FILTER(REGEX(STR(?employee), {iri_pattern}))
  {clauses.get("# dashboard:employee-class", "")}
}}
GROUP BY ?employee
LIMIT 2"""
    people = []
    for row in store.select(query, explicit_only=True):
        iri = row.get("employee", {}).get("value")
        if employee_iri(iri):
            name = row.get("label", {}).get("value") or iri
            people.append({"iri": iri, "label": name[:160]})
    return people
