"""Compile and load dashboard profiles that assign classes to fixed roles."""

from rdflib import Graph, OWL, RDF, URIRef

from common.dashboard_releases import DASHBOARD_CLASS_PREFIX, ReleaseStore, enabled
from services.analytics.dashboard_schema import release_scope


def role_schema(page, generation, roles, selected) -> dict:
    classifications = {}
    for role, (_, default, label, _) in roles.items():
        definition = selected[role]
        classifications[role] = {"iri": str(definition.iri if definition else default),
                                 "label": definition.label if definition else label}
    return {"schema_version": 1, "page": page, "generation": generation, "classifications": classifications}


def compile_role_assignments(ttl: str, profile_type: URIRef, roles: dict, *, extra_predicates=()):
    if len(ttl.encode("utf-8")) > 256 * 1024:
        raise ValueError("Размер профиля превышает 256 КиБ")
    graph = Graph().parse(data=ttl, format="turtle")
    profiles = set(graph.subjects(RDF.type, profile_type))
    if len(profiles) != 1 or not isinstance(profile := profiles.pop(), URIRef):
        raise ValueError("Ожидается один именованный профиль дашборда")
    allowed = {RDF.type} | {predicate for predicate, _, _, _ in roles.values()} | set(extra_predicates)
    if (any(graph.triples((None, OWL.imports, None))) or any(graph.triples((None, OWL.sameAs, None)))
            or set(graph.predicates(profile)) - allowed or set(graph.objects(profile, RDF.type)) != {profile_type}):
        raise ValueError("В профиле допустимы только назначенные классы")
    classes = []
    for role, (predicate, default, _, compiler) in roles.items():
        assignments = set(graph.objects(profile, predicate))
        if len(assignments) != 1 or not isinstance(iri := assignments.pop(), URIRef):
            raise ValueError(f"Укажите один именованный класс для роли {role}")
        if iri == default and not any(graph.predicate_objects(iri)):
            classes.append(None)
        elif str(iri).startswith(DASHBOARD_CLASS_PREFIX):
            classes.append(compiler(graph, iri))
        else:
            raise ValueError(f"Класс для роли {role} должен быть штатным или из пространства дашборда")
    return graph, profile, classes


def effective_role_profile(page, store_factory, compiler, bundled):
    if enabled() and (release := ReleaseStore(page=page).active()) and release["ttl"]:
        if release["scope"] != release_scope(store_factory()):
            raise ValueError("Выпуск принадлежит другому источнику данных")
        return compiler(release["ttl"], release["id"])
    return bundled
