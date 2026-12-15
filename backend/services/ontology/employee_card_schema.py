"""Compile the closed Turtle vocabulary for individual employee cards."""
import re
import hashlib
import json
from datetime import datetime, timezone

from rdflib import BNode, Literal, Namespace, OWL, RDF, RDFS, URIRef, XSD

from common.employee_card_sources import CARD_FILE_PREFIX, CARD_NAMESPACE, period_datetime, period_parameters
from ontology_admin import OntologyError
from services.analytics.employee_directory import employee_iri


CARD = Namespace(CARD_NAMESPACE)
FILE_PREFIX = CARD_FILE_PREFIX
QUERY_ID = re.compile(r"[a-f0-9]{32}")
SHA = re.compile(r"[a-f0-9]{64}")
KINDS = {CARD.Number: "number", CARD.Table: "table", CARD.BarChart: "bar", CARD.LineChart: "line"}


def invalid(message):
    return OntologyError(422, message)


def one(graph, node, predicate, *, optional=False):
    values = list(graph.objects(node, predicate))
    if not values and optional:
        return None
    if len(values) != 1:
        raise invalid(f"Укажите одно значение {graph.namespace_manager.normalizeUri(predicate)}")
    return values[0]


def fields(graph, node, *allowed):
    if set(graph.predicates(node)) - set(allowed):
        raise invalid(f"Недопустимое свойство ресурса {str(node)[:160]}")


def string(value, *, label=False):
    if (not isinstance(value, Literal) or value.datatype not in {None, XSD.string, RDF.langString}
            or (not label and value.language)):
        raise invalid("Ожидается строковый литерал карточки")
    text = str(value).strip()
    if not text or len(text) > 160 or any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise invalid("Недопустимая длина или символы в строке карточки")
    return text


def label(graph, node, default=None):
    value = one(graph, node, RDFS.label, optional=default is not None)
    return string(value, label=True) if value is not None else default


def rdf_list(graph, start, limit):
    seen = set()
    items = []
    while start != RDF.nil:
        if not isinstance(start, (BNode, URIRef)) or start in seen or len(items) >= limit:
            raise invalid("RDF-список карточки зациклен или превышает предел")
        seen.add(start)
        fields(graph, start, RDF.first, RDF.rest)
        items.append(one(graph, start, RDF.first))
        start = one(graph, start, RDF.rest)
    if not items or len(set(items)) != len(items):
        raise invalid("RDF-список карточки пуст или содержит повтор")
    return items


def read_identity(graph):
    if any(graph.triples((None, OWL.imports, None))) or any(graph.triples((None, OWL.sameAs, None))):
        raise invalid("В карточке недопустимы owl:imports и owl:sameAs")
    cards = list(graph.subjects(RDF.type, CARD.EmployeeCard))
    if len(cards) != 1 or not isinstance(card := cards[0], URIRef):
        raise invalid("В файле должна быть ровно одна именованная card:EmployeeCard")
    fields(graph, card, RDF.type, RDFS.label, CARD.forEmployee, CARD.employeeLastName,
           CARD.employeeFirstName, CARD.source, CARD.blocks)
    one(graph, card, RDF.type)
    iri = one(graph, card, CARD.forEmployee, optional=True)
    last = one(graph, card, CARD.employeeLastName, optional=True)
    first = one(graph, card, CARD.employeeFirstName, optional=True)
    if iri is not None:
        if not isinstance(iri, URIRef) or not employee_iri(str(iri)) or last is not None or first is not None:
            raise invalid("Укажите один канонический IRI сотрудника или фамилию с необязательным именем")
        return card, {"iri": str(iri)}
    if last is None:
        raise invalid("Укажите card:forEmployee или card:employeeLastName")
    return card, {"last_name": string(last), **({"first_name": string(first)} if first is not None else {})}


