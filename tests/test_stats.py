from __future__ import annotations

import ast
import hashlib
import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from cuecal import db, paths, stats
from cuecal.lock import SingleInstanceLock
from cuecal.stats import MessageCounts, PendingCounts, StatsError, StatsSnapshot

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)


LATEST = len(db.MIGRATIONS)


def _make_db(path, version=LATEST):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        for target, script in enumerate(db.MIGRATIONS[:version], start=1):
            conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {target};\nCOMMIT;")
    return path


def _insert(path, table, rows):
    with closing(sqlite3.connect(path)) as conn:
        for row in rows:
            columns = ", ".join(row)
            marks = ", ".join("?" for _ in row)
            conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(row.values()))
        conn.commit()


def _text(moment):
    return moment if isinstance(moment, str) else _stamp(moment)


def _pending_row(key, created_at, **extra):
    return {
        "source": "gmail",
        "message_id": key,
        "candidate_json": "{}",
        "created_at": _text(created_at),
        **extra,
    }


def _near_miss_row(key, created_at):
    return {"source": "slack", "message_id": key, "created_at": _text(created_at)}


def _run_row(started_at):
    return {"started_at": started_at, "status": "ok"}


def _stamp(moment):
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _add_seen(path, rows):
    with closing(sqlite3.connect(path)) as conn:
        conn.executemany(
            "INSERT INTO seen_message (source, message_id, seen_at) VALUES (?, ?, ?)", rows
        )
        conn.commit()


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _user_version(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("PRAGMA user_version").fetchone()[0]


class _ConnectRecorder:
    def __init__(self, monkeypatch, before_open=None):
        self.calls = []
        self.statements = []
        real_connect = sqlite3.connect

        def connect(*args, **kwargs):
            self.calls.append((args, kwargs))
            if before_open is not None:
                before_open()
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(self.statements.append)
            return conn

        monkeypatch.setattr(sqlite3, "connect", connect)


def _refuse(*args, **kwargs):
    raise AssertionError("stats must not migrate or create the state DB")


def test_snapshot_opens_db_read_only_by_absolute_uri_without_db_connect(tmp_path, monkeypatch):
    path = _make_db(tmp_path / "dir with space" / "state.db")
    _add_seen(path, [("gmail", "m1", _stamp(datetime.now(UTC) - timedelta(hours=1)))])
    digest, version = _sha256(path), _user_version(path)
    monkeypatch.setattr(db, "connect", _refuse)
    monkeypatch.setattr(db, "migrate", _refuse)
    recorder = _ConnectRecorder(monkeypatch)

    result = stats.snapshot(7, db_path=path)

    assert isinstance(result, StatsSnapshot)
    assert result.messages == MessageCounts(total=1, by_source={"gmail": 1})
    args, kwargs = recorder.calls[0]
    assert args[0] == path.absolute().as_uri() + "?mode=ro"
    assert kwargs["uri"] is True
    assert _sha256(path) == digest
    assert _user_version(path) == version

    monkeypatch.chdir(path.parent)
    monkeypatch.setenv("CUECAL_DB", "state.db")
    relative = stats.snapshot(7)

    assert isinstance(relative, StatsSnapshot)
    assert relative.messages.total == 1
    assert recorder.calls[-1][0][0] == path.absolute().as_uri() + "?mode=ro"
    assert _sha256(path) == digest


def test_missing_db_and_parent_returns_zeros_and_creates_nothing(tmp_path):
    result = stats.snapshot(7, db_path=tmp_path / "missing" / "state.db")

    assert result.no_state_db is True
    assert result.schema_version is None
    assert result.messages == MessageCounts(total=0, by_source={})
    assert result.reasons == {}
    assert list(tmp_path.iterdir()) == []


def test_db_vanishing_before_open_returns_zeros_and_creates_nothing(tmp_path, monkeypatch):
    path = _make_db(tmp_path / "state" / "state.db")
    recorder = _ConnectRecorder(monkeypatch, before_open=path.unlink)

    result = stats.snapshot(7, db_path=path)

    assert len(recorder.calls) == 1
    assert result.no_state_db is True
    assert result.schema_version is None
    assert result.messages == MessageCounts(total=0, by_source={})
    assert result.reasons == {}
    assert list(path.parent.iterdir()) == []


def test_existing_db_that_cannot_be_opened_raises_naming_the_path_not_zeros(
    tmp_path, monkeypatch
):
    path = _make_db(tmp_path / "state.db")
    before = path.read_bytes()
    refusal = sqlite3.OperationalError("unable to open database file")
    refusal.sqlite_errorname = "SQLITE_CANTOPEN"

    def connect(*args, **kwargs):
        raise refusal

    monkeypatch.setattr(sqlite3, "connect", connect)

    with pytest.raises(StatsError) as excinfo:
        stats.snapshot(7, db_path=path)

    assert str(path) in str(excinfo.value)
    assert excinfo.value.__cause__ is refusal
    assert path.read_bytes() == before


def test_newer_schema_raises_before_any_data_query(tmp_path, monkeypatch):
    path = _make_db(tmp_path / "state.db")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f"PRAGMA user_version = {len(db.MIGRATIONS) + 1}")
    recorder = _ConnectRecorder(monkeypatch)

    with pytest.raises(StatsError) as excinfo:
        stats.snapshot(7, db_path=path)

    assert str(excinfo.value) == "state DB is schema v10, newer than this cuecal (v9)"
    assert "PRAGMA user_version" in recorder.statements
    tables = ("sqlite_master", "table_info", "seen_message", "pending", "near_miss")
    assert not [s for s in recorder.statements if any(name in s for name in tables)]


