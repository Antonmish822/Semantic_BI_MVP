"""Compile the supported positive OWL fragment into deal property constraints."""

from dataclasses import dataclass
import re

from rdflib import BNode, Graph, Literal, Namespace, OWL, RDF, RDFS, URIRef, XSD


B24 = Namespace("https://example.org/bitrix24#")
FIELDS = {B24.stageSemantic, B24.stageCode}
VALUE_CODE = re.compile(r"[A-Za-z0-9_.:-]{1,80}")


@dataclass(frozen=True)
class DealClassification:
    iri: URIRef
    label: str
    conditions: tuple[tuple[URIRef, str], ...]


def _one(graph: Graph, subject, predicate):
    values = list(graph.objects(subject, predicate))
    if len(values) != 1:
        raise ValueError(f"Expected exactly one value for {predicate}")
    return values[0]


def _list_members(graph: Graph, node):
    members = []
    while node != RDF.nil:
        if len(members) == 3 or not isinstance(node, BNode):
            raise ValueError("Deal intersection must be a list of at most three members")
        members.append(_one(graph, node, RDF.first))
        node = _one(graph, node, RDF.rest)
    return members


def compile_deal_classification(graph: Graph, iri: URIRef) -> DealClassification:
    # An intersection with Deal already implies subclassing. Check any explicit parents as well.
    if set(graph.objects(iri, RDFS.subClassOf)) - {B24.Deal}:
        raise ValueError("The deal dashboard class may only declare Deal as its direct superclass")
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
    if not 2 <= len(members) <= 3 or members.count(B24.Deal) != 1:
        raise ValueError("An intersection must include Deal and one or two restrictions")

    conditions = {}
    for member in members:
        if member == B24.Deal:
            continue
        if (not isinstance(member, BNode) or set(graph.objects(member, RDF.type)) != {OWL.Restriction}
                or set(graph.predicates(member)) != {RDF.type, OWL.onProperty, OWL.hasValue}):
            raise ValueError("Expected an OWL hasValue restriction")
        field = _one(graph, member, OWL.onProperty)
        value = _one(graph, member, OWL.hasValue)
        if field not in FIELDS or field in conditions:
            raise ValueError("Unsupported or repeated property in deal restriction")
        if isinstance(value, Literal) and str(value).startswith("${"):
            if field == B24.stageSemantic:
                raise ValueError('Вместо переменной в b24:stageSemantic укажите код стадии. Для сделок в работе это "P".')
            raise ValueError("Вместо переменной в b24:stageCode укажите точный код стадии из CRM.")
        if (not isinstance(value, Literal) or value.language or value.datatype not in {None, XSD.string}
                or not VALUE_CODE.fullmatch(str(value))):
            raise ValueError("Expected a valid stage code as a plain or xsd:string literal")
        if field == B24.stageSemantic and str(value) not in {"P", "S", "F"}:
            raise ValueError("Unknown stage semantic code")
        conditions[field] = str(value)

    labels = [label for label in graph.objects(iri, RDFS.label) if isinstance(label, Literal)]
    russian = [label for label in labels if label.language == "ru"]
    preferred = russian or [label for label in labels if label.language is None]
    if len(preferred) != 1 or not 1 <= len(str(preferred[0]).strip()) <= 100 or not str(preferred[0]).isprintable():
        raise ValueError("Expected exactly one readable label for the deal class")
    return DealClassification(iri, str(preferred[0]).strip(), tuple(sorted(conditions.items())))
