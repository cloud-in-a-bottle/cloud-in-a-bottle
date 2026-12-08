from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC
from datetime import datetime
from datetime import time
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import compute_space.core.auto_update.runner as runner_mod
import compute_space.core.system_agent.client as client_mod
from compute_space.core.auto_update.config import AutoUpdateConfig
from compute_space.core.auto_update.config import AutoUpdateLastRun
from compute_space.core.auto_update.config import AutoUpdateOutcome
from compute_space.core.auto_update.config import is_valid_timezone
from compute_space.core.auto_update.config import read_auto_update_config
from compute_space.core.auto_update.config import read_last_run
from compute_space.core.auto_update.config import record_last_run
from compute_space.core.auto_update.config import write_auto_update_config
from compute_space.core.settings_store import set_setting
from compute_space.db import get_db
from compute_space.db.connection import init_db
from openhost_system_agent.protocol import FetchResult
from openhost_system_agent.protocol import MigrationStatus
from openhost_system_agent.protocol import RebootStatus
from openhost_system_agent.protocol import RemoteInfo
from openhost_system_agent.protocol import UpdateChannel
from openhost_system_agent.updater import progress as agent_progress

_NOW = datetime(2026, 10, 9, 4, 2, tzinfo=UTC)
_AT_4 = time(4, 0)
_UTC = ZoneInfo("UTC")
_CHICAGO = ZoneInfo("America/Chicago")
_CONFIG = AutoUpdateConfig(enabled=True, time=_AT_4, timezone="UTC")


# ─────────────── schedule ───────────────


def test_next_run_later_today() -> None:
    now = datetime(2026, 10, 9, 3, 59, tzinfo=UTC)
    assert runner_mod._next_datetime_at(_AT_4, _UTC, now) == datetime(2026, 10, 9, 4, 0, tzinfo=UTC)


def test_next_run_tomorrow_once_today_has_passed() -> None:
    assert runner_mod._next_datetime_at(_AT_4, _UTC, _NOW) == datetime(2026, 10, 10, 4, 0, tzinfo=UTC)


def test_next_run_at_the_scheduled_time_is_tomorrow() -> None:
    now = datetime(2026, 10, 9, 4, 0, tzinfo=UTC)
    assert runner_mod._next_datetime_at(_AT_4, _UTC, now) == datetime(2026, 10, 10, 4, 0, tzinfo=UTC)


def test_first_due_catches_up_a_time_missed_across_a_restart() -> None:
    yesterday = datetime(2026, 10, 8, 4, 1, tzinfo=UTC)
    assert runner_mod._first_update_due(_AT_4, _UTC, yesterday, _NOW) == datetime(2026, 10, 9, 4, 0, tzinfo=UTC)


def test_first_due_waits_when_the_most_recent_time_already_ran() -> None:
    today = datetime(2026, 10, 9, 4, 1, tzinfo=UTC)
    assert runner_mod._first_update_due(_AT_4, _UTC, today, _NOW) == datetime(2026, 10, 10, 4, 0, tzinfo=UTC)


def test_first_due_waits_without_a_recorded_run() -> None:
    assert runner_mod._first_update_due(_AT_4, _UTC, None, _NOW) == datetime(2026, 10, 10, 4, 0, tzinfo=UTC)


_AT_6 = time(6, 0)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        # 06:00 CDT is 11:00 UTC, and 06:00 CST is 12:00 UTC.
        (datetime(2026, 7, 15, 10, 0, tzinfo=UTC), datetime(2026, 7, 15, 11, 0, tzinfo=UTC)),
        (datetime(2026, 1, 15, 11, 30, tzinfo=UTC), datetime(2026, 1, 15, 12, 0, tzinfo=UTC)),
        # The clocks go back at 02:00 on Nov 1: the 6am after the change is an hour later in UTC.
        (datetime(2026, 10, 31, 12, 0, tzinfo=UTC), datetime(2026, 11, 1, 12, 0, tzinfo=UTC)),
        # And forward at 02:00 on Mar 8.
        (datetime(2026, 3, 7, 13, 0, tzinfo=UTC), datetime(2026, 3, 8, 11, 0, tzinfo=UTC)),
        # Late evening in Chicago is already the next day in UTC.
        (datetime(2026, 7, 16, 4, 0, tzinfo=UTC), datetime(2026, 7, 16, 11, 0, tzinfo=UTC)),
    ],
)
def test_next_run_keeps_the_local_time_across_daylight_saving(now: datetime, expected: datetime) -> None:
    assert runner_mod._next_datetime_at(_AT_6, _CHICAGO, now) == expected
    assert expected.astimezone(_CHICAGO).time() == _AT_6