def test_snapshot_reads_everything_in_one_transaction_on_one_connection(tmp_path, monkeypatch):
    path = _make_db(tmp_path / "state.db")
    _add_seen(path, [("gmail", "m1", _stamp(NOW - timedelta(days=1)))])
    recorder = _ConnectRecorder(monkeypatch)

    stats.snapshot(7, db_path=path, now=NOW)

    assert len(recorder.calls) == 1
    statements = recorder.statements
    assert statements.count("BEGIN") == 1
    begin = statements.index("BEGIN")
    end = next(i for i, s in enumerate(statements) if s in ("COMMIT", "ROLLBACK"))
    selects = [i for i, s in enumerate(statements) if s.lstrip().upper().startswith("SELECT")]
    assert any("seen_message" in statements[i] for i in selects)
    assert all(begin < i < end for i in selects)


def test_snapshot_ignores_a_held_run_lock(tmp_path, monkeypatch):
    path = _make_db(tmp_path / "state.db")
    monkeypatch.setenv("CUECAL_LOCK_PATH", str(tmp_path / "cuecal.lock"))
    lock = SingleInstanceLock()
    assert lock.path == paths.lock_path()
    assert lock.acquire()
    try:
        result = stats.snapshot(7, db_path=path)
    finally:
        lock.release()

    assert isinstance(result, StatsSnapshot)


def test_snapshot_waits_out_a_short_write_lock(tmp_path):
    path = _make_db(tmp_path / "state.db")
    _add_seen(path, [("gmail", "m1", _stamp(NOW - timedelta(days=1)))])
    holder = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN EXCLUSIVE")
    release = threading.Timer(0.2, holder.execute, ("COMMIT",))
    started = time.monotonic()
    release.start()
    try:
        result = stats.snapshot(7, db_path=path, now=NOW)
    finally:
        release.join()
        holder.close()

    assert time.monotonic() - started >= 0.1
    assert result.messages == MessageCounts(total=1, by_source={"gmail": 1})


def test_snapshot_raises_busy_when_the_write_lock_outlasts_the_timeout(tmp_path, monkeypatch):
    path = _make_db(tmp_path / "state.db")
    monkeypatch.setattr(stats, "BUSY_TIMEOUT_SECONDS", 0.1)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(StatsError) as excinfo:
            stats.snapshot(7, db_path=path)
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    assert str(excinfo.value) == "state DB is busy (cuecal run is writing); try again"
    assert isinstance(excinfo.value.__cause__, sqlite3.OperationalError)


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 11, 28, 12, 0, 0, 750000, tzinfo=UTC),
        datetime(2026, 11, 28, 4, 0, 0, 750000, tzinfo=timezone(timedelta(hours=-8))),
    ],
)
def test_window_is_whole_second_utc_ending_at_now(tmp_path, now):
    result = stats.snapshot(7, db_path=tmp_path / "state.db", now=now)

    assert result.start == datetime(2026, 11, 21, 12, 0, 0, tzinfo=UTC)
    assert result.end == datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
    assert result.start.utcoffset() == timedelta(0)
    assert result.end.utcoffset() == timedelta(0)
    assert result.days == 7


