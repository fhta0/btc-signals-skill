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

# Standalone checkout test; do not rely on another test module or editable install.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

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


# PR #8 review regressions: explicit filesystem, store, and CLI boundaries.
def _symlink(link, target, *, directory=False):
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows runner does not grant symbolic-link privilege")
        raise


@pytest.mark.parametrize("target", ["config", "database"])
def test_cross_platform_hardlink(tmp_path, target):
    directory = config(tmp_path / "private")
    if target == "config":
        os.link(directory / CONFIG_NAME, tmp_path / "config-copy")
        with pytest.raises(ValueError):
            Scheduler(directory, create=True)
        assert not (directory / DB_NAME).exists()
    else:
        store = Scheduler(directory, create=True, clock=lambda: BASE)
        os.link(directory / DB_NAME, tmp_path / "database-copy")
        with pytest.raises(ValueError):
            store.tick()


@pytest.mark.skipif(os.name != "nt", reason="Windows reparse point")
@pytest.mark.parametrize("nested", [False, True])
def test_windows_junction(tmp_path, nested):
    import _winapi
    destination = tmp_path / "destination"
    destination.mkdir()
    real = config(destination / "private" if nested else destination)
    link = tmp_path / "junction"
    _winapi.CreateJunction(str(destination), str(link))
    try:
        private = link / "private" if nested else link
        with pytest.raises(ValueError):
            Scheduler(private, create=True)
        assert not (real / DB_NAME).exists()
    finally:
        link.rmdir()


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_create_rejects_existing_sidecar(tmp_path, suffix):
    directory = config(tmp_path / "private")
    sidecar = directory / (DB_NAME + suffix)
    sidecar.write_bytes(b"existing")
    with pytest.raises(ValueError):
        Scheduler(directory, create=True)
    assert not (directory / DB_NAME).exists()
    assert sidecar.read_bytes() == b"existing"


@pytest.mark.parametrize("existing", [False, True])
def test_create_rejects_file_symlink_before_open(tmp_path, existing):
    directory = config(tmp_path / "private")
    target = tmp_path / "outside.sqlite3"
    if existing:
        target.write_bytes(b"unmodified")
    link = directory / DB_NAME
    _symlink(link, target)
    with pytest.raises(ValueError):
        Scheduler(directory, create=True)
    assert link.is_symlink()
    if existing:
        assert target.read_bytes() == b"unmodified"
    else:
        assert not target.exists()


def test_create_rejects_mock_reparse_before_open(tmp_path, monkeypatch):
    """Always exercise the Windows attribute branch even without symlink privilege."""
    from types import SimpleNamespace
    import stat
    directory = config(tmp_path / "private")
    path = directory / DB_NAME
    real = Path.lstat
    def fake(self, *args, **kwargs):
        if self == path:
            return SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_file_attributes=0x400)
        return real(self, *args, **kwargs)
    monkeypatch.setattr(Path, "lstat", fake)
    def reject_open(*args, **kwargs):
        pytest.fail("os.open must not be reached for a reparse point")
    monkeypatch.setattr(mod.os, "open", reject_open)
    with pytest.raises(ValueError):
        Scheduler(directory, create=True)
    assert not path.exists()


def test_existing_directory_is_not_database(tmp_path):
    directory = config(tmp_path / "private")
    (directory / DB_NAME).mkdir()
    with pytest.raises(ValueError):
        Scheduler(directory, create=True)
    assert (directory / DB_NAME).is_dir()


def test_source_archive_and_flat_install(tmp_path, monkeypatch):
    source = tmp_path / "archive"
    module = source / "scripts" / "crypto_advisor" / "scheduler.py"
    module.parent.mkdir(parents=True)
    module.touch()
    monkeypatch.setattr(mod, "__file__", str(module))
    directory = config(source / "private")
    with pytest.raises(ValueError, match="outside source tree"):
        Scheduler(directory, create=True)
    assert not (directory / DB_NAME).exists()
    target = tmp_path / "target"
    module = target / "crypto_advisor" / "scheduler.py"
    module.parent.mkdir(parents=True)
    module.touch()
    monkeypatch.setattr(mod, "__file__", str(module))
    inside = config(target / "private")
    with pytest.raises(ValueError, match="outside source tree"):
        Scheduler(inside, create=True)
    outside = config(tmp_path / "outside")
    assert Scheduler(outside, create=True, clock=lambda: BASE).run_once()["jobs"]["succeeded"] == 1