def test_a_time_skipped_by_the_clocks_going_forward_shifts_by_the_gap() -> None:
    # 02:30 doesn't exist in Chicago on Mar 8; it runs at 03:30 CDT, an hour after 01:30 CST.
    now = datetime(2026, 3, 8, 6, 0, tzinfo=UTC)
    due = runner_mod._next_datetime_at(time(2, 30), _CHICAGO, now)
    assert due == datetime(2026, 3, 8, 8, 30, tzinfo=UTC)
    assert due.astimezone(_CHICAGO).time() == time(3, 30)


def test_a_time_repeated_by_the_clocks_going_back_runs_once() -> None:
    # 01:30 happens twice in Chicago on Nov 1; it runs at the first one, and the next run is the next day.
    now = datetime(2026, 11, 1, 6, 0, tzinfo=UTC)
    first = runner_mod._next_datetime_at(time(1, 30), _CHICAGO, now)
    assert first == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    assert runner_mod._next_datetime_at(time(1, 30), _CHICAGO, first) == datetime(2026, 11, 2, 7, 30, tzinfo=UTC)


def test_first_due_catches_up_in_the_schedules_timezone() -> None:
    # 06:00 in Chicago on Jul 15 was 11:00 UTC; the last run was the day before.
    now = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
    last = datetime(2026, 7, 14, 11, 1, tzinfo=UTC)
    assert runner_mod._first_update_due(_AT_6, _CHICAGO, last, now) == datetime(2026, 7, 15, 11, 0, tzinfo=UTC)
    assert runner_mod._first_update_due(_AT_6, _CHICAGO, now, now) == datetime(2026, 7, 16, 11, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("target", "now", "expected"),
    [
        # Before the shifted spring-forward run, yesterday's window is the most recent one.
        (time(2, 30), datetime(2026, 3, 8, 8, 15, tzinfo=UTC), datetime(2026, 3, 7, 8, 30, tzinfo=UTC)),
        # Once the shifted run is due, a restart catches it up, including exactly at the boundary.
        (time(2, 30), datetime(2026, 3, 8, 8, 30, tzinfo=UTC), datetime(2026, 3, 8, 8, 30, tzinfo=UTC)),
        (time(2, 30), datetime(2026, 3, 8, 8, 45, tzinfo=UTC), datetime(2026, 3, 8, 8, 30, tzinfo=UTC)),
        # During either occurrence of the repeated hour, only the first scheduled instant counts.
        (time(1, 30), datetime(2026, 11, 1, 6, 45, tzinfo=UTC), datetime(2026, 11, 1, 6, 30, tzinfo=UTC)),
        (time(1, 30), datetime(2026, 11, 1, 7, 15, tzinfo=UTC), datetime(2026, 11, 1, 6, 30, tzinfo=UTC)),
        (time(1, 30), datetime(2026, 11, 1, 7, 45, tzinfo=UTC), datetime(2026, 11, 1, 6, 30, tzinfo=UTC)),
    ],
)
def test_restart_catches_up_dst_windows_once(target: time, now: datetime, expected: datetime) -> None:
    last = expected - timedelta(days=1)
    assert runner_mod._first_update_due(target, _CHICAGO, last, now) == expected
    # A recorded run at that instant must not be repeated after a restart.
    assert runner_mod._first_update_due(target, _CHICAGO, expected, now) > now


# ─────────────── config ───────────────


@pytest.fixture
def migrated_db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    init_db(str(tmp_path / "router.db"))
    with closing(get_db()) as db:
        yield db


