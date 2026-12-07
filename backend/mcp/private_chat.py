"""One-way planner. Only the current question and packaged schema enter the model call."""
import csv
import json
from functools import lru_cache

from common.paths import RESOURCES_DIR
from mcp.safe_sparql import PRIVATE_MODE, SafeQueryError, validate_row_result


@lru_cache(maxsize=1)
def planning_schema():
    fields = {}
    prefix = "https://example.org/bitrix24#"
    with (RESOURCES_DIR / "entity_properties.csv").open(encoding="utf-8") as source:
        for record in csv.DictReader(source):
            entity, predicate = record["entity_type"], record["p"]
            if predicate.startswith(prefix):
                fields.setdefault(entity, []).append(predicate[len(prefix):])
    return (
        "Ты составляешь SPARQL 1.1 SELECT для Bitrix24. Верни JSON с единственным полем query "
        "(строкой) либо clarification (коротким уточняющим вопросом). Результат покажет сервер. "
        "Пользователь может запрашивать отдельные строки, агрегаты, группировку или рейтинг. "
        "Используй PREFIX b24: <https://example.org/bitrix24#>. Данные находятся в именованных "
        "графах: используй GRAPH ?g и FILTER(CONTAINS(STR(?g), ':deal:')) для сделок, "
        "аналогично для :category:, :lead: и других типов. Активная сделка имеет stageSemantic "
        "\"P\". Группируй по categoryCode, считай COUNT(DISTINCT ?deal), сортируй до LIMIT. "
        "Если нужны названия, URI категории имеет вид https://example.org/bitrix24/category/{код}, "
        "название хранится в b24:name. Используй понятные имена столбцов, LIMIT до 100. "
        "Запрещены UPDATE, SERVICE, FROM, OFFSET и произвольные функции по URI. "
        "Схема (тип графа и предикаты): " + json.dumps(fields, ensure_ascii=False)
    )


def answer(question, plan, call_select):
    messages = [{"role": "system", "content": planning_schema()}, {"role": "user", "content": question}]
    try:
        model = plan(messages)
        choice = json.loads(model["choices"][0]["message"]["content"])
        if not isinstance(choice, dict):
            raise ValueError
        if set(choice) == {"clarification"} and isinstance(choice["clarification"], str):
            return {"reply": choice["clarification"][:2000], "history": []}
        if set(choice) != {"query"} or not isinstance(choice["query"], str):
            raise ValueError
        query = choice["query"]
    except (ValueError, KeyError, TypeError, IndexError):
        raise ValueError("Модель не сформировала SELECT. Уточните вопрос.") from None
    # From this point on the provider is never invoked, including on an error.
    result = call_select(query)
    try:
        data = json.loads(result["content"][0]["text"])
        validate_row_result(data, expected_mode=PRIVATE_MODE)
    except (SafeQueryError, KeyError, IndexError, TypeError, ValueError):
        raise ValueError("SELECT не выполнен. Проверьте формулировку или доступ к данным.") from None
    bindings = data["bindings"]
    columns = list(dict.fromkeys(key for row in bindings for key in row))
    cells = [[row.get(key, {}).get("value", "") for key in columns] for row in bindings]
    reply = "По вашему запросу ничего не найдено."
    if cells:
        reply = f"Строк в результате: {len(cells)}."
        if data["truncated"]:
            reply += " Показана только часть результата."
    return {"reply": reply, "history": [], "saved_query": query,
            "result_table": {"columns": columns, "rows": cells}}