def source_query(graph, source):
    if not isinstance(source, URIRef) or one(graph, source, RDF.type) != CARD.PublishedQuerySource:
        raise invalid("Опишите именованный card:PublishedQuerySource в этом файле")
    fields(graph, source, RDF.type, RDFS.label, CARD.queryId, CARD.parameter, CARD.period)
    query_id = string(one(graph, source, CARD.queryId))
    if not QUERY_ID.fullmatch(query_id):
        raise invalid("Укажите ID опубликованного запроса из каталога")
    bindings = {}
    allowed = {"employee_id": CARD.SelectedEmployeeId, "date_from": CARD.PeriodStart, "date_to": CARD.PeriodEnd}
    for parameter in graph.objects(source, CARD.parameter):
        if not isinstance(parameter, (BNode, URIRef)):
            raise invalid("Укажите описание параметра источника")
        fields(graph, parameter, CARD.name, CARD["from"])
        name = string(one(graph, parameter, CARD.name))
        if name in bindings or name not in allowed or one(graph, parameter, CARD["from"]) != allowed[name]:
            raise invalid("Неверная или повторная привязка параметра источника")
        bindings[name] = "employee_id" if name == "employee_id" else "dateTime"
    node = one(graph, source, CARD.period, optional=True)
    period = None
    if {"date_from", "date_to"}.intersection(bindings):
        if not {"date_from", "date_to"} <= bindings.keys() or node is None:
            raise invalid("Для периода нужны date_from, date_to и card:period")
        fields(graph, node, CARD.lastDays, CARD.start, CARD.end)
        days = one(graph, node, CARD.lastDays, optional=True)
        start, end = one(graph, node, CARD.start, optional=True), one(graph, node, CARD.end, optional=True)
        try:
            if days is not None and start is None and end is None:
                if not isinstance(days, Literal) or days.datatype not in {XSD.integer, XSD.positiveInteger}:
                    raise ValueError("lastDays должен быть целым числом")
                period = {"kind": "relative", "days": int(str(days))}
            elif days is None and start is not None and end is not None:
                if any(not isinstance(value, Literal) or value.datatype != XSD.dateTime for value in (start, end)):
                    raise ValueError("Границы периода должны иметь тип xsd:dateTime")
                period = {"kind": "absolute", "start": period_datetime(str(start)).isoformat(),
                          "end": period_datetime(str(end)).isoformat()}
            else:
                raise ValueError("Укажите lastDays либо обе границы start/end")
            period_parameters(period, datetime.now(timezone.utc))
        except (ValueError, OverflowError) as exc:
            raise invalid(str(exc)) from exc
    elif node is not None:
        raise invalid("card:period требует привязки date_from и date_to")
    return query_id, bindings, period


def validate_contract(info, query_id):
    if (not isinstance(info, dict) or info.get("id") != query_id
            or not isinstance(info.get("revision"), str) or not SHA.fullmatch(info["revision"])
            or not isinstance(info.get("projection_id"), str) or not SHA.fullmatch(info["projection_id"])
            or info.get("parameters") not in ({"employee_id": "employee_id"}, {}, {"date_from": "dateTime", "date_to": "dateTime"}) or not isinstance(info.get("columns"), dict)
            or not 1 <= len(info["columns"]) <= 20 or any(
                not re.fullmatch(r"[A-Za-z_]\w{0,63}", key) or kind not in ("integer", "number", "string", "date")
                for key, kind in info["columns"].items())
            or type(info.get("effective_limit")) is not int or not 1 <= info["effective_limit"] <= 100):
        raise OntologyError(502, "Каталог вернул несовместимый контракт источника")
    title = info.get("title")
    identity = info.get("employee_identity")
    extra = {}
    if "period_origin" in info:
        if info["period_origin"] != "query":
            raise OntologyError(502, "Каталог вернул неизвестный способ задания периода")
        extra["period_origin"] = "query"
    if "nullable_columns" in info:
        nullable = info["nullable_columns"]
        if (not isinstance(nullable, list) or any(not isinstance(name, str) for name in nullable)
                or len(nullable) != len(set(nullable)) or not set(nullable) <= info["columns"].keys()):
            raise OntologyError(502, "Каталог вернул несовместимые nullable колонки")
        extra["nullable_columns"] = nullable
    if "calculation" in info:
        if info["calculation"] != "lead-first-binding-response-v1":
            raise OntologyError(502, "Каталог вернул неизвестную формулу")
        extra["calculation"] = info["calculation"]
    if info.get("mode") is not None:
        if info["mode"] != "repository":
            raise OntologyError(502, "Каталог вернул неизвестный режим источника")
        extra["mode"] = "repository"
    if identity is not None:
        if (not isinstance(identity, dict) or set(identity) not in
                ({"iri"}, {"last_name"}, {"last_name", "first_name"}) or any(
                    not isinstance(value, str) or not 1 <= len(value) <= 160 for value in identity.values())):
            raise OntologyError(502, "Каталог вернул несовместимую привязку сотрудника")
        extra["employee_identity"] = identity
    return {**extra, **{name: info[name] for name in ("id", "revision", "projection_id", "parameters", "columns", "effective_limit")},
            "title": title[:120] if isinstance(title, str) and title else query_id}


