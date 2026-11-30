"""Read-only summary of what `cuecal run` recorded in the state DB over the last N days."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cuecal import db, paths

BUSY_TIMEOUT_SECONDS = 5.0

_MESSAGES_READS: dict[str, tuple[str, ...]] = {"seen_message": ("seen_at", "source")}


@dataclass(frozen=True)
class MessageCounts:
    total: int
    by_source: dict[str, int]


@dataclass(frozen=True)
class StatsSnapshot:
    days: int
    start: datetime
    end: datetime
    no_state_db: bool
    schema_version: int | None
    messages: MessageCounts | None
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
        messages = None
        missing = _missing_reason(conn, _MESSAGES_READS)
        if missing:
            reasons["messages"] = missing
        else:
            messages = _count_messages(conn, start, end)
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


def _count_messages(conn: sqlite3.Connection, start: datetime, end: datetime) -> MessageCounts:
    rows = conn.execute(
        "SELECT source, COUNT(*) FROM seen_message "
        "WHERE datetime(seen_at) BETWEEN :start AND :end GROUP BY source ORDER BY source",
        {"start": _sql_time(start), "end": _sql_time(end)},
    ).fetchall()
    by_source = {source: count for source, count in rows}
    return MessageCounts(total=sum(by_source.values()), by_source=by_source)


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
