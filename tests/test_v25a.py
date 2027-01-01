"""Offline scheduler, privacy, durability, and fault-boundary regressions."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from crypto_advisor import scheduler as mod
from crypto_advisor.scheduler import Config, CONFIG_NAME, DB_NAME, Scheduler, load_config
from crypto_advisor.scheduler_demo import scheduler_demo

BASE = 1800000000  # exact UTC hour


class Clock:
    now = BASE

    def __call__(self):
        return self.now


def config(directory, **kw):
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / CONFIG_NAME
    path.write_text(json.dumps(kw), encoding="utf-8")
    path.chmod(0o600)
    return directory


@pytest.fixture
def state(tmp_path):
    directory = config(tmp_path / "private")
    clock = Clock()
    return directory, clock, Scheduler(directory, create=True, clock=clock)


def events(directory):
    with closing(sqlite3.connect(directory / DB_NAME)) as db:
        return db.execute("SELECT event FROM events ORDER BY id").fetchall()


@pytest.mark.parametrize("key", ["allow_paid_model", "allow_account", "allow_email", "allow_trading"])
@pytest.mark.parametrize("value", [True, 0, 1, None, "false"])
def test_flags_fail_closed(tmp_path, key, value):
    directory = config(tmp_path / "private", **{key: value})
    with pytest.raises(ValueError):
        Scheduler(directory, create=True)
    assert not (directory / DB_NAME).exists()


@pytest.mark.parametrize("settings", [{"max_attempts": True}, {"max_attempts": 6},
    {"lease_seconds": 0}, {"retry_seconds": 61}, {"retention_days": 0}, {"retention_days": 32},
    {"api_key": "NOT_A_REAL_KEY"}, {"command": "no"}, {"task": "network"}])
def test_bad_config(tmp_path, settings):
    directory = config(tmp_path / "private", **settings)
    with pytest.raises(ValueError, match="Invalid private scheduler configuration"):
        load_config(directory)


@pytest.mark.parametrize("raw", [b'{"max_attempts":1,"max_attempts":2}', b"[]", b"\xff", b" "*8193])
def test_invalid_json(tmp_path, raw):
    directory = config(tmp_path / "private")
    (directory / CONFIG_NAME).write_bytes(raw)
    with pytest.raises(ValueError):
        load_config(directory)


def test_schedule_boundary_and_no_backfill(state):
    directory, clock, store = state
    clock.now += 299
    assert store.tick()
    assert not store.tick()
    claim = store.claim()
    assert claim.slot == BASE
    clock.now += 1
    assert not store.complete(claim, succeeded=True)
    assert not store.tick()
    clock.now += 3 * 3600
    assert not store.tick()
    clock.now = BASE + 4 * 3600
    assert store.run_once()["jobs"] == {"queued": 0, "running": 0, "succeeded": 1, "failed": 0, "expired": 1}
    assert Scheduler(directory, clock=clock).run_once() == store.status()


def test_restart_dedup_and_log_scope(state):
    directory, clock, store = state
    assert store.tick()
    claim = store.claim()
    assert claim.token not in repr(claim)
    assert Scheduler(directory, clock=clock).claim() is None
    assert store.complete(claim, succeeded=True)
    assert not store.complete(claim, succeeded=True)
    assert not store.tick()
    assert events(directory) == [("scheduled",), ("claimed",), ("succeeded",)]
    rendered = json.dumps(store.status())
    assert claim.token not in rendered and str(directory) not in rendered


def test_crash_recovery_and_fencing(state):
    directory, clock, store = state
    store.tick()
    first = store.claim()
    clock.now += 30
    restarted = Scheduler(directory, clock=clock)
    assert restarted.claim() is None
    clock.now += 9
    assert restarted.claim() is None
    clock.now += 1
    second = restarted.claim()
    assert second.attempt == 2 and second.token != first.token
    assert not store.complete(first, succeeded=True)
    assert restarted.complete(second, succeeded=True)
    assert events(directory) == [(x,) for x in ("scheduled", "claimed", "lease_lost", "retry", "claimed", "succeeded")]


def test_bounded_retry_and_terminal(state):
    directory, clock, store = state
    store.tick()
    for attempt, delay in [(1, 10), (2, 20), (3, 0)]:
        claim = store.claim()
        assert claim.attempt == attempt
        assert store.complete(claim, succeeded=False)
        assert store.claim() is None
        clock.now += delay
    assert store.status()["jobs"]["failed"] == 1
    assert not store.tick()
    assert events(directory)[-1] == ("failed",)


def test_retry_cannot_cross_cutoff(state):
    _, clock, store = state
    clock.now += 295
    store.tick()
    claim = store.claim()
    assert store.complete(claim, succeeded=False)
    assert store.status()["jobs"]["failed"] == 1


def test_error_never_logged(monkeypatch, state):
    directory, _, store = state
    def fail():
        raise RuntimeError("SYNTHETIC_PRIVATE_SENTINEL")
    monkeypatch.setattr(mod, "_fixture_task", fail)
    assert store.run_once()["jobs"]["queued"] == 1
    assert b"SYNTHETIC_PRIVATE_SENTINEL" not in (directory / DB_NAME).read_bytes()


def test_retention_and_clock_rollback(tmp_path):
    directory = config(tmp_path / "private", retention_days=1)
    clock = Clock()
    store = Scheduler(directory, create=True, clock=clock)
    store.run_once()
    clock.now += 86400 - 1
    assert store.status()["jobs"]["succeeded"] == 1
    clock.now += 1
    assert store.run_once()["jobs"]["succeeded"] == 1
    assert len(events(directory)) == 3
    clock.now = BASE
    with pytest.raises(ValueError, match="clock mismatch"):
        store.tick()
    clock.now += 86400
    assert store.status()["jobs"]["succeeded"] == 1


def test_concurrent_claim_and_tick(state):
    directory, clock, _ = state
    def worker(_):
        store = Scheduler(directory, clock=clock)
        return store.tick(), store.claim()
    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(worker, range(16)))
    assert sum(tick for tick, _ in results) == 1
    assert sum(claim is not None for _, claim in results) == 1


def test_independent_processes(state):
    directory, clock, store = state
    code = ("import sys,json; from crypto_advisor.scheduler import Scheduler;"
            "s=Scheduler(sys.argv[1],clock=lambda:1800000000);"
            "print(json.dumps([s.tick(),s.claim() is not None]))")
    env = dict(os.environ, PYTHONPATH=str(Path(mod.__file__).resolve().parents[1]))
    procs = [subprocess.Popen([sys.executable, "-c", code, str(directory)], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(4)]
    try:
        results = []
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=30)
            assert proc.returncode == 0, stderr
            results.append(json.loads(stdout))
        assert sum(r[0] for r in results) == sum(r[1] for r in results) == 1
        assert store.status()["jobs"]["running"] == 1
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()


def test_config_mismatch_and_no_overwrite(state):
    directory, clock, store = state
    before = (directory / DB_NAME).read_bytes()
    with pytest.raises(FileExistsError):
        Scheduler(directory, create=True, clock=clock)
    assert (directory / DB_NAME).read_bytes() == before
    config(directory, max_attempts=5)
    with pytest.raises(ValueError, match="configuration"):
        Scheduler(directory, clock=clock)
    assert (directory / DB_NAME).read_bytes() == before


def test_wrong_database_and_unexpected_schema(tmp_path):
    directory = config(tmp_path / "private")
    path = directory / DB_NAME
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE unrelated (value TEXT)")
        db.commit()
    path.chmod(0o600)
    with pytest.raises(ValueError):
        Scheduler(directory)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM unrelated").fetchone() == (0,)


def test_replaced_database(state):
    directory, _, store = state
    path = directory / DB_NAME
    path.rename(directory / "old.sqlite3")
    path.write_bytes(b"not a database")
    path.chmod(0o600)
    with pytest.raises(ValueError):
        store.tick()
    assert path.read_bytes() == b"not a database"


def test_init_interrupt_cleanup(tmp_path, monkeypatch):
    directory = config(tmp_path / "private")
    def interrupt():
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        Scheduler(directory, create=True, clock=interrupt)
    assert not (directory / DB_NAME).exists()
    Scheduler(directory, create=True, clock=lambda: BASE)


def test_relative_and_git_path(tmp_path):
    with pytest.raises(ValueError):
        load_config("relative")
    directory = tmp_path / "checkout"
    directory.mkdir()
    (directory / ".git").mkdir()
    private = config(directory / "private")
    with pytest.raises(ValueError):
        Scheduler(private, create=True)


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode checks; Windows uses operator ACL")
def test_private_file_modes_and_symlinks(tmp_path):
    directory = config(tmp_path / "private")
    directory.chmod(0o755)
    with pytest.raises(ValueError):
        load_config(directory)
    directory.chmod(0o700)
    path = directory / CONFIG_NAME
    path.chmod(0o644)
    with pytest.raises(ValueError):
        load_config(directory)
    path.chmod(0o600)
    alias = tmp_path / "alias"
    alias.symlink_to(directory, target_is_directory=True)
    with pytest.raises(ValueError):
        load_config(alias)
    alias.unlink()
    os.link(path, tmp_path / "hardlink")
    with pytest.raises(ValueError):
        load_config(directory)


def test_sidecar_refusal(state):
    directory, _, store = state
    (directory / (DB_NAME + "-wal")).touch()
    with pytest.raises(ValueError):
        store.tick()


def test_demo_and_cli_isolation(tmp_path):
    assert scheduler_demo()["jobs"]["succeeded"] == 1
    directory = config(tmp_path / "private")
    from crypto_advisor.cli import main
    assert main(["--scheduler-init", str(directory)]) == 0
    assert main(["--scheduler-tick", str(directory)]) == 0
    assert main(["--scheduler-init", str(directory)]) != 0
    with pytest.raises(SystemExit):
        main(["--scheduler-demo", "--forward-demo"])


def test_private_cli_errors_redacted(tmp_path, capsys):
    from crypto_advisor.cli import main
    directory = config(tmp_path / "SYNTHETIC_PRIVATE_PATH", api_key="SYNTHETIC_PRIVATE_SECRET")
    assert main(["--scheduler-init", str(directory)]) != 0
    captured = capsys.readouterr()
    assert "SYNTHETIC_PRIVATE" not in captured.out + captured.err


def test_lease_expiry_terminal_without_more_attempts(tmp_path):
    directory = config(tmp_path / "private", max_attempts=1)
    clock = Clock()
    store = Scheduler(directory, create=True, clock=clock)
    store.tick()
    claim = store.claim()
    clock.now += 30
    assert store.claim() is None
    assert store.status()["jobs"]["failed"] == 1
    assert not store.complete(claim, succeeded=True)


def test_pending_expiry_and_retention_clock_gap(tmp_path):
    directory = config(tmp_path / "private", retention_days=1)
    clock = Clock()
    store = Scheduler(directory, create=True, clock=clock)
    store.tick()
    clock.now += 2 * 86400
    assert store.status()["jobs"]["expired"] == 1
    assert store.claim() is None
    assert events(directory) == [("scheduled",), ("expired",)]
    clock.now += 86400
    assert store.status()["jobs"]["expired"] == 0
    assert not events(directory)


def test_fixture_is_offline_and_fixed(monkeypatch):
    import socket
    def forbidden(*args, **kw):
        raise AssertionError("Unexpected network request")
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setenv("OKX_API_KEY", "SYNTHETIC_NOT_REAL")
    monkeypatch.setenv("OPENAI_API_KEY", "SYNTHETIC_NOT_REAL")
    assert mod._fixture_task() is True
    assert scheduler_demo()["jobs"]["succeeded"] == 1


def test_database_size_limit(state):
    directory, _, store = state
    with (directory / DB_NAME).open("r+b") as stream:
        stream.truncate(mod._MAX_BYTES + 1)
    with pytest.raises(ValueError):
        store.tick()


def test_config_and_logs_not_in_distribution():
    root = Path(mod.__file__).resolve().parents[2]
    assert CONFIG_NAME in (root / ".gitignore").read_text(encoding="utf-8")
    assert CONFIG_NAME in (root / "MANIFEST.in").read_text(encoding="utf-8")
