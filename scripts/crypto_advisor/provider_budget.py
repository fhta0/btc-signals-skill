"""Private, transactional UTC day/month reservation ledger. No credentials or research data."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from pathlib import Path
import os
import hashlib
import json
import re
import sqlite3
import uuid

SCALE = 10 ** 24
MAX_UNITS = 10 ** 30
_VERSION = "budget-1"


def request_fingerprint(request, model):
    values = [model, request.stage.value, request.payload_json, request.schema_json,
              request.prompt_version, request.max_input_tokens, request.max_output_tokens]
    return hashlib.sha256(json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _units(value: Decimal, *, positive=False) -> int:
    if type(value) is not Decimal or not value.is_finite() or value < 0:
        raise ValueError("Invalid budget amount")
    if value.is_zero():
        if positive:
            raise ValueError("Positive amount required")
        return 0
    if value > Decimal(1000000) or value.as_tuple().exponent < -24:
        raise ValueError("Budget amount out of range")
    with localcontext() as ctx:
        ctx.prec = 80
        scaled = value * SCALE
        if scaled != scaled.to_integral_value():
            raise ValueError("Noncanonical budget amount")
        return int(scaled)


def _read_units(value) -> int:
    if type(value) is not str or not re.fullmatch(r"0|[1-9][0-9]{0,30}", value):
        raise ValueError("Invalid persisted amount")
    result = int(value)
    if result > MAX_UNITS:
        raise ValueError("Invalid persisted amount")
    return result


def _decimal(value: int) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 80
        return Decimal(value) / SCALE


def _now():
    return datetime.now(timezone.utc)


class PersistentBudget:
    """Explicit private SQLite file; fixed caps, exact amounts, reservations survive restart.

    UTC charging windows are determined at reservation time. Unknown consumption
    remains fully reserved. No automatic expiration or resetting the database.
    """
    def __init__(self, path: Path, *, daily_limit: Decimal, monthly_limit: Decimal,
                 create: bool = False, clock=_now):
        if type(create) is not bool or not callable(clock):
            raise ValueError("Invalid budget configuration")
        self._daily = _units(daily_limit, positive=True)
        self._monthly = _units(monthly_limit, positive=True)
        if self._daily > self._monthly:
            raise ValueError("Daily limit exceeds monthly limit")
        target = Path(path)
        if not target.is_absolute() or target.suffix != ".sqlite3" or target.is_symlink():
            raise ValueError("Explicit absolute private .sqlite3 path required")
        self._path = target.resolve()
        # Never write runtime state into a source checkout or installed package.
        root = Path(__file__).resolve().parents[2]
        if self._path.is_relative_to(root) or any((p / ".git").exists() for p in self._path.parents):
            raise ValueError("Budget database must be outside the repository")
        if not self._path.parent.is_dir():
            raise ValueError("Private directory must already exist")
        self._clock = clock
        if create:
            created = None
            success = False
            try:
                first_day = self._day()  # validate the clock before creating anything
                fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                try:
                    created = os.fstat(fd)
                finally:
                    os.close(fd)
                with self._transaction(validate=False) as db:
                    db.execute("CREATE TABLE configuration (version TEXT, daily TEXT, monthly TEXT, highwater TEXT)")
                    db.execute("CREATE TABLE reservations (id TEXT PRIMARY KEY, day TEXT NOT NULL, "
                               "amount TEXT NOT NULL, charged TEXT NOT NULL, state TEXT NOT NULL, binding TEXT)")
                    db.execute("CREATE INDEX reservation_day ON reservations(day)")
                    day = self._day()
                    if day < first_day:
                        raise ValueError("Budget clock rollback")
                    db.execute("INSERT INTO configuration VALUES (?, ?, ?, ?)",
                               (_VERSION, str(self._daily), str(self._monthly), day))
                success = True
            except (OSError, sqlite3.Error, ValueError):
                raise ValueError("Private budget initialization failed") from None
            finally:
                # Never delete an existing file or a replacement. The private
                # directory is owner controlled; verify the created file identity.
                if created is not None and not success:
                    try:
                        current = self._path.lstat()
                        if os.path.samestat(created, current):
                            self._path.unlink(missing_ok=True)
                    except OSError:
                        pass  # fail closed, manual cleanup if filesystem refuses
        else:
            with self._transaction():
                pass

    @property
    def limit(self):
        return _decimal(min(self._daily, self._monthly))

    def _day(self):
        observed = self._clock()
        if not isinstance(observed, datetime) or observed.utcoffset() != timezone.utc.utcoffset(None):
            raise ValueError("UTC budget clock required")
        return observed.date().isoformat()

    @contextmanager
    def _transaction(self, validate=True):
        db = None
        try:
            db = sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True, timeout=1)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE")
            if validate:
                config = db.execute("SELECT version,daily,monthly,highwater FROM configuration").fetchall()
                if len(config) != 1 or config[0][:3] != (_VERSION, str(self._daily), str(self._monthly)):
                    raise ValueError("Budget configuration mismatch")
                today = self._day()
                high = config[0][3]
                if type(high) is not str or datetime.fromisoformat(high).date().isoformat() != high or today < high:
                    raise ValueError("Budget clock rollback or corrupted state")
                db.execute("UPDATE configuration SET highwater=?", (today,))
            yield db
            db.commit()
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
            if db is not None:
                db.rollback()
            raise ValueError("Private budget unavailable") from None
        finally:
            if db is not None:
                db.close()

    def _totals(self, db, today):
        daily = monthly = 0
        for day, amount, charged, state in db.execute(
                "SELECT day,amount,charged,state FROM reservations WHERE day>=? AND day<=?",
                (today[:7] + "-01", today)):
            if datetime.fromisoformat(day).date().isoformat() != day:
                raise ValueError("Corrupted date")
            a, c = _read_units(amount), _read_units(charged)
            if not a or c > a or state not in ("reserved", "claimed", "settled") or (state != "settled" and c != a):
                raise ValueError("Corrupted reservation")
            monthly += c
            if day == today:
                daily += c
        return daily, monthly

    def usage(self):
        with self._transaction() as db:
            daily, monthly = self._totals(db, db.execute("SELECT highwater FROM configuration").fetchone()[0])
            return {"daily": _decimal(daily), "monthly": _decimal(monthly)}

    @property
    def used(self):
        return self.usage()["daily"]

    def _reserve(self, amount, binding=None):
        if binding is not None and (type(binding) is not str or not re.fullmatch(r"[a-f0-9]{64}", binding)):
            raise ValueError("Invalid reservation binding")
        units = _units(amount, positive=True)
        with self._transaction() as db:
            day = db.execute("SELECT highwater FROM configuration").fetchone()[0]
            daily, monthly = self._totals(db, day)
            if daily + units > self._daily or monthly + units > self._monthly:
                return None
            ticket = uuid.uuid4().hex
            db.execute("INSERT INTO reservations VALUES (?, ?, ?, ?, 'reserved', ?)",
                       (ticket, day, str(units), str(units), binding))
            return ticket

    def claim(self, ticket, amount, binding):
        """Atomically consume a one-time authorization before the network boundary."""
        if type(ticket) is not str or not re.fullmatch(r"[a-f0-9]{32}", ticket):
            raise ValueError("Missing reservation")
        units = _units(amount, positive=True)
        with self._transaction() as db:
            row = db.execute("SELECT day,amount,charged,state,binding FROM reservations WHERE id=?", (ticket,)).fetchone()
            if not binding or row != (db.execute("SELECT highwater FROM configuration").fetchone()[0], str(units), str(units), "reserved", binding):
                raise ValueError("Invalid or already claimed reservation")
            db.execute("UPDATE reservations SET state='claimed' WHERE id=?", (ticket,))

    def _settle(self, ticket, reserved, actual):
        units, charged = _units(reserved, positive=True), _units(actual)
        if charged > units:
            raise ValueError("Usage exceeds reservation")
        with self._transaction() as db:
            row = db.execute("SELECT amount,charged,state FROM reservations WHERE id=?", (ticket,)).fetchone()
            if row is None or row[:2] != (str(units), str(units)) or row[2] not in ("reserved", "claimed"):
                raise ValueError("Invalid settlement")
            db.execute("UPDATE reservations SET charged=?,state='settled' WHERE id=?", (str(charged), ticket))