def compile_block(graph, block, source):
    if not isinstance(block, URIRef) or (kind := KINDS.get(one(graph, block, RDF.type))) is None:
        raise invalid("Используйте именованный блок Number, Table, BarChart или LineChart")
    allowed = {
        "number": (CARD.valueColumn, CARD.rowSelection, CARD.dateColumn, CARD["format"]),
        "table": (CARD.columns,),
        "bar": (CARD.categoryColumn, CARD.valueColumn),
        "line": (CARD.dateColumn, CARD.valueColumn),
    }
    fields(graph, block, RDF.type, RDFS.label, CARD.source, *allowed[kind])
    result = {"iri": str(block), "kind": kind, "label": label(graph, block), "source_id": source["id"]}

    def column(node, predicate, types):
        name = string(one(graph, node, predicate))
        if source["columns"].get(name) not in types:
            raise invalid(f"Колонка «{name}» отсутствует в источнике или имеет неподходящий тип")
        return name

    if kind == "table":
        columns = []
        for item in rdf_list(graph, one(graph, block, CARD.columns), 12):
            fields(graph, item, CARD.column, RDFS.label)
            name = column(item, CARD.column, {"integer", "number", "string", "date"})
            columns.append({"column": name, "label": label(graph, item, name)})
        if len({item["column"] for item in columns}) != len(columns):
            raise invalid("Колонки таблицы не должны повторяться")
        return {**result, "columns": columns}

    result["value_column"] = column(block, CARD.valueColumn, {"number", "integer"})
    if kind == "number":
        selection = one(graph, block, CARD.rowSelection, optional=True) or CARD.SingleValue
        display = one(graph, block, CARD["format"], optional=True)
        if selection not in {CARD.SingleValue, CARD.LatestDate} or display not in {None, CARD.Integer, CARD.Minutes}:
            raise invalid("Числовой блок поддерживает SingleValue, LatestDate, Integer и Minutes")
        if display == CARD.Integer and source["columns"][result["value_column"]] != "integer":
            raise invalid("Формат Integer требует целочисленной колонки")
        if selection == CARD.SingleValue and one(graph, block, CARD.dateColumn, optional=True) is not None:
            raise invalid("Колонка даты числового блока требует LatestDate")
        result.update(row_selection="latest_date" if selection == CARD.LatestDate else "single_value",
                      format="integer" if display == CARD.Integer else "minutes" if display == CARD.Minutes else None)
        if selection == CARD.LatestDate:
            result["date_column"] = column(block, CARD.dateColumn, {"date"})
    elif kind == "line":
        result["date_column"] = column(block, CARD.dateColumn, {"date"})
    else:
        result["category_column"] = column(block, CARD.categoryColumn, {"string"})
    return result


def compile_card(graph, card, employee, describe):
    default = one(graph, card, CARD.source, optional=True)
    blocks = []
    sources = {}
    for block in rdf_list(graph, one(graph, card, CARD.blocks), 12):
        source = one(graph, block, CARD.source, optional=True)
        query_id, bindings, period = source_query(graph, source if source is not None else default)
        key = query_id if period is None else query_id + ":" + hashlib.sha256(json.dumps(period, sort_keys=True).encode()).hexdigest()
        if key not in sources:
            if len(sources) >= 4:
                raise invalid("В карточке допустимо до четырёх источников")
            info = describe(query_id) if "employee_id" in bindings else describe(query_id, employee["iri"].rsplit("/", 1)[-1])
            sources[key] = validate_contract(info, query_id)
            if period is not None:
                sources[key].update(key=key, period=period)
        if bindings != sources[key]["parameters"]:
            raise invalid("Привязка параметра в TTL не совпадает с контрактом запроса")
        compiled = compile_block(graph, block, sources[key])
        compiled["source_id"] = key
        blocks.append(compiled)
    return {"schema_version": 1, "employee": employee, "label": label(graph, card, "Карточка сотрудника"),
            "blocks": blocks, "sources": list(sources.values())}
