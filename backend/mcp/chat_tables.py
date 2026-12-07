"""Short-lived, owner-scoped copies of tables already displayed by private chat."""
import json
import secrets
import threading
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Snapshot:
    owner: str
    expires: float
    body: bytes


class ChatTables:
    ttl = 24 * 60 * 60
    per_owner = 32
    max_entries = 256
    max_bytes = 8 * 1024 * 1024

    def __init__(self):
        self._entries: dict[str, Snapshot] = {}
        self._lock = threading.Lock()

    def _expire(self, now):
        for ref, entry in list(self._entries.items()):
            # Entries are inserted in expiry order and never refreshed.
            if entry.expires > now:
                break
            del self._entries[ref]

    def save(self, owner, table):
        body = json.dumps(table, ensure_ascii=False, separators=(",", ":")).encode()
        if len(body) > self.max_bytes:
            return None
        with self._lock:
            now = time.monotonic()
            self._expire(now)
            owned = [ref for ref, entry in self._entries.items() if entry.owner == owner]
            if len(owned) >= self.per_owner:
                del self._entries[owned[0]]
            size = len(body) + sum(len(entry.body) for entry in self._entries.values())
            while len(self._entries) >= self.max_entries or size > self.max_bytes:
                oldest = next(iter(self._entries))
                size -= len(self._entries.pop(oldest).body)
            ref = secrets.token_urlsafe(24)
            self._entries[ref] = Snapshot(owner, now + self.ttl, body)
            return ref

    def read(self, owner, ref):
        with self._lock:
            self._expire(time.monotonic())
            entry = self._entries.get(ref)
            return entry.body if entry and entry.owner == owner else None
