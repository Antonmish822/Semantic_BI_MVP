"""Read coverage attested by the Activity projection loader."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path


UNVERIFIED = "unverified"
MAX_COVERAGE_BYTES = 4096


@dataclass(frozen=True)
class ActivityCoverage:
    start: datetime
    through: datetime
    revision: str

    def evaluation_time(self, now: datetime) -> datetime:
        return self.through if now - timedelta(minutes=4) <= self.through <= now else now

    def covers(self, start: datetime, end: datetime) -> bool:
        return self.start <= start <= end <= self.through


def coverage_revision(coverage: ActivityCoverage | None) -> str:
    return coverage.revision if coverage else UNVERIFIED


def _utc(value: str) -> datetime:
    date = datetime.fromisoformat(value)
    if date.utcoffset() is None:
        raise ValueError("Coverage boundaries must have an explicit timezone")
    return date.astimezone(timezone.utc)


def read_activity_coverage(store, now: datetime) -> ActivityCoverage | None:
    return read_projection_coverage(store, now, "DASHBOARD_ACTIVITY_COVERAGE_FILE")


def read_projection_coverage(store, now: datetime, setting: str) -> ActivityCoverage | None:
    path = os.environ.get(setting, "").strip()
    if not path:
        return None
    try:
        with Path(path).open("rb") as source:
            raw = source.read(MAX_COVERAGE_BYTES + 1)
        if len(raw) > MAX_COVERAGE_BYTES:
            return None
        data = json.loads(raw)
        if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
                or data.get("query_url") != store.query_url or data.get("graph_prefix") != store.graph_prefix):
            return None
        start, through = _utc(data["covered_from"]), _utc(data["covered_through"])
        if start <= through <= now:
            return ActivityCoverage(start, through, sha256(raw).hexdigest())
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, OverflowError):
        pass
    return None