def test_shallow_install_never_protects_filesystem_root(tmp_path, monkeypatch):
    anchor = Path(tmp_path.anchor)
    for module in (anchor / "app" / "crypto_advisor" / "scheduler.py",
                   anchor / "crypto_advisor" / "scheduler.py"):
        monkeypatch.setattr(mod, "__file__", str(module))
        assert all(root != root.parent for root in mod._protected_roots())
    directory = config(tmp_path / "private")
    assert Scheduler(directory, create=True, clock=lambda: BASE).status()["events"] == 0


def test_installed_venv_root_is_protected(tmp_path, monkeypatch):
    venv = tmp_path / "venv"
    module = venv / "lib" / "site-packages" / "crypto_advisor" / "scheduler.py"
    module.parent.mkdir(parents=True)
    module.touch()
    monkeypatch.setattr(mod, "__file__", str(module))
    monkeypatch.setattr(sys, "prefix", str(venv))
    private = config(venv / "private")
    with pytest.raises(ValueError, match="outside source tree"):
        Scheduler(private, create=True)
    assert not (private / DB_NAME).exists()


def test_parent_link_and_dotdot(tmp_path):
    destination = tmp_path / "parent"
    destination.mkdir()
    real = config(destination / "private")
    link = tmp_path / "alias"
    _symlink(link, destination, directory=True)
    with pytest.raises(ValueError):
        Scheduler(link / "private", create=True)
    with pytest.raises(ValueError):
        Scheduler(real / ".." / "private", create=True)
    assert not (real / DB_NAME).exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows path namespaces")
def test_windows_source_case_and_namespaces(tmp_path, monkeypatch):
    source = tmp_path / "Archive"
    module = source / "scripts" / "crypto_advisor" / "scheduler.py"
    module.parent.mkdir(parents=True)
    module.touch()
    monkeypatch.setattr(mod, "__file__", str(module))
    private = config(source / "Private")
    with pytest.raises(ValueError):
        Scheduler(str(private).swapcase(), create=True)
    # UNC/device inputs must fail before any lstat or filesystem activity.
    def denied(*args, **kwargs):
        pytest.fail("Namespace must be rejected before filesystem access")
    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", denied)
        separator = chr(92)
        for value in (separator * 2 + "?" + separator + str(private),
                      separator * 2 + "." + separator + str(private),
                      separator * 2 + "localhost" + separator + "share" + separator + "private",
                      separator * 2 + "?" + separator + "UNC" + separator + "localhost" + separator + "share"):
            with pytest.raises(ValueError):
                Scheduler(value, create=True)
    assert not (private / DB_NAME).exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows drive type")
def test_windows_mapped_drive_rejected(tmp_path, monkeypatch):
    import ctypes
    class DriveType:
        def __call__(self, anchor):
            return 4  # DRIVE_REMOTE
    monkeypatch.setattr(ctypes.windll.kernel32, "GetDriveTypeW", DriveType())
    with pytest.raises(ValueError, match="Fixed local"):
        Scheduler(tmp_path, create=True)


def test_config_missing_and_bom_redaction(tmp_path):
    directory = tmp_path / "SYNTHETIC_PRIVATE_PATH"
    directory.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="Invalid private scheduler configuration") as err:
        load_config(directory)
    assert "SYNTHETIC_PRIVATE" not in str(err.value)
    assert err.value.__suppress_context__
    path = directory / CONFIG_NAME
    path.write_bytes(b"\xef\xbb\xbf{}")
    path.chmod(0o600)
    with pytest.raises(ValueError, match="Invalid private scheduler configuration"):
        load_config(directory)


def test_config_permission_error_redaction(tmp_path, monkeypatch):
    directory = config(tmp_path / "private")
    real = Path.lstat
    def denied(self, *args, **kwargs):
        if self == directory / CONFIG_NAME:
            raise PermissionError("SYNTHETIC_PRIVATE_PATH")
        return real(self, *args, **kwargs)
    monkeypatch.setattr(Path, "lstat", denied)
    with pytest.raises(ValueError, match="Invalid private scheduler configuration") as err:
        load_config(directory)
    assert "SYNTHETIC_PRIVATE" not in str(err.value)


