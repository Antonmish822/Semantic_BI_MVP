"""Persistent dashboard releases with an append-only activation history."""

from contextlib import closing, contextmanager, nullcontext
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
    def __init__(self, path: Path | None = None, *, page: str = "deals", partition: str | None = None):
        if page not in {"deals", "leads", "employees", "employee-cards"}:
            raise ValueError("Unknown dashboard release page")
        if (page == "employee-cards") != bool(partition):
            raise ValueError("Employee-card releases require an employee scope")
        self.partition = partition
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
            if self.partition:
                conn.execute("CREATE INDEX IF NOT EXISTS releases_scope_seq ON releases (scope, seq DESC)")
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def _read(self, limit: int, release_id: str | None = None) -> list[dict]:
        if not self.path.is_file():
            return []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
            conn.row_factory = sqlite3.Row
            if release_id is not None:
                return [dict(row) for row in conn.execute(
                    "SELECT * FROM releases WHERE id = ? AND (? IS NULL OR scope = ?)",
                    (release_id, self.partition, self.partition))]
            return [dict(row) for row in conn.execute(
                "SELECT * FROM releases WHERE (? IS NULL OR scope = ?) ORDER BY seq DESC LIMIT ?",
                (self.partition, self.partition, limit))]

    def active(self) -> dict | None:
        rows = self._read(1)
        return rows[0] if rows else None

    def snapshot(self, release_id: str) -> dict | None:
        rows = self._read(1, release_id)
        return rows[0] if rows else None

    def history(self) -> list[dict]:
        return [{key: row[key] for key in ("id", "current_at", "slug", "sha", "label", "restored_from")}
                for row in self._read(20)]

    @classmethod
    def card_source(cls, scope: str, slug: str) -> dict | None:
        store = cls(page="employee-cards", partition=scope)
        if not store.path.is_file():
            return None
        prefix = scope + ":"
        with closing(sqlite3.connect(store.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM releases WHERE slug = ? AND ttl IS NOT NULL "
                               "AND substr(scope, 1, ?) = ? ORDER BY seq DESC LIMIT 1",
                               (slug, len(prefix), prefix)).fetchone()
            return dict(row) if row else None

    @classmethod
    def active_card_employees(cls, scope: str, iris: list[str]) -> set[str]:
        store = cls(page="employee-cards", partition=scope)
        if not iris or not store.path.is_file():
            return set()
        prefix = scope + ":"
        slots = ",".join("?" for _ in iris)
        with closing(sqlite3.connect(store.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
            rows = conn.execute(f"SELECT scope FROM releases WHERE ttl IS NOT NULL AND seq IN "
                                f"(SELECT MAX(seq) FROM releases WHERE scope IN ({slots}) GROUP BY scope)",
                                [prefix + iri for iri in iris])
            return {partition[len(prefix):] for (partition,) in rows}

    @staticmethod
    def identifier(release) -> str:
        return release["id"] if release else BUNDLED

    def stage(self, actor: str, base: str, ttl: str, slug: str, sha: str, label: str, scope: str) -> tuple[str, int]:
        if self.partition and scope != self.partition:
            raise ValueError("Release belongs to another employee scope")
        key = secrets.token_hex(32)
        now = int(time.time())
        with self._write() as conn:
            conn.execute("DELETE FROM previews WHERE expires <= ?", (now,))
            conn.execute("DELETE FROM previews WHERE actor = ? AND (? IS NULL OR scope = ?) AND id NOT IN "
                         "(SELECT id FROM previews WHERE actor = ? AND (? IS NULL OR scope = ?) ORDER BY rowid DESC LIMIT 4)",
                         (actor, self.partition, self.partition, actor, self.partition, self.partition))
            conn.execute("INSERT INTO previews VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (key, actor, base, ttl, slug, sha, label, scope, now + PREVIEW_TTL))
        return key, now + PREVIEW_TTL

    def candidate(self, actor: str, preview: str) -> dict:
        """Read an immutable candidate before checking dependencies outside the write transaction."""
        with self._write() as conn:
            prior = conn.execute("SELECT * FROM releases WHERE preview = ? AND actor = ? AND scope = ?",
                                 (preview, actor, self.partition)).fetchone()
            if prior:
                return {**dict(prior), "activated": True}
            row = conn.execute("SELECT * FROM previews WHERE id = ? AND actor = ? AND scope = ?",
                               (preview, actor, self.partition)).fetchone()
            if not row or row["expires"] <= time.time():
                raise ReleaseConflict("Предпросмотр устарел. Рассчитайте его заново")
            return dict(row)

    def activate(self, actor: str, preview: str, scope: str, verify_source) -> str:
        with self._write() as conn:
            prior = conn.execute("SELECT id FROM releases WHERE preview = ? AND actor = ? AND (? IS NULL OR scope = ?)",
                                 (preview, actor, self.partition, self.partition)).fetchone()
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

    def rollback(self, actor: str, expected: str, target: str, scope: str, verify_snapshot, *, verify_source=None) -> str:
        with self._write() as conn:
            if self._current(conn) != expected:
                raise ReleaseConflict("Активный выпуск изменился. Обновите историю")
            snapshot = None
            if target != BUNDLED:
                snapshot = conn.execute("SELECT * FROM releases WHERE id = ?", (target,)).fetchone()
                if not snapshot or (self.partition and snapshot["scope"] != self.partition) or (snapshot["ttl"] and snapshot["scope"] != scope):
                    raise ReleaseConflict("Выпуск недоступен для текущего источника данных")
                if snapshot["ttl"]:
                    verify_snapshot(snapshot["ttl"], target)
            with verify_source() if verify_source is not None else nullcontext():
                release = self._append(conn, actor, snapshot, restored_from=target)
                conn.commit()
            return release

    def _current(self, conn) -> str:
        return self.identifier(conn.execute("SELECT id FROM releases WHERE (? IS NULL OR scope = ?) "
                                            "ORDER BY seq DESC LIMIT 1", (self.partition, self.partition)).fetchone())

    def _append(self, conn, actor: str, snapshot, *, preview=None, restored_from=None) -> str:
        release = secrets.token_hex(32)
        values = tuple(snapshot[key] if snapshot else None for key in ("ttl", "slug", "sha", "label"))
        scope = snapshot["scope"] if snapshot else self.partition
        conn.execute("INSERT INTO releases (id, current_at, actor, ttl, slug, sha, label, scope, preview, restored_from) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (release, int(time.time()), actor, *values, scope, preview, restored_from))
        return release