def test_fresh_instance_defaults_to_enabled(migrated_db: sqlite3.Connection) -> None:
    config = read_auto_update_config(migrated_db)
    assert config.enabled is True


def test_default_time_is_4am_utc(migrated_db: sqlite3.Connection) -> None:
    config = read_auto_update_config(migrated_db)
    assert (config.time, config.timezone) == (_AT_4, "UTC")


def test_existing_instance_migrated_to_v16_stays_disabled(tmp_path: Path) -> None:
    # An instance that predates auto-updates reaches v16 through the migration, not schema.sql.
    db_path = str(tmp_path / "router.db")
    with closing(sqlite3.connect(db_path)) as db:
        db.executescript((Path(__file__).parent / "snapshots" / "empty" / "v0001.sql").read_text())
    init_db(db_path)
    with closing(get_db()) as db:
        assert read_auto_update_config(db).enabled is False


def test_utc_time_from_before_v19_keeps_its_schedule(tmp_path: Path) -> None:
    db_path = str(tmp_path / "router.db")
    with closing(sqlite3.connect(db_path)) as db:
        db.executescript((Path(__file__).parent / "snapshots" / "auto_update_time_utc" / "v0016.sql").read_text())
    init_db(db_path)
    with closing(get_db()) as db:
        assert read_auto_update_config(db) == AutoUpdateConfig(enabled=False, time=time(14, 30), timezone="UTC")


@pytest.mark.parametrize("timezone", ["America/Chicago", "Asia/Kolkata", "Asia/Calcutta", "UTC"])
def test_config_roundtrip(migrated_db: sqlite3.Connection, timezone: str) -> None:
    config = AutoUpdateConfig(enabled=False, time=time(9, 30), timezone=timezone)
    write_auto_update_config(migrated_db, config)
    assert read_auto_update_config(migrated_db) == config


@pytest.mark.parametrize("timezone", ["Mars/Olympus_Mons", "", "../../etc/passwd", "CST"])
def test_unknown_timezone_is_rejected(timezone: str) -> None:
    assert not is_valid_timezone(timezone)


def test_invalid_timezone_setting_fails_loudly(migrated_db: sqlite3.Connection) -> None:
    set_setting(migrated_db, "auto_update_timezone", "Mars/Olympus_Mons")
    with pytest.raises(ValueError):
        read_auto_update_config(migrated_db)


def test_invalid_enabled_value_fails_loudly(migrated_db: sqlite3.Connection) -> None:
    set_setting(migrated_db, "auto_update_enabled", "yes")
    with pytest.raises(ValueError):
        read_auto_update_config(migrated_db)


# ─────────────── runner ───────────────


def _status(ok: bool = True, reason: str = "") -> MigrationStatus:
    return MigrationStatus(ok=ok, reason=reason, message="msg", current_host_version=1, expected_version=1)


@pytest.fixture(autouse=True)
def _fresh_apply_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_mod, "_apply_is_running", lambda: True)
    if client_mod.apply_lock.locked():
        client_mod.apply_lock.release()


class FakeAgent:
    """On the tags channel and behind the latest release unless a test changes it."""

    def __init__(self) -> None:
        self.channel = UpdateChannel.TAGS
        self.fetch_state = "BEHIND_REMOTE"
        self.status = _status()
        self.reboot = RebootStatus(required=False, pending=False, message="No reboot is needed.")
        self.apply_error: Exception | None = None
        self.applied = 0

    async def get_remote(self) -> RemoteInfo:
        return RemoteInfo(url="https://example.com/r", ref="v1", channel=self.channel)

    async def fetch(self) -> FetchResult:
        return FetchResult(state=self.fetch_state)

    async def get_status(self) -> MigrationStatus:
        return self.status

    async def get_reboot_status(self) -> RebootStatus:
        return self.reboot

    async def start_apply(self) -> None:
        if self.apply_error is not None:
            raise self.apply_error
        self.applied += 1


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch, migrated_db: sqlite3.Connection) -> FakeAgent:
    fake = FakeAgent()
    monkeypatch.setattr(runner_mod, "system_agent_get_remote", fake.get_remote)
    monkeypatch.setattr(runner_mod, "system_agent_fetch", fake.fetch)
    monkeypatch.setattr(runner_mod, "system_agent_status", fake.get_status)
    monkeypatch.setattr(runner_mod, "system_agent_reboot_status", fake.get_reboot_status)
    monkeypatch.setattr(client_mod, "_start_apply", fake.start_apply)
    write_auto_update_config(migrated_db, _CONFIG)
    return fake