def test_window_without_now_uses_the_current_utc_second(tmp_path):
    result = stats.snapshot(7, db_path=_make_db(tmp_path / "state.db"))

    assert result.end.utcoffset() == timedelta(0)
    assert result.end.microsecond == 0
    assert abs(datetime.now(UTC) - result.end) < timedelta(seconds=2)
    assert result.start == result.end - timedelta(days=7)


def test_messages_count_both_window_edges_inclusively(tmp_path):
    path = _make_db(tmp_path / "state.db")
    start = NOW - timedelta(days=7)
    stamps = [
        start - timedelta(seconds=1),
        start,
        NOW,
        NOW + timedelta(seconds=1),
        NOW - timedelta(days=40),
    ]
    _add_seen(path, [("gmail", f"m{i}", _stamp(s)) for i, s in enumerate(stamps)])

    assert stats.snapshot(7, db_path=path, now=NOW).messages.total == 2
    assert stats.snapshot(30, db_path=path, now=NOW).messages.total == 3


def test_messages_are_counted_per_source_inside_the_window(tmp_path):
    path = _make_db(tmp_path / "state.db")
    recent = _stamp(NOW - timedelta(days=1))
    _add_seen(
        path,
        [
            ("gmail", "g1", recent),
            ("gmail", "g2", recent),
            ("slack", "s1", recent),
            ("gmail", "g-old", _stamp(NOW - timedelta(days=10))),
        ],
    )

    messages = stats.snapshot(7, db_path=path, now=NOW).messages

    assert messages.by_source == {"gmail": 2, "slack": 1}
    assert messages.total == 3


@pytest.mark.parametrize("days", [0, -1, 7.5, "7", True])
def test_days_that_are_not_a_positive_whole_number_are_refused(tmp_path, days):
    with pytest.raises(StatsError) as excinfo:
        stats.snapshot(days, db_path=tmp_path / "missing" / "state.db")

    assert str(excinfo.value) == "days must be a whole number ≥ 1"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("now", [None, NOW])
def test_days_too_large_for_dates_raise_stats_error_not_overflow(tmp_path, now):
    with pytest.raises(StatsError):
        stats.snapshot(10**7, db_path=tmp_path / "missing" / "state.db", now=now)

    assert list(tmp_path.iterdir()) == []


def test_naive_now_is_refused(tmp_path):
    with pytest.raises(StatsError) as excinfo:
        stats.snapshot(7, db_path=tmp_path / "missing" / "state.db", now=datetime(2026, 11, 28))

    assert str(excinfo.value) == "now must be timezone-aware"
    assert list(tmp_path.iterdir()) == []


def test_text_file_at_db_path_raises_naming_the_path_and_is_untouched(tmp_path):
    path = tmp_path / "state.db"
    path.write_text("this is not a database\n" * 20, encoding="utf-8")
    before = path.read_bytes()

    with pytest.raises(StatsError) as excinfo:
        stats.snapshot(7, db_path=path)

    assert str(path) in str(excinfo.value)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


def test_directory_at_db_path_raises_naming_the_path(tmp_path):
    path = tmp_path / "state.db"
    path.mkdir()

    with pytest.raises(StatsError) as excinfo:
        stats.snapshot(7, db_path=path)

    assert str(path) in str(excinfo.value)
    assert path.is_dir()
    assert list(path.iterdir()) == []


def test_hot_journal_raises_needs_recovery_and_leaves_both_files_untouched(tmp_path):
    live = _make_db(tmp_path / "live" / "state.db")
    _add_seen(
        live, [("gmail", f"m{i:05d}-" + "x" * 200, _stamp(NOW)) for i in range(3000)]
    )
    copy_dir = tmp_path / "copy"
    copy_dir.mkdir()
    copy, copy_journal = copy_dir / "state.db", copy_dir / "state.db-journal"
    writer = sqlite3.connect(live, isolation_level=None)
    try:
        writer.execute("PRAGMA cache_size=1")
        writer.execute("BEGIN")
        writer.execute("UPDATE seen_message SET seen_at = '2026-11-01 00:00:00'")
        copy.write_bytes(live.read_bytes())
        copy_journal.write_bytes(live.with_name("state.db-journal").read_bytes())
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    assert copy_journal.stat().st_size > 0
    before = {p.name: p.read_bytes() for p in (copy, copy_journal)}

    with pytest.raises(StatsError) as excinfo:
        stats.snapshot(7, db_path=copy)

    assert "needs recovery; run any cuecal command once" in str(excinfo.value)
    assert {p.name: p.read_bytes() for p in copy_dir.iterdir()} == before


