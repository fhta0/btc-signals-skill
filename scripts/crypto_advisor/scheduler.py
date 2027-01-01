"""V2.5a: private, durable, offline-only hourly task execution.

A single-host SQLite queue, not a live research or external delivery service.
"""
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import sys
import time

VERSION = "2.5a.1"
HOUR = 3600
WINDOW = 300
MAX_TIME = 253402300799  # last representable UTC second (year 9999)
CONFIG_NAME = "scheduler.private.json"
DB_NAME = "scheduler.sqlite3"
_TASK = "offline_fixture"
_MAX_ROWS = 24 * 31 + 2
_MAX_BYTES = 16 * 1024 * 1024
_ERROR = "Private scheduler rejected operation"


@dataclass(frozen=True, slots=True)
class Config:
    max_attempts: int = 3
    lease_seconds: int = 30
    retry_seconds: int = 10
    retention_days: int = 7
    allow_paid_model: bool = False
    allow_account: bool = False
    allow_email: bool = False
    allow_trading: bool = False

    def __post_init__(self):
        for name, low, high in (
            ("max_attempts", 1, 5), ("lease_seconds", 1, 120),
            ("retry_seconds", 1, 60), ("retention_days", 1, 31),
        ):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError("Invalid scheduler configuration")
        if any(getattr(self, name) is not False for name in (
                "allow_paid_model", "allow_account", "allow_email", "allow_trading")):
            raise ValueError("External operations prohibited")


def _plain(path, directory=False):
    info = path.lstat()
    if (not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            or getattr(info, "st_file_attributes", 0) & 0x400):
        raise ValueError("Private path must not be a link or special file")
    return info


def _private(path, directory=False):
    info = _plain(path, directory)
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("Owner-only private directory and files required")
    if not directory and info.st_nlink != 1:
        raise ValueError("Private hard links prohibited")
    return info


def _windows_drive(path):
    """Only a normal DOS drive on a fixed local volume; no device or UNC paths."""
    drive = path.drive
    if (len(drive) != 2 or drive[0] not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
            or drive[1] != ":" or path.root != "\\"):
        raise ValueError("Standard local Windows drive required")
    # Alternate data streams, ambiguous trailing characters and DOS device names
    # are not valid private path components.
    if any(":" in part or part.endswith((" ", ".")) or Path(part).is_reserved()
           for part in path.parts[1:]):
        raise ValueError("Standard local Windows drive required")
    import ctypes
    get_drive_type = ctypes.windll.kernel32.GetDriveTypeW
    get_drive_type.argtypes = [ctypes.c_wchar_p]
    get_drive_type.restype = ctypes.c_uint
    if get_drive_type(path.anchor) != 3:  # DRIVE_FIXED, not mapped network drives
        raise ValueError("Fixed local Windows volume required")


def _protected_roots():
    """Source checkout/archive, installed package root, or flat --target layout."""
    module = Path(__file__).resolve()
    package = module.parent
    container = package.parent
    if package.name == "crypto_advisor" and container.name == "scripts":
        candidates = (container.parent, package)
    elif container.name in ("site-packages", "dist-packages"):
        candidates = (container, Path(sys.prefix).resolve(), package)
    else:
        candidates = (container, package)
    # A shallow/flat install must never protect an entire filesystem/drive.
    return tuple(root for root in dict.fromkeys(candidates) if root != root.parent)


def _check_ancestors(path):
    for parent in (path, *path.parents):
        _plain(parent, True)
        try:
            (parent / ".git").lstat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError("Private directory must be outside Git checkout")


