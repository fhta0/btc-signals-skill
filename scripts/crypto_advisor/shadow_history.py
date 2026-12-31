"""Private append-only V2.3 offline replay journal. Explicit virtual clock, no network/credentials."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from threading import RLock
from dataclasses import asdict
from pathlib import Path
import hashlib
import json
import os
import sqlite3

from .contracts import Kind, Market, Origin, Status, ToolEnvelope, canonical, timestamp, utc
from .evidence import EvidenceLedger, publication_gate
from .agents import _coverage, _claims_for_gate
from .shadow import ARMS, STANCES, HOUR, VERSION, ShadowPlan, hour, price, amount, simulate

_MAX_EVENTS = 3500
_MAX_PAYLOAD = 8_000_000
_MAX_JOURNAL_BYTES = 64_000_000
_ZERO = "0"*64
_SCHEMA = ("CREATE TABLE journal(seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, "
           "slot TEXT NOT NULL, recorded TEXT NOT NULL, payload TEXT NOT NULL, "
           "digest TEXT NOT NULL, UNIQUE(kind,slot))")


def _digest(*parts):
    return hashlib.sha256(canonical(parts).encode("ascii")).hexdigest()


def _ledger(payload, plan, cutoff):
    if type(payload) is not dict or set(payload) != {"run_id", "evidence"}:
        raise ValueError("Invalid archived snapshot")
    rows = payload["evidence"]
    if type(rows) is not list or len(rows) > 64:
        raise ValueError("Invalid archived evidence")
    expected_origin = Origin.FIXTURE if plan.origin == "fixture" else Origin.PUBLIC
    items = []
    for e in rows:
        item = ToolEnvelope(Kind(e["kind"]), e["instrument"], Market(e["market_type"]),
                            Origin(e["origin"]), Status(e["status"]), e["as_of_utc"], e["cutoff_utc"],
                            tuple(sorted(e["payload"].items())), tuple(e["limitations"]))
        if item.origin != expected_origin or item.instrument != plan.instrument or item.market_type.value != plan.market:
            raise ValueError("Mixed origin or market scope")
        if (plan.market == "SWAP" and item.kind == Kind.FUNDING and item.status == Status.OK
                and dict(item.values)["funding_interval_seconds"] != str(plan.funding_hours*3600)):
            raise ValueError("Funding interval differs from frozen plan")
        items.append(item)
    ledger = EvidenceLedger.seal(payload["run_id"], cutoff, expected_origin, items)
    if canonical(ledger.public_view()) != canonical(rows):
        raise ValueError("Archived evidence hash or projection mismatch")
    return ledger


def _receipt(report):
    """Persist compact summary plus digest of full deterministically derived report."""
    if report["status"] != "complete":
        raise ValueError("Cannot persist incomplete evaluation")
    details = {"fills", "funding", "equity_marks"}
    summary = {k: v for k, v in report.items() if k not in ("arms", "benchmarks", "input_digests")}
    for section in ("arms", "benchmarks"):
        summary[section] = {name: {k: v for k, v in account.items() if k not in details}
                            for name, account in report[section].items()}
    return {"status": "complete", "summary": summary, "report_digest": _digest(report)}


class ShadowHistory:
    """A single explicitly created offline experiment; never overwrite an existing DB."""
    def __init__(self, path, plan, *, clock, create=False):
        if type(plan) is not ShadowPlan or not callable(clock) or type(create) is not bool:
            raise ValueError("Explicit fixture experiment and virtual clock required")
        raw = Path(path)
        if not raw.is_absolute() or raw.suffix != ".sqlite3" or raw.is_symlink():
            raise ValueError("Explicit absolute private .sqlite3 required")
        self._path = raw.resolve()
        root = Path(__file__).resolve().parents[2]
        if (self._path.is_relative_to(root) or any((p/".git").exists() for p in self._path.parents)
                or not self._path.parent.is_dir()):
            raise ValueError("Use existing private directory outside repository")
        self._plan, self._clock = plan, clock
        self._lock = RLock()
        self._db = None
        self._identity = None
        self._closed = False
        self._cache = None
        self._pending = None
        self._version = None
        self._decision_slots = frozenset(plan.decision_slots())
        self._bar_slots = frozenset(plan.bar_slots())
        self._funding_slots = frozenset(plan.funding_slots())
        # Preflight clock before creating anything; no past plan creation.
        if create:
            at = timestamp(clock())
            if at > plan.start_utc:
                raise ValueError("Experiment plan must precede first cutoff")
            created = None
            success = False
            try:
                fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                try:
                    created = os.fstat(fd)
                finally:
                    os.close(fd)
                with self._tx() as db:
                    db.execute(_SCHEMA)
                    self._insert(db, self._row([], "plan", VERSION, at, asdict(plan)))
                success = True
            except (OSError, sqlite3.Error, ValueError):
                self.close()
                raise ValueError("Private shadow creation failed") from None
            finally:
                if created is not None and not success:
                    try:
                        if os.path.samestat(created, self._path.lstat()):
                            self._path.unlink(missing_ok=True)
                    except OSError:
                        pass
        else:
            try:
                with self._tx() as db:
                    rows, _ = self._read(db)
                    if timestamp(self._clock()) < rows[-1][3]:
                        raise ValueError("Virtual clock rollback")
            except BaseException:
                self.close()
                raise

    def close(self):
        """Release the idle connection and its file handle (especially on Windows)."""
        with self._lock:
            self._closed = True
            self._cache = self._pending = None
            if self._db is not None:
                self._db.close()
                self._db = None

    def __enter__(self):
        if self._closed:
            raise ValueError("Shadow journal closed")
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        # Best effort only; deterministic callers should use a context manager.
        if getattr(self, "_db", None) is not None:
            try:
                self.close()
            except Exception:
                pass

    @contextmanager
    def _tx(self):
        # data_version is comparable ONLY on the same connection. Serialize
        # all instance operations; no write lock remains held between calls.
        with self._lock:
            db = None
            self._pending = None
            try:
                if self._closed:
                    raise ValueError("Shadow journal closed")
                current = self._path.lstat()
                if self._path.is_symlink():
                    raise ValueError("Journal file replaced")
                if self._db is None:
                    self._db = sqlite3.connect(self._path.as_uri()+"?mode=rw", uri=True,
                                               timeout=10, check_same_thread=False)
                    self._identity = current
                    self._db.execute("PRAGMA trusted_schema=OFF")
                db = self._db
                if not os.path.samestat(self._identity, current):
                    raise ValueError("Journal file replaced")
                db.execute("BEGIN IMMEDIATE")
                if self._path.is_symlink() or not os.path.samestat(self._identity, self._path.lstat()):
                    raise ValueError("Journal file replaced")
                self._version = db.execute("PRAGMA data_version").fetchone()[0]
                yield db
                db.commit()
                # Version captured under the lock, not after commit; a competing
                # writer after commit must invalidate on the NEXT operation.
                if self._pending is not None:
                    self._cache = (self._version, *self._pending)
            except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
                self._cache = None
                if db is not None and db.in_transaction:
                    db.rollback()
                raise ValueError("Private shadow journal rejected operation") from None
            except BaseException:
                self._cache = None
                if db is not None and db.in_transaction:
                    db.rollback()
                raise
            finally:
                self._pending = None

    def _row(self, rows, kind, slot, at, value):
        if len(rows) >= _MAX_EVENTS:
            raise ValueError("Journal size limit")
        data = canonical(value)
        if len(data) > _MAX_PAYLOAD or sum(len(row[4]) for row in rows)+len(data) > _MAX_JOURNAL_BYTES:
            raise ValueError("Journal record too large")
        seq = len(rows)+1
        digest = _digest(seq, kind, slot, at, data, rows[-1][-1] if rows else _ZERO)
        return (seq, kind, slot, at, data, digest)

    @staticmethod
    def _insert(db, row):
        db.execute("INSERT INTO journal VALUES (?,?,?,?,?,?)", row)

    def _commit_record(self, db, rows, state, kind, slot, at, value, *, report=None):
        # Copy only maps, not sealed immutable/private values. Never modify
        # the validated cached prefix until the SQLite commit succeeds.
        updated = {k: v.copy() for k, v in state.items()}
        row = self._row(rows, kind, slot, at, value)
        self._apply(updated, kind, slot, at, json.loads(row[4]), row[-1], report=report)
        self._insert(db, row)
        self._pending = ((*rows, row), updated)

    def _read(self, db):
        if self._cache is not None and self._cache[0] == self._version:
            return self._cache[1], self._cache[2]
        # Other connection committed (or cache missing): revalidate the whole
        # bounded chain AND schema. Never trust only a tail hash or mtime.
        objects = db.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
        if objects != [("table", "journal", _SCHEMA)]:
            raise ValueError("Unrecognized private journal schema")
        count, size, largest = db.execute("SELECT count(*), coalesce(sum(length(payload)),0), coalesce(max(length(payload)),0) FROM journal").fetchone()
        if not 1 <= count <= _MAX_EVENTS or size > _MAX_JOURNAL_BYTES or largest > _MAX_PAYLOAD:
            raise ValueError("Journal exceeds size limit")
        rows = db.execute("SELECT seq,kind,slot,recorded,payload,digest FROM journal ORDER BY seq LIMIT ?",
                          (_MAX_EVENTS+1,)).fetchall()
        if not rows or len(rows) > _MAX_EVENTS:
            raise ValueError("Invalid journal size")
        state = {"evidence": {}, "freeze": {}, "bar": {}, "funding": {}, "evaluation": {}}
        prev, last = _ZERO, ""
        for i, (seq, kind, slot, at, data, digest) in enumerate(rows, 1):
            if (seq != i or type(data) is not str or len(data) > _MAX_PAYLOAD or
                    timestamp(at) != at or at < last or _digest(seq, kind, slot, at, data, prev) != digest):
                raise ValueError("Journal chain or chronology invalid")
            value = json.loads(data)
            if canonical(value) != data:
                raise ValueError("Noncanonical journal record")
            if i == 1:
                if kind != "plan" or slot != VERSION or data != canonical(asdict(self._plan)) or at > self._plan.start_utc:
                    raise ValueError("Plan mismatch")
            else:
                self._apply(state, kind, slot, at, value, digest)
            prev, last = digest, at
        rows = tuple(rows)
        self._cache = (self._version, rows, state)
        return rows, state

    def _apply(self, state, kind, slot, at, value, digest, *, report=None):
        plan = self._plan
        if kind not in state or slot in state[kind] or state["evaluation"]:
            raise ValueError("Duplicate, unknown or post-settlement record")
        if kind == "evidence":
            if slot not in self._decision_slots or at != slot:
                raise ValueError("Evidence receipt must equal the frozen cutoff")
            ledger = _ledger(value, plan, slot)
            eligible = _coverage(ledger) and publication_gate(ledger, _claims_for_gate(ledger)) == "research_only"
            state[kind][slot] = (value, digest, eligible)
            return
        elif kind == "freeze":
            if (slot not in state["evidence"] or not slot <= at < timestamp(utc(slot)+HOUR)
                    or type(value) is not dict or set(value) != {"evidence_digest", "stances"}):
                raise ValueError("Prediction must precede next open")
            _, evidence_hash, eligible = state["evidence"][slot]
            if value["evidence_digest"] != evidence_hash:
                raise ValueError("Prediction snapshot mismatch")
            batch = value["stances"]
            if type(batch) is not dict or set(batch) != set(ARMS) or any(type(s) is not str or s not in STANCES for s in batch.values()):
                raise ValueError("Invalid paired decisions")
            if not eligible:
                if any(s != "abstain" for s in batch.values()):
                    raise ValueError("Data gate requires abstention in all arms")
        elif kind == "bar":
            if (slot not in self._bar_slots or at < timestamp(utc(slot)+HOUR)
                    or type(value) is not dict or set(value) != {"open", "close"}
                    or any(price(v) != v for v in value.values())):
                raise ValueError("Only confirmed bars may be archived")
        elif kind == "funding":
            if (slot not in self._funding_slots or at < slot or type(value) is not dict
                    or set(value) != {"mark", "rate"} or price(value["mark"]) != value["mark"]
                    or amount(value["rate"], low="-1", high="1") != value["rate"]):
                raise ValueError("Invalid funding settlement")
        elif kind == "evaluation":
            expected = _receipt(self._evaluate(state) if report is None else report)
            if slot != VERSION or canonical(value) != canonical(expected):
                raise ValueError("Settlement must match immutable common inputs")
        state[kind][slot] = (value, digest)

    def _append(self, kind, slot, value):
        with self._tx() as db:
            rows, state = self._read(db)
            at = timestamp(self._clock())
            if at < rows[-1][3]:
                raise ValueError("Virtual clock rollback")
            self._commit_record(db, rows, state, kind, slot, at, value)

    def archive_evidence(self, ledger):
        expected_origin = Origin.FIXTURE if self._plan.origin == "fixture" else Origin.PUBLIC
        if type(ledger) is not EvidenceLedger or ledger.origin != expected_origin:
            raise ValueError("Only sealed evidence of the plan origin")
        ledger.__post_init__()
        self._append("evidence", ledger.cutoff_utc, {"run_id": ledger.run_id,
                                                   "evidence": list(ledger.public_view())})

    def snapshot(self, cutoff):
        """Read only the one archived evidence snapshot; never expose outcomes."""
        cutoff = hour(cutoff)
        with self._tx() as db:
            rows, state = self._read(db)
            if timestamp(self._clock()) < rows[-1][3] or cutoff not in state["evidence"]:
                raise ValueError("Unavailable snapshot or clock rollback")
            return _ledger(state["evidence"][cutoff][0], self._plan, cutoff)

    def freeze(self, cutoff, stances):
        cutoff = hour(cutoff)
        if type(stances) is not dict or set(stances) != set(ARMS) or any(type(s) is not str or s not in STANCES for s in stances.values()):
            raise ValueError("Invalid paired decisions")
        stances = dict(stances)
        with self._tx() as db:
            rows, state = self._read(db)
            at = timestamp(self._clock())
            if at < rows[-1][3] or cutoff not in state["evidence"]:
                raise ValueError("No prior snapshot or clock rollback")
            value = {"evidence_digest": state["evidence"][cutoff][1], "stances": stances}
            self._commit_record(db, rows, state, "freeze", cutoff, at, value)

    def decision_record(self, cutoff):
        """Auditable prior frozen decision and receipt identity, without outcomes."""
        cutoff = hour(cutoff)
        with self._tx() as db:
            rows, state = self._read(db)
            if timestamp(self._clock()) < rows[-1][3] or cutoff not in state["freeze"]:
                raise ValueError("Unavailable decision or clock rollback")
            value, digest = state["freeze"][cutoff]
            at = next(r[3] for r in rows if r[1:3] == ("freeze", cutoff))
            return {"cutoff_utc": cutoff, "frozen_at_utc": at, "digest": digest, **deepcopy(value)}

    def archive_bar(self, opened_at, *, open_price, close_price):
        self._append("bar", hour(opened_at), {"open": price(open_price), "close": price(close_price)})

    def archive_funding(self, settled_at, *, rate, mark):
        self._append("funding", hour(settled_at), {"rate": amount(rate, low="-1", high="1"), "mark": price(mark)})

    def _evaluate(self, state):
        report = simulate(self._plan, {t: v[0]["stances"] for t,v in state["freeze"].items()},
                          {t:v[0] for t,v in state["bar"].items()},
                          {t:v[0] for t,v in state["funding"].items()})
        report["input_digests"] = {kind: {t:v[1] for t,v in sorted(state[kind].items())}
                                   for kind in ("evidence", "freeze", "bar", "funding")}
        return report

    def settle(self):
        """No prediction backfill; incomplete common grid returns no metrics or persisted evaluation."""
        with self._tx() as db:
            rows, state = self._read(db)
            at = timestamp(self._clock())
            if at < rows[-1][3]:
                raise ValueError("Virtual clock rollback")
            result = self._evaluate(state)
            if state["evaluation"]:
                if canonical(state["evaluation"][VERSION][0]) != canonical(_receipt(result)):
                    raise ValueError("Settlement digest mismatch")
            elif result["status"] == "complete":
                self._commit_record(db, rows, state, "evaluation", VERSION, at, _receipt(result), report=result)
            return result

    def inventory(self):
        """Only counts and hashes; no raw private/account data."""
        with self._tx() as db:
            rows, state = self._read(db)
            if timestamp(self._clock()) < rows[-1][3]:
                raise ValueError("Virtual clock rollback")
            return {"records": len(rows), "last_digest": rows[-1][-1],
                    **{kind: len(values) for kind,values in state.items()}}
