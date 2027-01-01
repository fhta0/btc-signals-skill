"""V2.5b fixed offline research supervisor and private append-only research ledger.

The successful job and research record commit together under the V2.5a lease
fence. No live source, credential reader, notification or external adapter.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import sqlite3

from . import scheduler as queue
from .agent_schema import validated_response
from .agents import PIPELINE, RunPolicy, run_agents
from .contracts import FRAME_SECONDS, Kind, Market, Origin, canonical, envelope
from .evidence import EvidenceLedger, publication_gate
from .portfolio_fixture import fixture_account, fixture_statement, reconcile

VERSION = "2.5b.0"
DB_NAME = "research.sqlite3"
_MIN_LEASE_SECONDS = 30
_MAX_RECORDS = 744
_MAX_RECORD_BYTES = 24_000
_MAX_HISTORY_BYTES = 10_000_000
_ZERO = "0" * 64
_ERROR = "Private research ledger rejected operation"
_EXTRA = (
    """CREATE TABLE research_meta (id INTEGER PRIMARY KEY CHECK(id=1), records INTEGER NOT NULL CHECK(records>=0),
        tail TEXT NOT NULL CHECK(length(tail)=64)) STRICT""",
    """CREATE TABLE research (slot INTEGER PRIMARY KEY CHECK(slot>=0 AND slot%3600=0),
        recorded_at INTEGER NOT NULL CHECK(recorded_at>=slot AND recorded_at<slot+300),
        attempt INTEGER NOT NULL CHECK(attempt BETWEEN 1 AND 5),
        payload TEXT NOT NULL, digest TEXT NOT NULL CHECK(length(digest)=64)) STRICT""",
)


def _reject():
    raise ValueError(_ERROR)


def _hash(value):
    return hashlib.sha256(canonical(value).encode("ascii")).hexdigest()


def fixture_ledger(slot):
    """Fresh-hour synthetic cutoff; closed 4h/1h/15m grid, no future receipt."""
    if type(slot) is not int or not queue.HOUR <= slot <= queue.MAX_TIME - queue.HOUR or slot % queue.HOUR:
        _reject()
    cut = datetime.fromtimestamp(slot, timezone.utc)
    inst, market = "BTC-USDT-SWAP", Market.SWAP
    entries = []
    for kind, seconds in FRAME_SECONDS.items():
        observed = datetime.fromtimestamp(slot // seconds * seconds, timezone.utc)
        entries.append(envelope(kind, inst, market, Origin.FIXTURE, cut, observed,
                                {"close": "100", "rsi": "50", "macd_histogram": "0"},
                                ("heuristic_not_probability",)))
    for kind, values, limits in (
        (Kind.FUNDING, {"funding_rate": "0.0001", "funding_interval_seconds": 14400}, ("funding_schedule_may_change",)),
        (Kind.OPEN_INTEREST, {"oi_contracts": "1000", "oi_base": "10", "oi_usd": "1000"}, ("no_comparable_prior_oi",)),
        (Kind.TICKER, {"last": "100", "volume_24h": "100", "volume_currency_24h": "1"}, ()),
    ):
        entries.append(envelope(kind, inst, market, Origin.FIXTURE, cut, cut, values, limits))
    return EvidenceLedger.seal(f"synthetic-hour-{slot}", cut, Origin.FIXTURE, entries)


def _verify_outputs(outputs, ledger):
    if type(outputs) is not list or len(outputs) != len(PIPELINE):
        _reject()
    for stage, output in zip(PIPELINE, outputs):
        obj, claims = validated_response(canonical(output), stage, ledger)
        if obj != output or publication_gate(ledger, claims) != "research_only":
            _reject()
        if stage == PIPELINE[-1]:
            required = {e.evidence_id for e in ledger.entries}
            if obj["stance"] != "abstain" or not required <= {c.evidence_id for c in claims}:
                _reject()
    return outputs


def _observe(slot):
    ledger = fixture_ledger(slot)
    # Account and flow data are never passed into the model runner.
    report = run_agents(ledger, mode="team", policy=RunPolicy())
    if (report["origin"] != "fixture" or report["model_version"] != "fixture-agent-v1"
            or report["run_id"] != ledger.run_id or report["cutoff_utc"] != ledger.cutoff_utc
            or report["mode"] != "team" or report["decision_status"] != "research_only"
            or report["shadow_stance"] != "abstain" or report["risk_increase_authorized"] is not False
            or type(report["external_model_calls"]) is not int or report["external_model_calls"] != 0
            or report["reserved_cost_usd"] != "0" or type(report["stages"]) is not list
            or len(report["stages"]) != len(PIPELINE)):
        _reject()
    outputs = []
    for stage, entry in zip(PIPELINE, report["stages"]):
        if entry["stage"] != stage.value or entry["status"] != "validated":
            _reject()
        outputs.append(entry["output"])
    _verify_outputs(outputs, ledger)
    return outputs


def _payload(slot, outputs, prior):
    ledger = fixture_ledger(slot)
    _verify_outputs(outputs, ledger)
    account, statement = fixture_account(slot), fixture_statement(slot)
    chain, risk = reconcile(slot, account, statement, prior)
    value = {"version": VERSION, "origin": "fixture", "slot": slot, "model": "fixture-agent-v1",
             "decision_status": "research_only", "stance": "abstain", "external_model_calls": 0,
             "risk_increase_authorized": False, "run_id": ledger.run_id, "cutoff_utc": ledger.cutoff_utc,
             "evidence": list(ledger.public_view()), "outputs": outputs,
             "account": account, "statement": statement, "portfolio": risk}
    return chain, value


class ResearchScheduler(queue.Scheduler):
    """Separate versioned DB; all queue safety and four deny flags remain inherited."""
    _db_name = DB_NAME
    _version = VERSION
    _task = "offline_persistent_research"
    _schema = queue._SCHEMA + _EXTRA
    _expected = {**queue._EXPECTED, "research_meta": _EXTRA[0], "research": _EXTRA[1]}

    def _validate_config(self):
        if self.config.lease_seconds < _MIN_LEASE_SECONDS:
            _reject()

    def _initialize_extra(self, db):
        db.execute("INSERT INTO research_meta VALUES (1,0,?)", (_ZERO,))

    def _replay(self, db, now):
        """Bounded canonical replay; hashes detect accidental corruption, not owner edits."""
        count, size = db.execute("SELECT count(*),coalesce(sum(length(payload)),0) FROM research").fetchone()
        if count > _MAX_RECORDS or size > _MAX_HISTORY_BYTES:
            _reject()
        meta = db.execute("SELECT id,records,tail FROM research_meta LIMIT 2").fetchall()
        if len(meta) != 1 or meta[0][:2] != (1, count):
            _reject()
        prior, digest, summaries = None, _ZERO, []
        try:
            for slot, recorded, attempt, raw, stored in db.execute(
                    "SELECT slot,recorded_at,attempt,payload,digest FROM research ORDER BY slot"):
                if (type(slot) is not int or type(recorded) is not int or type(attempt) is not int
                        or not slot <= recorded < slot + queue.WINDOW or recorded > now
                        or not 1 <= attempt <= self.config.max_attempts or len(raw) > _MAX_RECORD_BYTES):
                    _reject()
                data = json.loads(raw, object_pairs_hook=queue._unique_pairs)
                prior, expected = _payload(slot, data["outputs"], prior)
                if canonical(expected) != raw:
                    _reject()
                digest = _hash([digest, slot, recorded, attempt, raw])
                if digest != stored:
                    _reject()
                job = db.execute("SELECT status,attempts,ended FROM jobs WHERE slot=?", (slot,)).fetchone()
                if (job is not None and job != ("succeeded", attempt, recorded)
                        or job is None and recorded > now - self.config.retention_days * 86400):
                    _reject()
                summaries.append({"slot": slot, "recorded_at": recorded, "attempt": attempt,
                                  "digest": digest, "evidence_digest": _hash(expected["evidence"]),
                                  "run_id": expected["run_id"], "origin": "fixture", "stance": "abstain",
                                  "decision_status": expected["decision_status"],
                                  "stages": [{"stage": o["stage"], "thesis": o["thesis"],
                                              "challenge": o["challenge"]} for o in expected["outputs"]],
                                  "portfolio": expected["portfolio"]})
        except (TypeError, KeyError, RecursionError, OverflowError, ValueError):
            raise ValueError(_ERROR) from None
        if meta[0][2] != digest or db.execute(
                "SELECT 1 FROM jobs j LEFT JOIN research r USING(slot) WHERE j.status='succeeded' AND r.slot IS NULL LIMIT 1").fetchone():
            _reject()
        return prior, digest, summaries, size

    def _validate(self, db, now):
        super()._validate(db, now)
        return self._replay(db, now)

    def _open_existing(self):
        # Opening an archive must not advance its recorded clock or obtain a write lock.
        with self._read_snapshot():
            pass

    @contextmanager
    def _read_snapshot(self):
        """Validate one consistent read-only snapshot at its stored time watermark."""
        try:
            self._paths()
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA query_only=ON")
                if db.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                    _reject()
                db.execute("BEGIN")
                self._paths()
                row = db.execute("SELECT last_clock FROM meta WHERE id=1").fetchone()
                if row is None or type(row[0]) is not int or not 0 <= row[0] <= queue.MAX_TIME - queue.HOUR:
                    _reject()
                now = row[0]
                replay = self._validate(db, now)
                yield db, now, replay
                self._paths()
        except (sqlite3.Error, OSError):
            raise ValueError(_ERROR) from None

    def _refresh(self, db, previous):
        now = self._now()
        if now < previous:
            _reject()
        db.execute("UPDATE meta SET last_clock=? WHERE id=1", (now,))
        return now

    @contextmanager
    def _research_tx(self, initialize=False):
        with super()._tx(initialize=initialize, include_validation=True) as (db, now, replay):
            # Replay belongs to this exact transaction; never cache across transactions.
            yield db, now if initialize else self._refresh(db, now), replay

    @contextmanager
    def _tx(self, initialize=False):
        with self._research_tx(initialize=initialize) as (db, now, _):
            yield db, now

    def _full(self, db):
        count, size = db.execute("SELECT count(*),coalesce(sum(length(payload)),0) FROM research").fetchone()
        return count >= _MAX_RECORDS or size + _MAX_RECORD_BYTES > _MAX_HISTORY_BYTES

    def tick(self):
        with self._tx() as (db, now):
            self._maintain(db, now)
            return self._schedule(db, now)

    def _schedule(self, db, now):
        slot = now // queue.HOUR * queue.HOUR
        if slot < queue.HOUR or now >= slot + queue.WINDOW or self._full(db):
            return False
        cursor = db.execute("INSERT INTO jobs VALUES (?,'queued',0,?,NULL,NULL,NULL,NULL) ON CONFLICT(slot) DO NOTHING", (slot, now))
        if cursor.rowcount:
            self._event(db, slot, now, 0, "scheduled")
        return bool(cursor.rowcount)

    def _finish(self, db, slot, now, attempt, status):
        # Even an accidental call to the base task-completion path cannot publish
        # a success without the matching journal entry in the same transaction.
        if status == "succeeded" and db.execute(
                "SELECT recorded_at,attempt FROM research WHERE slot=?", (slot,)).fetchone() != (now, attempt):
            _reject()
        super()._finish(db, slot, now, attempt, status)

    def complete(self, claim, *, succeeded):
        if type(claim) is not queue.Claim or type(succeeded) is not bool:
            _reject()
        outputs = None
        if succeeded:
            try:
                outputs = _observe(claim.slot)
            except Exception:
                # Pure fixture failure; no exception text or partial report persisted.
                pass
        with self._research_tx() as (db, now, replay):
            self._maintain(db, now)
            row = db.execute("SELECT attempts,token FROM jobs WHERE slot=? AND status='running'", (claim.slot,)).fetchone()
            if row != (claim.attempt, claim.token):
                return False
            if self._full(db):
                self._finish(db, claim.slot, now, claim.attempt, "failed")
                return True
            if outputs is None:
                self._retry(db, claim.slot, now, claim.attempt)
                return True
            prior, tail, _, size = replay
            try:
                _, data = _payload(claim.slot, outputs, prior)
                raw = canonical(data)
            except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
                raw = None
            now = self._refresh(db, now)
            self._maintain(db, now)
            row = db.execute("SELECT attempts,token FROM jobs WHERE slot=? AND status='running'", (claim.slot,)).fetchone()
            if row != (claim.attempt, claim.token):
                return False
            if raw is None:
                self._retry(db, claim.slot, now, claim.attempt)
                return True
            if len(raw) > _MAX_RECORD_BYTES or size + len(raw) > _MAX_HISTORY_BYTES:
                self._finish(db, claim.slot, now, claim.attempt, "failed")
                return True
            digest = _hash([tail, claim.slot, now, claim.attempt, raw])
            db.execute("INSERT INTO research VALUES (?,?,?,?,?)", (claim.slot, now, claim.attempt, raw, digest))
            db.execute("UPDATE research_meta SET records=records+1,tail=? WHERE id=1", (digest,))
            self._finish(db, claim.slot, now, claim.attempt, "succeeded")
            return True

    def run_once(self):
        # Outside the admission window, a clean idle queue needs no write at all.
        # Recheck time and maintenance needs inside the same read snapshot.
        if self._now() % queue.HOUR >= queue.WINDOW:
            with self._read_snapshot() as (db, watermark, replay):
                now = self._now()
                if now < watermark:
                    _reject()
                if now % queue.HOUR >= queue.WINDOW and not db.execute(
                        "SELECT 1 FROM jobs WHERE status IN ('queued','running') "
                        "OR ended<=? LIMIT 1", (now - self.config.retention_days * 86400,)).fetchone():
                    return self._status_snapshot(db, watermark, replay, now)
        # One admission/claim write transaction, not two full replays.
        with self._research_tx() as (db, now, _):
            self._maintain(db, now)
            self._schedule(db, now)
            claim = self._claim_ready(db, now)
        if claim is not None:
            self.complete(claim, succeeded=True)
        return self.status()

    def history(self, limit=24, *, before_slot=None):
        if (type(limit) is not int or not 1 <= limit <= 24
                or before_slot is not None and (type(before_slot) is not int or before_slot < queue.HOUR
                                                or before_slot > queue.MAX_TIME or before_slot % queue.HOUR)):
            _reject()
        with self._read_snapshot() as (db, now, replay):
            _, _, summaries, _ = replay
            eligible = summaries if before_slot is None else [r for r in summaries if r["slot"] < before_slot]
            page = eligible[-limit:]
            return {"version": VERSION, "origin": "fixture", "total_records": len(summaries),
                    "records": page, "next_before_slot": page[0]["slot"] if len(eligible) > limit else None,
                    "risk_increase_authorized": False}

    def status(self):
        with self._read_snapshot() as (db, now, replay):
            return self._status_snapshot(db, now, replay, self._now())

    def _status_snapshot(self, db, watermark, replay, observed):
        _, tail, summaries, _ = replay
        counts = dict(db.execute("SELECT status,count(*) FROM jobs GROUP BY status"))
        latest = summaries[-1] if summaries else None
        return {"version": VERSION, "mode": "offline_fixture", "task": self._task,
                "jobs": {k: counts.get(k, 0) for k in ("queued", "running", "succeeded", "failed", "expired")},
                "total_records": len(summaries), "tail": tail, "capacity_exhausted": self._full(db),
                "latest": latest, "latest_fresh": latest is not None and observed >= watermark and 0 <= observed - latest["slot"] <= 4500,
                "risk_increase_authorized": False, "external_model_calls": 0, "real_orders": 0}