def _outcome(db: sqlite3.Connection) -> AutoUpdateOutcome | None:
    last = read_last_run(db)
    return last.outcome if last else None


@pytest.mark.asyncio
async def test_runner_launches_update_when_due(agent: FakeAgent, migrated_db: sqlite3.Connection) -> None:
    await runner_mod.run_auto_update()
    assert agent.applied == 1
    assert _outcome(migrated_db) == AutoUpdateOutcome.STARTED
    # Held until the walk stops this process.
    assert client_mod.apply_lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", [UpdateChannel.BRANCH, UpdateChannel.PINNED])
async def test_runner_skips_off_the_tags_channel(
    agent: FakeAgent, migrated_db: sqlite3.Connection, channel: UpdateChannel
) -> None:
    agent.channel = channel
    await runner_mod.run_auto_update()
    assert agent.applied == 0
    assert _outcome(migrated_db) == AutoUpdateOutcome.NOT_ON_TAGS


@pytest.mark.asyncio
async def test_runner_skips_dirty_tree(agent: FakeAgent, migrated_db: sqlite3.Connection) -> None:
    agent.fetch_state = "DIRTY"
    await runner_mod.run_auto_update()
    assert agent.applied == 0
    assert _outcome(migrated_db) == AutoUpdateOutcome.DIRTY


@pytest.mark.asyncio
async def test_runner_up_to_date(agent: FakeAgent, migrated_db: sqlite3.Connection) -> None:
    agent.fetch_state = "UP_TO_DATE"
    await runner_mod.run_auto_update()
    assert agent.applied == 0
    assert _outcome(migrated_db) == AutoUpdateOutcome.UP_TO_DATE


@pytest.mark.asyncio
async def test_runner_applies_pending_migrations_when_up_to_date(
    agent: FakeAgent, migrated_db: sqlite3.Connection
) -> None:
    agent.fetch_state = "UP_TO_DATE"
    agent.status = _status(ok=False, reason="behind")
    await runner_mod.run_auto_update()
    assert agent.applied == 1


@pytest.mark.asyncio
async def test_runner_walks_to_reboot_when_up_to_date(agent: FakeAgent, migrated_db: sqlite3.Connection) -> None:
    # Nothing to update, but installed packages wait on a reboot, which the walk ends with.
    agent.fetch_state = "UP_TO_DATE"
    agent.reboot = RebootStatus(required=True, pending=True, message="Installed updates need a reboot.")
    await runner_mod.run_auto_update()
    assert agent.applied == 1
    last = read_last_run(migrated_db)
    assert last is not None and last.outcome == AutoUpdateOutcome.STARTED
    assert last.describe() == "Started an update to reboot and finish installing system updates."


@pytest.mark.asyncio
async def test_runner_records_broken_migration_state(agent: FakeAgent, migrated_db: sqlite3.Connection) -> None:
    agent.status = _status(ok=False, reason="ahead")
    await runner_mod.run_auto_update()
    assert agent.applied == 0
    last = read_last_run(migrated_db)
    assert last is not None and last.describe() == "Failed: msg"