def test_zero_byte_db_is_an_empty_db_with_messages_missing(tmp_path):
    path = tmp_path / "state.db"
    path.touch()

    result = stats.snapshot(7, db_path=path)

    assert result.no_state_db is False
    assert result.schema_version == 0
    assert result.messages is None
    assert result.reasons["messages"] == "missing table seen_message"
    assert result.runs is None
    assert path.stat().st_size == 0


def test_missing_column_makes_messages_none_with_its_reason(tmp_path):
    path = tmp_path / "state.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE seen_message (source TEXT, message_id TEXT)")
        conn.execute("PRAGMA user_version = 1")

    result = stats.snapshot(7, db_path=path)

    assert result.messages is None
    assert result.reasons["messages"] == "missing column seen_message.seen_at"


ZERO_PENDING = PendingCounts(
    total=0, pending=0, approved=0, rejected=0, reconciled=0, other=0, counted_by="queued_at"
)


def test_missing_db_reports_every_new_figure_as_zero(tmp_path):
    result = stats.snapshot(7, db_path=tmp_path / "missing" / "state.db")

    assert result.candidates == 0
    assert result.sink_conflicts == 0
    assert result.near_misses == 0
    assert result.runs == 0
    assert result.pending == ZERO_PENDING


def _fill_every_read_table(path, version):
    recent = NOW - timedelta(days=1)
    _add_seen(path, [("gmail", "m1", _stamp(recent))])
    _insert(path, "service_run", [_run_row(recent.isoformat())])
    status = {"status": "approved", "reason": "tier 0 pending (x)"} if version >= 3 else {}
    sink_row = {**_pending_row("s1", recent), "source": "sink:zoho"}
    _insert(path, "pending", [_pending_row("p1", recent, **status), sink_row])
    if version >= 4:
        _insert(path, "near_miss", [_near_miss_row("n1", recent)])


def test_v6_db_reports_only_candidates_missing(tmp_path):
    path = _make_db(tmp_path / "state.db", version=6)
    _fill_every_read_table(path, 6)

    result = stats.snapshot(7, db_path=path, now=NOW)

    assert result.candidates is None
    assert result.reasons == {"candidates": "missing table extraction_telemetry"}
    assert result.messages.total == 1
    assert result.pending == PendingCounts(
        total=1, pending=0, approved=1, rejected=0, reconciled=0, other=0
    )
    assert result.sink_conflicts == 1
    assert result.near_misses == 1
    assert result.runs == 1


def test_v2_db_reports_each_figure_missing_a_table_or_column_as_none(tmp_path):
    path = _make_db(tmp_path / "state.db", version=2)
    _fill_every_read_table(path, 2)

    result = stats.snapshot(7, db_path=path, now=NOW)

    assert result.reasons == {
        "candidates": "missing table extraction_telemetry, missing column pending.reason",
        "near_misses": "missing table near_miss",
        "pending": "missing column pending.status",
    }
    assert result.candidates is None
    assert result.near_misses is None
    assert result.pending is None
    assert result.messages.total == 1
    assert result.sink_conflicts == 1
    assert result.runs == 1


def test_runs_count_isoformat_started_at_on_both_window_edges_inclusively(tmp_path):
    path = _make_db(tmp_path / "state.db")
    start = NOW - timedelta(days=7)
    edges = [start - timedelta(seconds=1), start, NOW, NOW + timedelta(seconds=1)]
    _insert(path, "service_run", [_run_row(moment.isoformat()) for moment in edges])
    assert edges[0].isoformat().endswith("+00:00")

    assert stats.snapshot(7, db_path=path, now=NOW).runs == 2


