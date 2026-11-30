"""Read-only summary of what `cuecal run` recorded in the state DB over the last N days."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cuecal import db, paths

BUSY_TIMEOUT_SECONDS = 5.0

_Reads = dict[str, tuple[str, ...]]
_Window = dict[str, str]

_MESSAGES_READS: _Reads = {"seen_message": ("seen_at", "source")}
_CANDIDATES_READS: _Reads = {
    "extraction_telemetry": ("tier", "created_at"),
    "pending": ("source", "reason", "created_at"),
}
_PENDING_READS: _Reads = {"pending": ("source", "status", "created_at")}
_SINK_CONFLICTS_READS: _Reads = {"pending": ("source", "created_at")}
_NEAR_MISSES_READS: _Reads = {"near_miss": ("created_at",)}
_RUNS_READS: _Reads = {"service_run": ("started_at",)}

# substr, never LIKE: LIKE ignores ASCII case, and these prefixes are case-sensitive (#193 D17).
_SINK_ROW = "substr(source, 1, 5) = 'sink:'"
_QUEUED_ROW = "substr(source, 1, 5) <> 'sink:'"
_TIER0_PENDING_REASON = "substr(reason, 1, 14) = 'tier 0 pending'"


@dataclass(frozen=True)
class MessageCounts:
    total: int
    by_source: dict[str, int]


@dataclass(frozen=True)
class PendingCounts:
    """Queued items by current status, counted on the day they were queued.

    `other` holds any status beyond the four cuecal writes, so `total` is the sum of the buckets.
    """

    total: int
    pending: int
    approved: int
    rejected: int
    reconciled: int
    other: int
    counted_by: str = "queued_at"


@dataclass(frozen=True)
class StatsSnapshot:
    days: int
    start: datetime
    end: datetime
    no_state_db: bool
    schema_version: int | None
    messages: MessageCounts | None
    candidates: int | None
    pending: PendingCounts | None
    sink_conflicts: int | None
    near_misses: int | None
    runs: int | None
    reasons: dict[str, str]


class StatsError(Exception):
    """The inputs are invalid, or the state DB cannot be read as it is."""


def snapshot(
    days: int, *, db_path: Path | None = None, now: datetime | None = None
) -> StatsSnapshot:
    """Summarise the `days` before `now` from the state DB, which is opened read-only.

    Never writes, migrates or recovers the DB; a metric whose tables or columns are missing is
    None with its cause in `reasons`. `now` must be timezone-aware and defaults to the current time.
    """
    _check_days(days)
    if now is not None and now.utcoffset() is None:
        raise StatsError("now must be timezone-aware")
    start, end = _window(days, datetime.now(UTC) if now is None else now)

    path = (paths.db_path() if db_path is None else db_path).absolute()
    if path.is_dir():
        raise StatsError(f"state DB path {path} is a directory, not a database file")
    if not path.exists():
        return _no_state_db(days, start, end)

    try:
        conn = sqlite3.connect(
            path.as_uri() + "?mode=ro",
            uri=True,
            timeout=BUSY_TIMEOUT_SECONDS,
            isolation_level=None,
        )
    except sqlite3.Error as exc:
        if _vanished(exc, path):
            return _no_state_db(days, start, end)
        raise _read_error(exc, path) from exc

    try:
        # One read transaction (#181 D11): every figure comes from the same DB state.
        conn.execute("BEGIN")
        version = db.schema_version(conn)
        if version > len(db.MIGRATIONS):
            raise StatsError(
                f"state DB is schema v{version}, newer than this cuecal (v{len(db.MIGRATIONS)})"
            )
        if now is None:
            # Read after the shared lock is held, so no visible row is newer than `end`.
            start, end = _window(days, datetime.now(UTC))
        reasons: dict[str, str] = {}
        window = {"start": _sql_time(start), "end": _sql_time(end)}

        def measure(name: str, reads: _Reads, count: Callable[[sqlite3.Connection, _Window], Any]):
            missing = _missing_reason(conn, reads)
            if missing:
                reasons[name] = missing
                return None
            return count(conn, window)

        messages = measure("messages", _MESSAGES_READS, _count_messages)
        candidates = measure("candidates", _CANDIDATES_READS, _count_candidates)
        pending = measure("pending", _PENDING_READS, _count_pending)
        sink_conflicts = measure("sink_conflicts", _SINK_CONFLICTS_READS, _count_sink_conflicts)
        near_misses = measure("near_misses", _NEAR_MISSES_READS, _count_near_misses)
        runs = measure("runs", _RUNS_READS, _count_runs)
        conn.execute("COMMIT")
    except sqlite3.Error as exc:
        if _vanished(exc, path):
            return _no_state_db(days, start, end)
        raise _read_error(exc, path) from exc
    finally:
        conn.close()

    return StatsSnapshot(
        days=days,
        start=start,
        end=end,
        no_state_db=False,
        schema_version=version,
        messages=messages,
        candidates=candidates,
        pending=pending,
        sink_conflicts=sink_conflicts,
        near_misses=near_misses,
        runs=runs,
        reasons=reasons,
    )


def _check_days(days: object) -> None:
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        raise StatsError("days must be a whole number ≥ 1")


def _window(days: int, now: datetime) -> tuple[datetime, datetime]:
    try:
        end = now.astimezone(UTC).replace(microsecond=0)
        return end - timedelta(days=days), end
    except OverflowError as exc:
        raise StatsError(f"days {days} is too large: the window would start before year 1") from exc


def _no_state_db(days: int, start: datetime, end: datetime) -> StatsSnapshot:
    return StatsSnapshot(
        days=days,
        start=start,
        end=end,
        no_state_db=True,
        schema_version=None,
        messages=MessageCounts(total=0, by_source={}),
        candidates=0,
        pending=PendingCounts(total=0, pending=0, approved=0, rejected=0, reconciled=0, other=0),
        sink_conflicts=0,
        near_misses=0,
        runs=0,
        reasons={},
    )


def _missing_reason(conn: sqlite3.Connection, reads: dict[str, tuple[str, ...]]) -> str | None:
    """Name every table and column of `reads` the DB lacks, or None when all are present."""
    tables = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    missing_tables = sorted(table for table in reads if table not in tables)
    missing_columns: list[str] = []
    for table in reads:
        if table in tables:
            have = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
            missing_columns += [f"{table}.{col}" for col in reads[table] if col not in have]
    pieces = [f"missing table {table}" for table in missing_tables]
    pieces += [f"missing column {column}" for column in sorted(missing_columns)]
    return ", ".join(pieces) or None


def _in_window(column: str) -> str:
    # datetime() normalises CURRENT_TIMESTAMP and isoformat text alike, and turns text that is
    # not a date into NULL, which no window matches (#193 D9).
    return f"datetime({column}) BETWEEN :start AND :end"


def _count(conn: sqlite3.Connection, sql: str, window: _Window) -> int:
    return conn.execute(sql, window).fetchone()[0]


def _count_messages(conn: sqlite3.Connection, window: _Window) -> MessageCounts:
    rows = conn.execute(
        "SELECT source, COUNT(*) FROM seen_message "
        f"WHERE {_in_window('seen_at')} GROUP BY source ORDER BY source",
        window,
    ).fetchall()
    by_source = {source: count for source, count in rows}
    return MessageCounts(total=sum(by_source.values()), by_source=by_source)


def _count_candidates(conn: sqlite3.Connection, window: _Window) -> int:
    # One telemetry row per escalated candidate; the Tier 0 pending route skips the escalator,
    # so the two sets never overlap (#193 D8).
    extracted = _count(
        conn,
        "SELECT COUNT(*) FROM extraction_telemetry "
        f"WHERE tier <> 'tier0' AND {_in_window('created_at')}",
        window,
    )
    queued = _count(
        conn,
        f"SELECT COUNT(*) FROM pending WHERE {_QUEUED_ROW} AND {_TIER0_PENDING_REASON} "
        f"AND {_in_window('created_at')}",
        window,
    )
    return extracted + queued


def _count_pending(conn: sqlite3.Connection, window: _Window) -> PendingCounts:
    total, pending, approved, rejected, reconciled = conn.execute(
        "SELECT COUNT(*), "
        "COALESCE(SUM(status = 'pending'), 0), COALESCE(SUM(status = 'approved'), 0), "
        "COALESCE(SUM(status = 'rejected'), 0), COALESCE(SUM(status = 'reconciled'), 0) "
        f"FROM pending WHERE {_QUEUED_ROW} AND {_in_window('created_at')}",
        window,
    ).fetchone()
    return PendingCounts(
        total=total,
        pending=pending,
        approved=approved,
        rejected=rejected,
        reconciled=reconciled,
        other=total - pending - approved - rejected - reconciled,
    )


def _count_sink_conflicts(conn: sqlite3.Connection, window: _Window) -> int:
    return _count(
        conn,
        f"SELECT COUNT(*) FROM pending WHERE {_SINK_ROW} AND {_in_window('created_at')}",
        window,
    )


def _count_near_misses(conn: sqlite3.Connection, window: _Window) -> int:
    return _count(
        conn, f"SELECT COUNT(*) FROM near_miss WHERE {_in_window('created_at')}", window
    )


def _count_runs(conn: sqlite3.Connection, window: _Window) -> int:
    return _count(
        conn, f"SELECT COUNT(*) FROM service_run WHERE {_in_window('started_at')}", window
    )


def _sql_time(moment: datetime) -> str:
    # Matches CURRENT_TIMESTAMP's `YYYY-MM-DD HH:MM:SS`; isoformat zero-pads years below 1000.
    return moment.replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")


def _vanished(exc: sqlite3.Error, path: Path) -> bool:
    return getattr(exc, "sqlite_errorname", None) == "SQLITE_CANTOPEN" and not path.exists()


def _read_error(exc: sqlite3.Error, path: Path) -> StatsError:
    # Classified by error name, never message text, which varies between SQLite builds (#192 D16).
    name = getattr(exc, "sqlite_errorname", None) or ""
    if name == "SQLITE_BUSY" or name.startswith("SQLITE_BUSY_"):
        return StatsError("state DB is busy (cuecal run is writing); try again")
    if name == "SQLITE_NOTADB":
        return StatsError(f"state DB path {path} is not an SQLite database")
    if name == "SQLITE_READONLY_ROLLBACK":
        return StatsError(f"state DB {path} needs recovery; run any cuecal command once")
    return StatsError(f"cannot read state DB {path}: {exc}")
