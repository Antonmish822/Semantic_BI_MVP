"""Redis-backed email access policy. All mutations share one watched hash."""
from __future__ import annotations

import hashlib
import json
import re
import secrets

from fastapi import HTTPException
from redis.exceptions import WatchError

ACCESS_KEY = "auth:email-access"
ROLES = {"user", "admin"}
_LOCAL = re.compile(r"[a-z0-9.!#$%&'+/=^_`{|}~-]+", re.ASCII)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


def normalize_email(value: object) -> str:
    if not isinstance(value, str):
        return ""
    email = value.strip().lower()
    if len(email) > 254 or email.count("@") != 1:
        return ""
    local, domain = email.split("@")
    labels = domain.split(".")
    if (not local or len(local) > 64 or not _LOCAL.fullmatch(local)
            or local.startswith(".") or local.endswith(".") or ".." in local
            or len(labels) < 2 or not all(_LABEL.fullmatch(label) for label in labels)):
        return ""
    return email


def bootstrap_record(email: str) -> dict:
    return {"email": email, "role": "admin", "grant_id": "bootstrap:" + hashlib.sha256(email.encode()).hexdigest(),
            "bootstrap": True}


def decode_record(raw: str | None, email: str) -> dict | None:
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if (not isinstance(record, dict) or record.get("email") != email
            or not isinstance(record.get("role"), str) or record["role"] not in ROLES
            or not isinstance(record.get("grant_id"), str)
            or not record["grant_id"]):
        return None
    return {"email": email, "role": record["role"], "grant_id": record["grant_id"], "bootstrap": False}


def lookup(redis, email: str, bootstrap: str) -> dict | None:
    if not email:
        return None
    if email == bootstrap:
        return bootstrap_record(email)
    return decode_record(redis.hget(ACCESS_KEY, email), email)


def current_grant(redis, session: dict, bootstrap: str) -> dict | None:
    email = normalize_email(session.get("access_email"))
    if not email or not session.get("grant_id"):
        return None
    grant = lookup(redis, email, bootstrap)
    return grant if grant and grant["grant_id"] == session["grant_id"] else None


def list_users(redis, bootstrap: str) -> list[dict]:
    users = [bootstrap_record(bootstrap)]
    for email, raw in redis.hgetall(ACCESS_KEY).items():
        if email != bootstrap and normalize_email(email) == email:
            record = decode_record(raw, email)
            if record:
                users.append(record)
    return sorted(users, key=lambda item: (not item["bootstrap"], item["email"]))


def mutate(redis, session_id: str, bootstrap: str, action: str, email: str, role: str | None,
           check_origin, audit) -> dict:
    # Watch both the session and the entire access hash. A concurrent revocation,
    # demotion, logout or edit forces a fresh authorization and retry.
    session_key = f"auth:session:{session_id}"
    for _ in range(16):
        try:
            with redis.pipeline() as pipe:
                pipe.watch(session_key, ACCESS_KEY)
                raw = pipe.get(session_key)
                try:
                    session = json.loads(raw) if raw else None
                except (ValueError, TypeError):
                    session = None
                grant = current_grant(pipe, session, bootstrap) if isinstance(session, dict) else None
                if not grant:
                    raise HTTPException(401, "Unauthenticated")
                if grant["role"] != "admin":
                    raise HTTPException(403, "Administrator access required")
                check_origin()
                if not email:
                    raise HTTPException(400, "Invalid email")
                if email == bootstrap:
                    raise HTTPException(403, "Bootstrap administrator is managed through configuration")
                existing = lookup(pipe, email, bootstrap)
                if action == "add":
                    if existing:
                        raise HTTPException(409, "Email already exists")
                    record = {"email": email, "role": role, "grant_id": secrets.token_urlsafe(24)}
                else:
                    if not existing:
                        raise HTTPException(404, "Email not found")
                    record = {key: existing[key] for key in ("email", "role", "grant_id")}
                    if action == "role":
                        record["role"] = role
                pipe.multi()
                if action == "delete":
                    pipe.hdel(ACCESS_KEY, email)
                else:
                    pipe.hset(ACCESS_KEY, email, json.dumps(record, separators=(",", ":")))
                pipe.execute()
                audit(grant["email"], action, email)
                return {"email": email, "role": record["role"], "bootstrap": False} if action != "delete" else {"deleted": True}
        except WatchError:
            continue
    raise HTTPException(503, "Access list is busy")