def test_candidates_count_non_tier0_telemetry_and_tier0_pending_by_exact_reason(tmp_path):
    path = _make_db(tmp_path / "state.db")
    recent = NOW - timedelta(days=1)
    _insert(
        path,
        "extraction_telemetry",
        [
            {"source": "gmail", "message_id": f"t{i}", "tier": tier, "created_at": _stamp(recent)}
            for i, tier in enumerate(["local", "regex", "tier0"])
        ],
    )
    _insert(
        path,
        "pending",
        [
            _pending_row(
                "p1", recent, reason="tier 0 pending (new_invite 0.71)", status="approved"
            ),
            _pending_row("p2", recent, reason="Tier 0 Pending (x)"),
            _pending_row("p3", recent, reason="low confidence (0.40 < 0.80)"),
            {**_pending_row("s1", recent, reason="tier 0 pending (x)"), "source": "sink:zoho"},
        ],
    )

    assert stats.snapshot(7, db_path=path, now=NOW).candidates == 3


def test_pending_counts_queued_rows_by_status_with_unknown_statuses_in_other(tmp_path):
    path = _make_db(tmp_path / "state.db")
    recent = NOW - timedelta(days=1)
    statuses = ["pending", "pending", "approved", "rejected", "reconciled", "archived"]
    _insert(
        path,
        "pending",
        [_pending_row(f"p{i}", recent, status=status) for i, status in enumerate(statuses)]
        + [
            {**_pending_row("s1", recent), "source": "sink:zoho"},
            _pending_row("old", NOW - timedelta(days=10), status="approved"),
        ],
    )

    assert stats.snapshot(7, db_path=path, now=NOW).pending == PendingCounts(
        total=6, pending=2, approved=1, rejected=1, reconciled=1, other=1, counted_by="queued_at"
    )


def test_sink_conflicts_match_the_prefix_case_sensitively_and_near_misses_use_the_window(
    tmp_path,
):
    path = _make_db(tmp_path / "state.db")
    recent, old = NOW - timedelta(days=1), NOW - timedelta(days=10)
    _insert(
        path,
        "pending",
        [
            {**_pending_row(key, moment), "source": source}
            for key, moment, source in [
                ("s1", recent, "sink:zoho"),
                ("s2", recent, "sink:zoho"),
                ("s3", recent, "Sink:zoho"),
                ("s4", old, "sink:zoho"),
            ]
        ],
    )
    _insert(
        path,
        "near_miss",
        [_near_miss_row("n1", recent), _near_miss_row("n2", recent), _near_miss_row("n3", old)],
    )

    result = stats.snapshot(7, db_path=path, now=NOW)

    assert result.sink_conflicts == 2
    assert result.near_misses == 2


def test_current_db_with_only_old_rows_reports_every_figure_as_zero(tmp_path):
    path = _make_db(tmp_path / "state.db")
    old = NOW - timedelta(days=41)
    _add_seen(path, [("gmail", "m1", _stamp(old))])
    _insert(
        path,
        "extraction_telemetry",
        [{"source": "gmail", "message_id": "t1", "tier": "local", "created_at": _stamp(old)}],
    )
    _insert(
        path,
        "pending",
        [
            _pending_row("p1", old, reason="tier 0 pending (x)"),
            {**_pending_row("s1", old), "source": "sink:zoho"},
        ],
    )
    _insert(path, "near_miss", [_near_miss_row("n1", old)])
    _insert(path, "service_run", [_run_row(old.isoformat())])

    result = stats.snapshot(30, db_path=path, now=NOW)

    assert result.no_state_db is False
    assert result.reasons == {}
    assert result.messages.total == 0
    assert result.candidates == 0
    assert result.pending == ZERO_PENDING
    assert result.sink_conflicts == 0
    assert result.near_misses == 0
    assert result.runs == 0


def test_rows_whose_created_at_is_not_a_date_are_not_counted(tmp_path):
    path = _make_db(tmp_path / "state.db")
    recent = NOW - timedelta(days=1)
    _insert(path, "pending", [_pending_row("bad", "not a date"), _pending_row("ok", recent)])
    _insert(path, "near_miss", [_near_miss_row("bad", "not a date"), _near_miss_row("ok", recent)])

    result = stats.snapshot(7, db_path=path, now=NOW)

    assert result.pending.total == 1
    assert result.near_misses == 1


def test_stats_imports_nothing_that_reaches_network_keyring_llm_lock_or_sinks():
    tree = ast.parse(Path(stats.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imported.add(module)
            imported |= {f"{module}.{alias.name}" for alias in node.names}
    banned = ("requests", "keyring", "socket", "cuecal.secrets", "cuecal.extract", "cuecal.lock")
    banned += ("cuecal.sinks",)

    assert not [
        name for name in imported for ban in banned if name == ban or name.startswith(ban + ".")
    ]