def _directory(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Explicit absolute private directory required")
    if os.name == "nt":
        _windows_drive(path)  # reject namespaces before touching the filesystem
    _check_ancestors(path)
    resolved = path.resolve(strict=True)
    if os.name == "nt":
        _windows_drive(resolved)
    # SUBST or other aliases can resolve below a different checkout root.
    _check_ancestors(resolved)
    if any(resolved.is_relative_to(root) for root in _protected_roots()):
        raise ValueError("Private directory must be outside source tree or installation")
    _private(path, True)
    return resolved


# Deployment hour files are never permitted in a state-store directory,
# including dangling file entries. Shared here to avoid private-module imports.
_HOUR_FILES=("deployment.private.json","capture.private.json","trust.private.json","hour.private.json")
_STATE_DBS=("scheduler.sqlite3","account-research.sqlite3","research.sqlite3",
            "persistent-research.sqlite3","certification-evidence.sqlite3","shadow-checkpoint.sqlite3")


def _reject_entries(directory,names):
    for name in names:
        try: (directory/name).lstat()
        except FileNotFoundError: continue
        raise ValueError(_ERROR)


def _reject_hour_files(directory):
    _reject_entries(directory,_HOUR_FILES)


def _reject_state_files(directory):
    _reject_entries(directory,(db+suffix for db in _STATE_DBS for suffix in ("","-journal","-wal","-shm")))


def _unique_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("Duplicate configuration field")
        out[key] = value
    return out


def load_config(directory):
    """Read only the fixed local config file; never consult environment secrets."""
    try:
        path = _directory(directory) / CONFIG_NAME
        expected = _private(path)
        with path.open("rb") as stream:
            if not os.path.samestat(expected, os.fstat(stream.fileno())):
                raise ValueError(_ERROR)
            raw = stream.read(8193)
        if len(raw) > 8192:
            raise ValueError(_ERROR)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
        if type(data) is not dict or set(data) - set(asdict(Config())):
            raise ValueError(_ERROR)
        return Config(**data)
    except (ValueError, TypeError, RecursionError, OSError):
        raise ValueError("Invalid private scheduler configuration") from None


_SCHEMA = (
    """CREATE TABLE meta (id INTEGER PRIMARY KEY CHECK(id=1), version TEXT NOT NULL,
        config TEXT NOT NULL, last_clock INTEGER NOT NULL CHECK(last_clock>=0)) STRICT""",
    """CREATE TABLE jobs (slot INTEGER PRIMARY KEY CHECK(slot>=0 AND slot%3600=0),
        status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed','expired')),
        attempts INTEGER NOT NULL CHECK(attempts BETWEEN 0 AND 5),
        ready INTEGER NOT NULL CHECK(ready>=slot AND ready<slot+300),
        lease INTEGER, token TEXT, ended INTEGER, result INTEGER,
        CHECK((status='running' AND lease IS NOT NULL AND lease>ready AND lease<=slot+300
               AND token IS NOT NULL AND length(token)=32 AND ended IS NULL AND result IS NULL)
          OR (status='queued' AND lease IS NULL AND token IS NULL AND ended IS NULL AND result IS NULL)
          OR (status IN ('succeeded','failed','expired') AND lease IS NULL AND token IS NULL
              AND ended IS NOT NULL AND ended>=slot AND
              ((status='succeeded' AND ended<slot+300 AND result=1 AND result IS NOT NULL)
              OR (status!='succeeded' AND result IS NULL))))) STRICT""",
    """CREATE TABLE events (id INTEGER PRIMARY KEY, slot INTEGER NOT NULL REFERENCES jobs(slot) ON DELETE CASCADE,
        at INTEGER NOT NULL CHECK(at>=slot), attempt INTEGER NOT NULL CHECK(attempt BETWEEN 0 AND 5),
        event TEXT NOT NULL CHECK(event IN ('scheduled','claimed','retry','lease_lost','succeeded','failed','expired'))) STRICT""",
)
_EXPECTED = {name: sql for name, sql in zip(("meta", "jobs", "events"), _SCHEMA)}


@dataclass(frozen=True, slots=True)
class Claim:
    slot: int
    attempt: int
    token: str = field(repr=False)


class Scheduler:
    """Fixed task queue. Default clock is host UTC; injected clocks are fixture-only."""
    _db_name = DB_NAME
    _version = VERSION
    _task = _TASK
    _schema = _SCHEMA
    _expected = _EXPECTED

    def __init__(self, directory, *, create=False, clock=None):
        # Public Python entry point must not expose native OSError.filename.
        try:
            self._initialize(directory, create=create, clock=clock)
        except FileExistsError:
            raise FileExistsError(_ERROR) from None
        except OSError:
            raise ValueError(_ERROR) from None

    def _initialize(self, directory, *, create, clock):
        if type(create) is not bool or (clock is not None and not callable(clock)):
            raise ValueError(_ERROR)
        self.directory = _directory(directory)
        _reject_hour_files(self.directory)
        self._dir_identity = _private(self.directory, True)
        self.config = load_config(self.directory)
        self._validate_config()
        self._config_json = json.dumps(asdict(self.config), sort_keys=True, separators=(",", ":"))
        self._clock = clock if clock is not None else lambda: int(time.time())
        self.path = self.directory / self._db_name
        if create:
            # Windows O_EXCL alone can follow a dangling file symlink; explicitly
            # reject every existing directory entry (including reparse points).
            self._now()
            try:
                _plain(self.path)
            except FileNotFoundError:
                pass
            else:
                raise FileExistsError(_ERROR)
            for suffix in ("-journal", "-wal", "-shm"):
                sidecar = Path(str(self.path) + suffix)
                try:
                    sidecar.lstat()
                except FileNotFoundError:
                    pass
                else:
                    raise ValueError(_ERROR)
            _reject_hour_files(self.directory)
            if not os.path.samestat(self._dir_identity, _private(_directory(self.directory), True)):
                raise ValueError(_ERROR)
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.path, flags, 0o600)
            try:
                self._identity = os.fstat(fd)
            finally:
                os.close(fd)
            try:
                with self._tx(initialize=True) as (db, now):
                    for sql in self._schema:
                        db.execute(sql)
                    db.execute("INSERT INTO meta VALUES (1,?,?,?)", (self._version, self._config_json, now))
                    self._initialize_extra(db)
            except BaseException:
                try:
                    if os.path.samestat(self._identity, _private(self.path)):
                        self.path.unlink()
                except (ValueError, OSError):
                    pass
                raise
        else:
            self._identity = _private(self.path)
            self._open_existing()

    def _validate_config(self):
        """Optional stricter bounds for versioned extensions."""

    def _open_existing(self):
        with self._tx():
            pass

    def _initialize_extra(self, db):
        """Versioned internal extension point; no caller-supplied task or IO."""

    def _paths(self):
        _reject_hour_files(self.directory)
        if not os.path.samestat(self._dir_identity, _private(_directory(self.directory), True)):
            raise ValueError(_ERROR)
        info = _private(self.path)
        if info.st_size > _MAX_BYTES or not os.path.samestat(self._identity, info):
            raise ValueError(_ERROR)
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(self.path) + suffix)
            try:
                info = _private(sidecar)
            except FileNotFoundError:
                # Another committed writer may remove the rollback journal.
                continue
            if suffix != "-journal" or info.st_size > _MAX_BYTES:
                raise ValueError(_ERROR)

    def _now(self):
        now = self._clock()
        if type(now) is not int or not 0 <= now <= MAX_TIME - HOUR:
            raise ValueError("Invalid scheduler clock")
        return now

    @contextmanager
    def _tx(self, initialize=False, *, include_validation=False):
        try:
            self._paths()
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=10)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA secure_delete=ON")
                if db.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                    raise ValueError(_ERROR)
                page_size, = db.execute("PRAGMA page_size").fetchone()
                db.execute(f"PRAGMA max_page_count={_MAX_BYTES // page_size}")
                db.execute("BEGIN IMMEDIATE")
                try:
                    self._paths()
                    now = self._now()  # capture after obtaining write lock
                    validation = None
                    if not initialize:
                        validation = self._validate(db, now)
                        db.execute("UPDATE meta SET last_clock=? WHERE id=1", (now,))
                    yield (db, now, validation) if include_validation else (db, now)
                    self._paths()
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
        except (sqlite3.Error, OSError):
            raise ValueError(_ERROR) from None

    def _validate(self, db, now):
        schema = db.execute("SELECT name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT ?", (len(self._expected) + 1,)).fetchall()
        if len(schema) != len(self._expected) or dict(schema) != self._expected:
            raise ValueError(_ERROR)
        meta = db.execute("SELECT id,version,config,last_clock FROM meta LIMIT 2").fetchall()
        if len(meta) != 1 or meta[0][:3] != (1, self._version, self._config_json) or not 0 <= meta[0][3] <= now:
            raise ValueError("Scheduler scope, configuration or clock mismatch")
        if (db.execute("SELECT count(*) FROM jobs").fetchone()[0] > _MAX_ROWS or
                db.execute("SELECT count(*) FROM events").fetchone()[0] > _MAX_ROWS * 16 or
                db.execute("PRAGMA foreign_key_check").fetchone() is not None or
                db.execute("SELECT 1 FROM jobs WHERE slot>? OR attempts>? OR ended>? "
                           "OR (status='running' AND (attempts=0 OR lease>?)) "
                           "OR (status='succeeded' AND attempts=0) LIMIT 1",
                           (now, self.config.max_attempts, now, now + self.config.lease_seconds)).fetchone()
                or db.execute("SELECT 1 FROM events WHERE at>? OR attempt>? LIMIT 1",
                              (now, self.config.max_attempts)).fetchone()):
            raise ValueError(_ERROR)

    @staticmethod
    def _event(db, slot, now, attempt, event):
        db.execute("INSERT INTO events(slot,at,attempt,event) VALUES (?,?,?,?)", (slot, now, attempt, event))

    def _finish(self, db, slot, now, attempt, status):
        db.execute("UPDATE jobs SET status=?,lease=NULL,token=NULL,ended=?,result=? WHERE slot=?",
                   (status, now, 1 if status == "succeeded" else None, slot))
        self._event(db, slot, now, attempt, status)

    def _retry(self, db, slot, now, attempt):
        ready = now + self.config.retry_seconds * 2 ** (attempt - 1)
        if attempt >= self.config.max_attempts or ready >= slot + WINDOW:
            self._finish(db, slot, now, attempt, "failed")
        else:
            db.execute("UPDATE jobs SET status='queued',ready=?,lease=NULL,token=NULL WHERE slot=?", (ready, slot))
            self._event(db, slot, now, attempt, "retry")

    def _maintain(self, db, now):
        for slot, attempt in db.execute("SELECT slot,attempts FROM jobs WHERE status IN ('queued','running') AND slot+300<=?", (now,)).fetchall():
            self._finish(db, slot, now, attempt, "expired")
        for slot, attempt in db.execute("SELECT slot,attempts FROM jobs WHERE status='running' AND lease<=?", (now,)).fetchall():
            self._event(db, slot, now, attempt, "lease_lost")
            self._retry(db, slot, now, attempt)
        db.execute("DELETE FROM jobs WHERE ended IS NOT NULL AND ended<=?", (now - self.config.retention_days * 86400,))

    def tick(self):
        """Schedule only current UTC hour in first five minutes; never backfill."""
        with self._tx() as (db, now):
            self._maintain(db, now)
            slot = now // HOUR * HOUR
            if now >= slot + WINDOW:
                return False
            cursor = db.execute("INSERT INTO jobs VALUES (?,'queued',0,?,NULL,NULL,NULL,NULL) ON CONFLICT(slot) DO NOTHING", (slot, now))
            if cursor.rowcount:
                self._event(db, slot, now, 0, "scheduled")
            return bool(cursor.rowcount)

    def claim(self):
        with self._tx() as (db, now):
            self._maintain(db, now)
            return self._claim_ready(db, now)

    def _claim_ready(self, db, now):
        row = db.execute("SELECT slot,attempts FROM jobs WHERE status='queued' AND ready<=? ORDER BY slot LIMIT 1", (now,)).fetchone()
        if row is None:
            return None
        slot, previous = row
        attempt = previous + 1
        token = secrets.token_hex(16)
        db.execute("UPDATE jobs SET status='running',attempts=?,lease=?,token=? WHERE slot=?",
                   (attempt, min(now + self.config.lease_seconds, slot + WINDOW), token, slot))
        self._event(db, slot, now, attempt, "claimed")
        return Claim(slot, attempt, token)

    def complete(self, claim, *, succeeded):
        """Fence stale workers; a success means only the fixed local fixture passed."""
        if type(claim) is not Claim or type(succeeded) is not bool:
            raise ValueError(_ERROR)
        with self._tx() as (db, now):
            self._maintain(db, now)
            row = db.execute("SELECT attempts,token FROM jobs WHERE slot=? AND status='running'", (claim.slot,)).fetchone()
            if row != (claim.attempt, claim.token):
                return False
            if succeeded:
                self._finish(db, claim.slot, now, claim.attempt, "succeeded")
            else:
                self._retry(db, claim.slot, now, claim.attempt)
            return True

    def status(self):
        """Return only bounded, fixed-schema aggregate data; never tokens or paths."""
        with self._tx() as (db, now):
            self._maintain(db, now)
            counts = dict(db.execute("SELECT status,count(*) FROM jobs GROUP BY status"))
            return {"version": self._version, "task": self._task, "mode": "offline_fixture",
                    "jobs": {k: counts.get(k, 0) for k in ("queued", "running", "succeeded", "failed", "expired")},
                    "events": db.execute("SELECT count(*) FROM events").fetchone()[0]}

    def run_once(self):
        """No configurable commands, arbitrary callbacks, Internet, or credentials."""
        self.tick()
        claim = self.claim()
        if claim is not None:
            try:
                # Fixed multi-agent fixture; no investment result or live adapter.
                passed = _fixture_task()
            except Exception:
                passed = False  # never persist exception text
            self.complete(claim, succeeded=passed is True)
        return self.status()


def _fixture_task():
    from .agents import RunPolicy, run_agents
    from .research_demo import demo_ledger
    report = run_agents(demo_ledger(), mode="team", policy=RunPolicy())
    return (report["origin"] == "fixture" and report["model_version"] == "fixture-agent-v1"
            and report["external_model_calls"] == 0 and report["reserved_cost_usd"] == "0"
            and report["risk_increase_authorized"] is False
            and len(report["stages"]) == 4
            and all(stage["status"] == "validated" for stage in report["stages"]))