@pytest.mark.asyncio
async def test_runner_records_agent_failure(
    agent: FakeAgent, migrated_db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing() -> RemoteInfo:
        raise client_mod.SystemAgentError("agent unreachable")

    monkeypatch.setattr(runner_mod, "system_agent_get_remote", failing)
    await runner_mod.run_auto_update()
    last = read_last_run(migrated_db)
    assert last is not None and last.describe() == "Failed: could not check for updates: agent unreachable"


@pytest.mark.asyncio
async def test_runner_records_launch_failure_and_releases_lock(
    agent: FakeAgent, migrated_db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def noop(*_: object) -> None:
        return None

    monkeypatch.setattr(client_mod, "record_apply_failure", noop)
    monkeypatch.setattr(client_mod, "system_agent_clear_update_token", noop)
    agent.apply_error = client_mod.SystemAgentError("boom")
    await runner_mod.run_auto_update()
    assert _outcome(migrated_db) == AutoUpdateOutcome.FAILED
    assert not client_mod.apply_lock.locked()


@pytest.mark.asyncio
async def test_runner_skips_while_another_update_holds_the_lock(
    agent: FakeAgent, migrated_db: sqlite3.Connection
) -> None:
    await client_mod.apply_lock.acquire()
    await runner_mod.run_auto_update()
    assert agent.applied == 0
    assert _outcome(migrated_db) == AutoUpdateOutcome.ALREADY_RUNNING


@pytest.mark.asyncio
async def test_runner_releases_lock_when_a_walk_is_already_running(
    agent: FakeAgent, migrated_db: sqlite3.Connection
) -> None:
    # A walk started outside compute_space (e.g. the CLI) may fail before stopping openhost; holding the lock for it
    # would block every later update until restart.
    agent.apply_error = client_mod.SystemAgentError("An update is already in progress.")
    await runner_mod.run_auto_update()
    assert _outcome(migrated_db) == AutoUpdateOutcome.ALREADY_RUNNING
    assert not client_mod.apply_lock.locked()


@pytest.mark.asyncio
async def test_scheduler_recovers_after_detached_manual_preflight_failure(
    agent: FakeAgent, migrated_db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENHOST_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(client_mod, "_apply_is_running", lambda: False)
    monkeypatch.setattr(client_mod, "_APPLY_POLL_SECONDS", 0)
    agent_progress.reset_progress()
    await client_mod.apply_lock.acquire()
    assert await client_mod.system_agent_apply() == client_mod.ApplyLaunch.STARTED
    await runner_mod.run_auto_update()
    assert _outcome(migrated_db) == AutoUpdateOutcome.ALREADY_RUNNING
    agent_progress.record(agent_progress.Phase.FAILED, "Working tree is dirty")
    await asyncio.wait_for(asyncio.gather(*client_mod._apply_tasks), 5)
    assert not client_mod.apply_lock.locked()

    monkeypatch.setattr(client_mod, "_apply_is_running", lambda: True)
    await runner_mod.run_auto_update()
    assert agent.applied == 2
    assert _outcome(migrated_db) == AutoUpdateOutcome.STARTED
    assert client_mod.apply_lock.locked()


@pytest.mark.asyncio
async def test_runner_failed_record_does_not_leak_lock(
    agent: FakeAgent, migrated_db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_record(run: AutoUpdateLastRun) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(runner_mod, "_record", failing_record)
    with pytest.raises(sqlite3.OperationalError):
        await runner_mod.run_auto_update()
    assert agent.applied == 0
    assert not client_mod.apply_lock.locked()


@pytest.mark.asyncio
async def test_scheduler_survives_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    second_call = asyncio.Event()

    async def wait_and_run() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError("invalid auto_update_enabled setting")
        second_call.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runner_mod, "_run_if_due", wait_and_run)
    monkeypatch.setattr(runner_mod, "POLL_INTERVAL", timedelta(0))
    task = runner_mod.start_auto_update_task()
    try:
        await asyncio.wait_for(second_call.wait(), 5)
    finally:
        task.cancel()
    assert calls == 2


@pytest.fixture
def update_due(monkeypatch: pytest.MonkeyPatch) -> Callable[[datetime | None], None]:
    def set_update_due(at: datetime | None) -> None:
        monkeypatch.setattr(runner_mod, "_update_due", at)

    set_update_due(None)
    monkeypatch.setattr(runner_mod, "_app_update_due", None)
    return set_update_due


@pytest.mark.asyncio
async def test_first_check_waits_for_the_next_scheduled_time(
    agent: FakeAgent, migrated_db: sqlite3.Connection, update_due: Callable[[datetime | None], None]
) -> None:
    await runner_mod._run_if_due()
    assert agent.applied == 0
    assert runner_mod._update_due is not None and runner_mod._update_due > datetime.now(UTC)


@pytest.mark.asyncio
async def test_runs_once_when_due_after_a_long_pause(
    agent: FakeAgent, migrated_db: sqlite3.Connection, update_due: Callable[[datetime | None], None]
) -> None:
    update_due(datetime.now(UTC) - timedelta(days=7))
    await runner_mod._run_if_due()
    await runner_mod._run_if_due()
    assert agent.applied == 1
    assert runner_mod._update_due is not None and runner_mod._update_due > datetime.now(UTC)


@pytest.mark.asyncio
async def test_first_check_catches_up_a_run_missed_across_a_restart(
    agent: FakeAgent, migrated_db: sqlite3.Connection, update_due: Callable[[datetime | None], None]
) -> None:
    record_last_run(
        migrated_db, AutoUpdateLastRun(at=datetime.now(UTC) - timedelta(days=2), outcome=AutoUpdateOutcome.UP_TO_DATE)
    )
    await runner_mod._run_if_due()
    assert agent.applied == 1


@pytest.mark.asyncio
async def test_run_across_the_scheduled_time_does_not_run_again(
    migrated_db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, update_due: Callable[[datetime | None], None]
) -> None:
    clock = datetime(2026, 10, 9, 3, 58, tzinfo=UTC)

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> FakeDatetime:  # type: ignore[override]
            return cls.fromtimestamp(clock.timestamp(), UTC)

    async def slow_run() -> None:
        nonlocal clock
        clock = datetime(2026, 10, 9, 4, 3, tzinfo=UTC)

    monkeypatch.setattr(runner_mod, "datetime", FakeDatetime)
    monkeypatch.setattr(runner_mod, "run_auto_update", slow_run)
    write_auto_update_config(migrated_db, _CONFIG)
    # A catch-up for yesterday's run, starting just before today's and ending after it.
    update_due(datetime(2026, 10, 8, 4, 0, tzinfo=UTC))
    await runner_mod._run_if_due()
    assert runner_mod._update_due == datetime(2026, 10, 10, 4, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_failed_run_waits_for_the_next_scheduled_time(
    migrated_db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, update_due: Callable[[datetime | None], None]
) -> None:
    write_auto_update_config(migrated_db, _CONFIG)
    calls = 0

    async def failing_run() -> None:
        nonlocal calls
        calls += 1
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(runner_mod, "run_auto_update", failing_run)
    update_due(datetime.now(UTC) - timedelta(minutes=1))
    with pytest.raises(sqlite3.OperationalError):
        await runner_mod._run_if_due()
    assert not runner_mod.scheduled_run_in_progress()
    await runner_mod._run_if_due()
    assert calls == 1


@pytest.mark.asyncio
async def test_schedule_change_waits_for_the_new_time(
    agent: FakeAgent, migrated_db: sqlite3.Connection, update_due: Callable[[datetime | None], None]
) -> None:
    update_due(datetime.now(UTC) - timedelta(minutes=1))
    runner_mod.reschedule_auto_update(_CONFIG)
    await runner_mod._run_if_due()
    assert agent.applied == 0


@pytest.mark.asyncio
async def test_disabled_never_runs(
    agent: FakeAgent, migrated_db: sqlite3.Connection, update_due: Callable[[datetime | None], None]
) -> None:
    write_auto_update_config(migrated_db, AutoUpdateConfig(enabled=False, time=_AT_4, timezone="UTC"))
    update_due(datetime.now(UTC) - timedelta(minutes=1))
    await runner_mod._run_if_due()
    assert agent.applied == 0


def test_last_run_roundtrip(migrated_db: sqlite3.Connection) -> None:
    failed = AutoUpdateLastRun(at=_NOW, outcome=AutoUpdateOutcome.FAILED, detail="boom")
    record_last_run(migrated_db, failed)
    assert read_last_run(migrated_db) == failed
    # A later run without a detail doesn't inherit the old one.
    ok = AutoUpdateLastRun(at=_NOW, outcome=AutoUpdateOutcome.UP_TO_DATE)
    record_last_run(migrated_db, ok)
    assert read_last_run(migrated_db) == ok
