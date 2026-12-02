"""Persistent dashboard releases with an append-only activation history."""

from contextlib import closing, contextmanager
from pathlib import Path
import os
import secrets
import sqlite3
import time


BUNDLED = "bundled"
PREVIEW_TTL = 600
DASHBOARD_SLUG_PREFIX = "dashboard-"
DASHBOARD_CLASS_PREFIX = "urn:crm-pulse:dashboard-class:"


class ReleaseConflict(ValueError):
    pass


def enabled() -> bool:
    return all(os.environ.get(flag, "0").strip().lower() in {"1", "true", "yes", "on"}
               for flag in ("DASHBOARD_SCHEMA_ENABLED", "DASHBOARD_RELEASES_ENABLED"))


class ReleaseStore:
    def __init__(self, path: Path | None = None, *, page: str = "deals"):
        if page not in {"deals", "leads", "employees"}:
            raise ValueError("Unknown dashboard release page")
        base = path or Path(os.environ.get("DASHBOARD_RELEASE_DB", "/app/dashboard-releases/releases.sqlite3"))
        self.path = base if page == "deals" else base.with_name(f"{base.stem}.{page}{base.suffix}")

    @contextmanager
    def _write(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("CREATE TABLE IF NOT EXISTS previews (id TEXT PRIMARY KEY, actor TEXT NOT NULL, "
                         "base TEXT NOT NULL, ttl TEXT NOT NULL, slug TEXT NOT NULL, sha TEXT NOT NULL, "
                         "label TEXT NOT NULL, scope TEXT NOT NULL, expires INTEGER NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS releases (seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, "
                         "current_at INTEGER NOT NULL, actor TEXT NOT NULL, ttl TEXT, slug TEXT, sha TEXT, "
                         "label TEXT, scope TEXT, preview TEXT UNIQUE, restored_from TEXT)")
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def _read(self, limit: int, release_id: str | None = None) -> list[dict]:
        if not self.path.is_file():
            return []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
            conn.row_factory = sqlite3.Row
            if release_id is not None:
                return [dict(row) for row in conn.execute("SELECT * FROM releases WHERE id = ?", (release_id,))]
            return [dict(row) for row in conn.execute("SELECT * FROM releases ORDER BY seq DESC LIMIT ?", (limit,))]

    def active(self) -> dict | None:
        rows = self._read(1)
        return rows[0] if rows else None

    def snapshot(self, release_id: str) -> dict | None:
        rows = self._read(1, release_id)
        return rows[0] if rows else None

    def history(self) -> list[dict]:
        return [{key: row[key] for key in ("id", "current_at", "slug", "sha", "label", "restored_from")}
                for row in self._read(20)]

    @staticmethod
    def identifier(release) -> str:
        return release["id"] if release else BUNDLED

    def stage(self, actor: str, base: str, ttl: str, slug: str, sha: str, label: str, scope: str) -> tuple[str, int]:
        key = secrets.token_hex(32)
        now = int(time.time())
        with self._write() as conn:
            conn.execute("DELETE FROM previews WHERE expires <= ?", (now,))
            conn.execute("DELETE FROM previews WHERE actor = ? AND id NOT IN "
                         "(SELECT id FROM previews WHERE actor = ? ORDER BY rowid DESC LIMIT 4)", (actor, actor))
            conn.execute("INSERT INTO previews VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (key, actor, base, ttl, slug, sha, label, scope, now + PREVIEW_TTL))
        return key, now + PREVIEW_TTL

    def activate(self, actor: str, preview: str, scope: str, verify_source) -> str:
        with self._write() as conn:
            prior = conn.execute("SELECT id FROM releases WHERE preview = ? AND actor = ?", (preview, actor)).fetchone()
            if prior:
                return prior["id"]
            candidate = conn.execute("SELECT * FROM previews WHERE id = ? AND actor = ?", (preview, actor)).fetchone()
            if not candidate or candidate["expires"] <= time.time() or candidate["scope"] != scope:
                raise ReleaseConflict("Предпросмотр устарел. Рассчитайте его заново")
            if self._current(conn) != candidate["base"]:
                raise ReleaseConflict("Активный выпуск изменился. Рассчитайте предпросмотр заново")
            with verify_source(candidate["slug"], candidate["sha"]):
                result = self._append(conn, actor, candidate, preview=preview)
                conn.commit()
            return result

    def rollback(self, actor: str, expected: str, target: str, scope: str, verify_snapshot) -> str:
        with self._write() as conn:
            if self._current(conn) != expected:
                raise ReleaseConflict("Активный выпуск изменился. Обновите историю")
            snapshot = None
            if target != BUNDLED:
                snapshot = conn.execute("SELECT * FROM releases WHERE id = ?", (target,)).fetchone()
                if not snapshot or (snapshot["ttl"] and snapshot["scope"] != scope):
                    raise ReleaseConflict("Выпуск недоступен для текущего источника данных")
                if snapshot["ttl"]:
                    verify_snapshot(snapshot["ttl"], target)
            return self._append(conn, actor, snapshot, restored_from=target)

    def _current(self, conn) -> str:
        return self.identifier(conn.execute("SELECT id FROM releases ORDER BY seq DESC LIMIT 1").fetchone())

    @staticmethod
    def _append(conn, actor: str, snapshot, *, preview=None, restored_from=None) -> str:
        release = secrets.token_hex(32)
        values = tuple(snapshot[key] if snapshot else None for key in ("ttl", "slug", "sha", "label", "scope"))
        conn.execute("INSERT INTO releases (id, current_at, actor, ttl, slug, sha, label, scope, preview, restored_from) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (release, int(time.time()), actor, *values, preview, restored_from))
        return release