@pytest.mark.parametrize("bad", [True, 1.5, -1, mod.MAX_TIME - mod.HOUR + 1])
def test_bad_clock_preflight_and_tick(tmp_path, bad, state):
    directory = config(tmp_path / "other")
    with pytest.raises(ValueError, match="Invalid scheduler clock"):
        Scheduler(directory, create=True, clock=lambda: bad)
    assert not (directory / DB_NAME).exists()
    _, clock, store = state
    clock.now = bad
    with pytest.raises(ValueError, match="Invalid scheduler clock"):
        store.tick()


def test_init_interrupt_inside_transaction_closes_handle(tmp_path):
    directory = config(tmp_path / "private")
    calls = 0
    def interrupt():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt
        return BASE
    with pytest.raises(KeyboardInterrupt):
        Scheduler(directory, create=True, clock=interrupt)
    assert calls == 2
    assert not (directory / DB_NAME).exists()
    Scheduler(directory, create=True, clock=lambda: BASE)


def test_non_delete_persistent_wal_mode(state):
    directory, _, store = state
    with closing(sqlite3.connect(directory / DB_NAME)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    assert not (directory / (DB_NAME + "-wal")).exists()
    with pytest.raises(ValueError):
        store.tick()


def test_private_directory_identity_replacement(state):
    directory, _, store = state
    old = directory.with_name("old-private")
    directory.rename(old)
    config(directory)
    replacement = directory / DB_NAME
    replacement.write_bytes(b"other data")
    replacement.chmod(0o600)
    with pytest.raises(ValueError):
        store.tick()
    assert replacement.read_bytes() == b"other data"


@pytest.mark.parametrize("kind", ["link", "oversized"])
def test_invalid_rollback_journal(state, kind):
    directory, _, store = state
    journal = directory / (DB_NAME + "-journal")
    if kind == "link":
        target = directory.parent / "external"
        target.write_bytes(b"unmodified")
        _symlink(journal, target)
    else:
        with journal.open("wb") as stream:
            stream.truncate(mod._MAX_BYTES + 1)
        journal.chmod(0o600)
    with pytest.raises(ValueError):
        store.tick()
    if kind == "link":
        assert target.read_bytes() == b"unmodified"


@pytest.mark.parametrize("case", ["too_many_jobs", "too_many_events", "attempts", "future_slot",
                                  "future_ended", "future_lease", "running_zero", "success_zero",
                                  "future_event", "event_attempts", "orphan_event"])
def test_tampered_rows_rejected(tmp_path, case, monkeypatch):
    directory = config(tmp_path / "private", max_attempts=2)
    store = Scheduler(directory, create=True, clock=lambda: BASE)
    # Inject only schema-valid but semantically impossible rows; do not bypass CHECK.
    queued = "INSERT INTO jobs VALUES (?,'queued',?, ?,NULL,NULL,NULL,NULL)"
    running = "INSERT INTO jobs VALUES (?,'running',?, ?,? ,?,NULL,NULL)"
    ended = "INSERT INTO jobs VALUES (?, ?, ?, ?, NULL,NULL,?,?)"
    with closing(sqlite3.connect(directory / DB_NAME)) as db:
        if case == "too_many_jobs":
            monkeypatch.setattr(mod, "_MAX_ROWS", 1)
            db.execute(queued, (BASE - mod.HOUR, 0, BASE - mod.HOUR))
            db.execute(queued, (BASE, 0, BASE))
        elif case == "too_many_events":
            monkeypatch.setattr(mod, "_MAX_ROWS", 1)
            db.execute(queued, (BASE, 0, BASE))
            db.executemany("INSERT INTO events(slot,at,attempt,event) VALUES (?,?,0,'scheduled')",
                           [(BASE, BASE)] * 17)
        elif case == "attempts":
            db.execute(queued, (BASE, 3, BASE))
        elif case == "future_slot":
            db.execute(queued, (BASE + mod.HOUR, 0, BASE + mod.HOUR))
        elif case == "future_ended":
            db.execute(ended, (BASE, "succeeded", 1, BASE, BASE + 1, 1))
        elif case in ("future_lease", "running_zero"):
            db.execute(running, (BASE, 0 if case == "running_zero" else 1, BASE,
                                 BASE + (31 if case == "future_lease" else 30), "a" * 32))
        elif case == "success_zero":
            db.execute(ended, (BASE, "succeeded", 0, BASE, BASE, 1))
        else:
            if case != "orphan_event":
                db.execute(queued, (BASE, 0, BASE))
            db.execute("INSERT INTO events(slot,at,attempt,event) VALUES (?,?,?,'scheduled')",
                       (BASE, BASE + (1 if case == "future_event" else 0),
                        3 if case == "event_attempts" else 0))
        db.commit()
    with pytest.raises(ValueError, match=mod._ERROR):
        store.tick()


@pytest.mark.parametrize("change", [
    {"origin": "public"}, {"model_version": "not-fixture"}, {"external_model_calls": 1},
    {"reserved_cost_usd": "1"}, {"risk_increase_authorized": True}, {"stages": []},
    {"stages": [{"status": "validated"}] * 3 + [{"status": "failed"}]},
])
def test_fixture_predicates_fail_closed(monkeypatch, state, change):
    from crypto_advisor import agents
    report = {"origin": "fixture", "model_version": "fixture-agent-v1",
              "external_model_calls": 0, "reserved_cost_usd": "0",
              "risk_increase_authorized": False, "stages": [{"status": "validated"}] * 4}
    report.update(change)
    monkeypatch.setattr(agents, "run_agents", lambda *a, **kw: report)
    assert mod._fixture_task() is False
    directory, _, store = state
    result = store.run_once()
    assert result["jobs"]["queued"] == 1 and result["jobs"]["succeeded"] == 0
    assert events(directory)[-1] == ("retry",)


def _cli_args(mode, directory):
    return [mode] if mode == "--scheduler-demo" else [mode, str(directory)]


@pytest.mark.parametrize("mode", ["--scheduler-demo", "--scheduler-init", "--scheduler-tick"])
def test_scheduler_cli_cp1252(tmp_path, monkeypatch, mode):
    import io
    from crypto_advisor.cli import main
    directory = config(tmp_path / "private")
    if mode == "--scheduler-tick":
        Scheduler(directory, create=True)
    raw = io.BytesIO()
    with io.TextIOWrapper(raw, encoding="cp1252") as out, monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", out)
        assert main(_cli_args(mode, directory)) == 0
        assert json.loads(raw.getvalue().decode("cp1252"))["mode"] == "offline_fixture"


@pytest.mark.parametrize("mode", ["--scheduler-demo", "--scheduler-init", "--scheduler-tick"])
def test_scheduler_cli_broken_pipe(tmp_path, monkeypatch, capsys, mode):
    from crypto_advisor.cli import main
    directory = config(tmp_path / "private")
    if mode == "--scheduler-tick":
        Scheduler(directory, create=True)
    class Closed:
        encoding = "cp1252"
        def write(self, _):
            raise BrokenPipeError("SYNTHETIC_PRIVATE_PATH")
        def flush(self):
            pass
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", Closed())
        assert main(_cli_args(mode, directory)) == 2
    error = capsys.readouterr().err
    assert "SYNTHETIC_PRIVATE" not in error and "Traceback" not in error


@pytest.mark.parametrize("mode", ["--scheduler-demo", "--scheduler-init", "--scheduler-tick"])
def test_scheduler_cli_runtime_error(tmp_path, monkeypatch, capsys, mode):
    from crypto_advisor.cli import main
    def fail(*args, **kw):
        raise RuntimeError("SYNTHETIC_PRIVATE_PATH")
    if mode == "--scheduler-demo":
        monkeypatch.setattr("crypto_advisor.scheduler_demo.scheduler_demo", fail)
    else:
        monkeypatch.setattr(mod, "Scheduler", fail)
    assert main(_cli_args(mode, tmp_path)) == 2
    captured = capsys.readouterr()
    assert "SYNTHETIC_PRIVATE" not in captured.out + captured.err
    assert "Traceback" not in captured.out + captured.err


def test_old_development_queue_rejected(state):
    directory, clock, _ = state
    path = directory / DB_NAME
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE meta SET version='2.5a.0'")
        db.commit()
    before = path.read_bytes()
    with pytest.raises(ValueError, match="configuration"):
        Scheduler(directory, clock=clock)
    assert path.read_bytes() == before


def test_scheduler_cli_real_closed_pipe():
    env = dict(os.environ, PYTHONPATH=str(Path(mod.__file__).resolve().parents[1]), PYTHONIOENCODING="cp1252")
    with subprocess.Popen([sys.executable, "-m", "crypto_advisor", "--scheduler-demo"],
                          env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        proc.stdout.close()
        assert proc.wait(timeout=30) == 2
        error = proc.stderr.read()
    assert b"Traceback" not in error and b"BrokenPipeError" not in error
