"""Bounded execution of checked employee detail queries."""
import json
import time

from . import safe_sparql as safe
from .employee_card_query import compile_detail_query, detail_projection_id


def execute_detail_query(query: str, policy: safe.ProjectionPolicy, *, employee_id: str,
                         request_id: str = "", transport=None):
    started = time.monotonic()
    compiled = compile_detail_query(query, policy, employee_id=employee_id)
    if not safe._slots.acquire(blocking=False):
        raise safe.SafeQueryError("rate_limited")
    outcome, count, size = "upstream_unavailable", 0, 0
    try:
        rows, size = transport(compiled.sparql) if transport else safe._transport(
            compiled.sparql, deadline=started + 8, explicit_only=True)
        if len(rows) > compiled.limit + 1:
            raise safe.SafeQueryError("upstream_unavailable")
        visible = []
        for row in rows[:compiled.limit]:
            if not isinstance(row, dict) or set(row) != set(compiled.columns):
                raise safe.SafeQueryError("upstream_unavailable")
            item = {}
            for name in compiled.columns:
                binding = row[name]
                value = binding.get("value") if isinstance(binding, dict) and binding.get("type") == "literal" else None
                if (not isinstance(value, str) or binding.get("datatype") not in
                        {None, "http://www.w3.org/2001/XMLSchema#string"} or binding.get("xml:lang")
                        or len(value.encode("utf-8")) > 1024 or any(ord(char) < 32 for char in value)):
                    raise safe.SafeQueryError("upstream_unavailable")
                item[name] = value
            visible.append(item)
        result = {"status": "ok", "bindings": visible, "truncated": len(rows) > compiled.limit,
                  "columns": compiled.columns, "effective_limit": compiled.limit,
                  "projection_id": detail_projection_id(policy), "snapshot_id": policy.snapshot_id,
                  "entailment": policy.entailment}
        if len(json.dumps(result, ensure_ascii=False).encode()) > safe.MAX_AGENT_BYTES:
            raise safe.SafeQueryError("response_too_large")
        outcome, count = "ok", len(visible)
        return result
    except safe.SafeQueryError as exc:
        outcome = exc.status
        raise
    finally:
        safe._slots.release()
        from common.runtime import profile_event
        profile_event("employee_card_details", started, request_id=request_id, policy_version=policy.version,
                      outcome=outcome, rows=count, upstream_bytes=size)
