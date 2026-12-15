"""Compile the supported positive OWL fragment into deal property constraints."""

from dataclasses import dataclass
import re

from rdflib import BNode, Graph, Literal, Namespace, OWL, RDF, RDFS, URIRef, XSD


B24 = Namespace("https://example.org/bitrix24#")
FIELDS = {B24.stageSemantic, B24.stageCode}
LEAD_FIELDS = {B24.statusSemantic, B24.statusCode, B24.sourceCode}
USER_FIELDS = {B24.active, B24.department}
VALUE_CODE = re.compile(r"[A-Za-z0-9_.:-]{1,80}")


@dataclass(frozen=True)
class EntityClassification:
    iri: URIRef
    label: str
    conditions: tuple[tuple[URIRef, str], ...]

DealClassification = EntityClassification

def _one(graph: Graph, subject, predicate):
    values = list(graph.objects(subject, predicate))
    if len(values) != 1:
        raise ValueError(f"Expected exactly one value for {predicate}")
    return values[0]


def _list_members(graph: Graph, node):
    members = []
    while node != RDF.nil:
        if len(members) == 3 or not isinstance(node, BNode):
            raise ValueError("Пересечение должно содержать не более трёх элементов")
        members.append(_one(graph, node, RDF.first))
        node = _one(graph, node, RDF.rest)
    return members


def compile_deal_classification(graph: Graph, iri: URIRef) -> DealClassification:
    return _compile_classification(graph, iri, B24.Deal, FIELDS)


def compile_lead_classification(graph: Graph, iri: URIRef) -> EntityClassification:
    return _compile_classification(graph, iri, B24.Lead, LEAD_FIELDS)


def compile_user_classification(graph: Graph, iri: URIRef) -> EntityClassification:
    return _compile_classification(graph, iri, B24.User, USER_FIELDS)


def _compile_classification(graph: Graph, iri: URIRef, entity: URIRef, fields: set) -> EntityClassification:
    entity_name = str(entity).split("#")[-1]
    if set(graph.objects(iri, RDFS.subClassOf)) - {entity}:
        raise ValueError(f"Допустимый базовый класс — b24:{entity_name}")
    if set(graph.predicates(iri)) - {RDF.type, RDFS.subClassOf, OWL.equivalentClass, RDFS.label, RDFS.comment}:
        raise ValueError("Unsupported axiom on the deal dashboard class")
    if set(graph.objects(iri, RDF.type)) != {OWL.Class} or any(graph.subjects(OWL.equivalentClass, iri)):
        raise ValueError("Unsupported additional definition of the deal dashboard class")
    expression = _one(graph, iri, OWL.equivalentClass)
    if not isinstance(expression, BNode) or set(graph.predicates(expression)) - {RDF.type, OWL.intersectionOf}:
        raise ValueError("Expected an OWL intersection for the deal dashboard class")
    if set(graph.objects(expression, RDF.type)) - {OWL.Class}:
        raise ValueError("Unexpected type of deal intersection")
    members = _list_members(graph, _one(graph, expression, OWL.intersectionOf))
    if not 2 <= len(members) <= 3 or members.count(entity) != 1:
        raise ValueError(f"Пересечение должно включать b24:{entity_name} и одно или два ограничения")

    conditions = {}
    for member in members:
        if member == entity:
            continue
        if (not isinstance(member, BNode) or set(graph.objects(member, RDF.type)) != {OWL.Restriction}
                or set(graph.predicates(member)) != {RDF.type, OWL.onProperty, OWL.hasValue}):
            raise ValueError("Expected an OWL hasValue restriction")
        field = _one(graph, member, OWL.onProperty)
        value = _one(graph, member, OWL.hasValue)
        if field not in fields or field in conditions:
            raise ValueError("Unsupported or repeated property in deal restriction")
        if isinstance(value, Literal) and str(value).startswith("${"):
            if field == B24.stageSemantic:
                raise ValueError('Вместо переменной в b24:stageSemantic укажите код стадии. Для сделок в работе это "P".')
            raise ValueError(f"Вместо переменной в {graph.namespace_manager.normalizeUri(field)} укажите точный код из CRM.")
        datatypes = {None, XSD.string, XSD.boolean} if field == B24.active else {None, XSD.string}
        if (not isinstance(value, Literal) or value.language or value.ill_typed or value.datatype not in datatypes
                or not VALUE_CODE.fullmatch(str(value))):
            raise ValueError("Значение ограничения должно быть допустимым кодом или логическим значением для b24:active")
        if field == B24.active and str(value) not in {"true", "false"}:
            raise ValueError("Для b24:active укажите true или false")
        if field == B24.stageSemantic and str(value) not in {"P", "S", "F"}:
            raise ValueError("Unknown stage semantic code")
        conditions[field] = str(value)

    labels = [label for label in graph.objects(iri, RDFS.label) if isinstance(label, Literal)]
    russian = [label for label in labels if label.language == "ru"]
    preferred = russian or [label for label in labels if label.language is None]
    if len(preferred) != 1 or not 1 <= len(str(preferred[0]).strip()) <= 100 or not str(preferred[0]).isprintable():
        raise ValueError("Expected exactly one readable label for the deal class")
    return EntityClassification(iri, str(preferred[0]).strip(), tuple(sorted(conditions.items())))
