"""Prospective public collection journal. Separate from the V2.3 virtual clock."""
from contextlib import contextmanager, closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path
import hashlib
import json
import os
import sqlite3

from .contracts import (Kind, Market, Origin, Status, ToolEnvelope, canonical, timestamp, utc,
                        metric_not_applicable)
from .evidence import EvidenceLedger, publication_gate
from .agents import _coverage, _claims_for_gate
from .forward_market import PublicReader, _WINDOW
from .shadow import ShadowPlan, HOUR, ARMS, price, simulate, hour

VERSION = "2.4.0"
_SCHEMA = ("CREATE TABLE events(seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, slot TEXT NOT NULL, "
           "at TEXT NOT NULL, payload TEXT NOT NULL, digest TEXT NOT NULL, UNIQUE(kind,slot))")
_ZERO = "0"*64
_MAX_EVENTS = 1500
_MAX_ROW = 128_000
_MAX_TOTAL = 32_000_000


def _hash(*parts):
    return hashlib.sha256(canonical(parts).encode("ascii")).hexdigest()


def _ledger(payload, plan, origin, cutoff):
    rows = payload
    if type(rows) is not list or len(rows) != len(Kind):
        raise ValueError("Invalid evidence coverage")
    items = []
    for e in rows:
        item = ToolEnvelope(Kind(e["kind"]), e["instrument"], Market(e["market_type"]),
                            Origin(e["origin"]), Status(e["status"]), e["as_of_utc"], e["cutoff_utc"],
                            tuple(sorted(e["payload"].items())),tuple(e["limitations"]))
        if item.instrument != plan.instrument or item.market_type.value != plan.market or item.origin != origin:
            raise ValueError("Evidence scope mismatch")
        items.append(item)
    if {i.kind for i in items} != set(Kind):
        raise ValueError("Missing or duplicate metric")
    ledger = EvidenceLedger.seal(_hash(plan.instrument,cutoff)[:32], cutoff, origin,items)
    if canonical(ledger.public_view()) != canonical(rows):
        raise ValueError("Evidence projection mismatch")
    return ledger


def _decision(ledger, plan):
    """Frozen illustrative rule, NOT the legacy strategy or a genuine LLM comparator."""
    eligible = _coverage(ledger) and publication_gate(ledger,_claims_for_gate(ledger)) == "research_only"
    if plan.market == "SWAP":
        f = next(e.envelope for e in ledger.entries if e.envelope.kind == Kind.FUNDING)
        eligible = eligible and dict(f.values)["funding_interval_seconds"] == str(plan.funding_hours*3600)
    stance = "abstain"
    if eligible:
        c = next(e.envelope for e in ledger.entries if e.envelope.kind == Kind.CANDLE_1H)
        vals = dict(c.values)
        rsi, macd = Decimal(vals["rsi"]), Decimal(vals["macd_histogram"])
        stance = "long" if rsi > 50 and macd > 0 else (
            ("short" if plan.market == "SWAP" else "flat") if rsi < 50 and macd < 0 else "flat")
    return {"rules":stance,"single":"abstain","team":"abstain"}


@dataclass(frozen=True, slots=True)
class ForwardPlan:
    instrument: str
    market: str
    start_utc: str
    end_utc: str
    fee_bps: str
    slippage_bps: str
    funding_hours: int = 0
    mode: str = "fixture"

    def __post_init__(self):
        if type(self.mode) is not str or self.mode not in ("fixture","public"):
            raise ValueError("Explicit forward mode required")
        p=self.simulation_plan()
        for key in ("start_utc","end_utc","fee_bps","slippage_bps"):
            object.__setattr__(self,key,getattr(p,key))

    def simulation_plan(self):
        return ShadowPlan(self.instrument,self.market,self.start_utc,self.end_utc,
                          self.fee_bps,self.slippage_bps,self.funding_hours,
                          "fixture" if self.mode=="fixture" else "public_replay")

    def decision_slots(self):
        return self.simulation_plan().decision_slots()

    def bar_slots(self):
        return self.simulation_plan().bar_slots()


class ForwardJournal:
    """One fixed UTC window; production uses local wall clock and fixed public reader.
    Fixture mode requires injected transport/clock and can never produce live-labeled records.
    """
    def __init__(self, path, plan, *, create=False, allow_public=False, fixture_clock=None, fixture_transport=None):
        if type(plan) is not ForwardPlan or type(create) is not bool or type(allow_public) is not bool:
            raise ValueError("Explicit plan and flags required")
        fixture = plan.mode == "fixture"
        if fixture:
            if allow_public or not callable(fixture_clock) or fixture_transport is None:
                raise ValueError("Fixture requires offline transport and clock")
            import httpx
            if type(fixture_transport) is not httpx.MockTransport:
                raise ValueError("Only MockTransport is accepted")
        elif not allow_public or fixture_clock is not None or fixture_transport is not None:
            raise ValueError("Explicit public opt-in without clock or transport injection required")
        self.plan, self.origin = plan, Origin.FIXTURE if fixture else Origin.PUBLIC
        self._decision_slots=frozenset(plan.decision_slots())
        self._bar_slots=frozenset(plan.bar_slots())
        self._clock = fixture_clock if fixture else lambda:datetime.now(timezone.utc)
        self._reader = PublicReader(plan.instrument, Market(plan.market), clock=self._clock, transport=fixture_transport)
        raw = Path(path)
        if not raw.is_absolute() or raw.suffix != ".sqlite3" or raw.is_symlink():
            raise ValueError("Explicit private absolute .sqlite3 required")
        self.path = raw.resolve()
        root = Path(__file__).resolve().parents[2]
        if self.path.is_relative_to(root) or any((p/".git").exists() for p in self.path.parents) or not self.path.parent.is_dir():
            raise ValueError("Private directory outside repository required")
        self._meta = {"version":VERSION,"origin":self.origin.value,"plan":asdict(plan)}
        if create:
            at = self._now()
            if at > plan.start_utc:
                raise ValueError("Plan must be frozen before first slot")
            fd = os.open(self.path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
            try:
                self._identity = os.fstat(fd)
            finally:
                os.close(fd)
            try:
                with self._tx() as db:
                    db.execute(_SCHEMA)
                    self._insert(db,[], "plan", VERSION, at, self._meta)
            except BaseException:
                try:
                    if not self.path.is_symlink() and os.path.samestat(self._identity,self.path.lstat()):
                        self.path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        else:
            self._identity = self.path.lstat()
            with self._tx() as db:
                self._read(db)

    def _now(self):
        return timestamp(self._clock())

    @contextmanager
    def _tx(self):
        if self.path.is_symlink() or not os.path.samestat(self._identity,self.path.lstat()):
            raise ValueError("Journal identity changed")
        with closing(sqlite3.connect(self.path.as_uri()+"?mode=rw",uri=True,timeout=10)) as db:
            try:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN IMMEDIATE")
                if self.path.is_symlink() or not os.path.samestat(self._identity,self.path.lstat()):
                    raise ValueError("Journal identity changed")
                yield db
                db.commit()
            except (sqlite3.Error,TypeError,KeyError,AttributeError,OverflowError,RecursionError):
                db.rollback()
                raise ValueError("Private forward journal rejected operation") from None
            except BaseException:
                db.rollback()
                raise

    @staticmethod
    def _insert(db, rows, kind, slot, at, value):
        data = canonical(value)
        if len(rows)>=_MAX_EVENTS or len(data)>_MAX_ROW or sum(len(r[4]) for r in rows)+len(data)>_MAX_TOTAL:
            raise ValueError("Journal bounds exceeded")
        prev = rows[-1][-1] if rows else _ZERO
        row = (len(rows)+1,kind,slot,at,data)
        db.execute("INSERT INTO events VALUES (?,?,?,?,?,?)",(*row,_hash(*row,prev)))

    def _capture_validate(self, slot, at, value):
        if type(value) is not dict or set(value)!={"started_utc","cutoff_utc","receipts","evidence","stances","model_arms"}:
            raise ValueError("Invalid capture")
        start, cutoff = utc(value["started_utc"]), utc(value["cutoff_utc"])
        if (slot not in self._decision_slots or not utc(slot)<=start<=cutoff<=utc(at)<utc(slot)+_WINDOW
                or value["started_utc"]!=timestamp(start) or value["cutoff_utc"]!=timestamp(cutoff)):
            raise ValueError("Missed capture window")
        ledger = _ledger(value["evidence"],self.plan,self.origin,value["cutoff_utc"])
        receipts = value["receipts"]
        kinds = {i for i in Kind if not metric_not_applicable(i,Market(self.plan.market))}
        if type(receipts) is not dict or set(receipts)!={i.value for i in kinds}:
            raise ValueError("Missing receipt")
        cursor = start
        for kind in Kind:
            if kind not in kinds:
                continue
            entry = receipts[kind.value]
            if type(entry) is not dict or set(entry)!={"started_utc","received_utc"}:
                raise ValueError("Invalid receipt")
            a,b = utc(entry["started_utc"]),utc(entry["received_utc"])
            if not cursor<=a<=b<=cutoff or timestamp(a)!=entry["started_utc"] or timestamp(b)!=entry["received_utc"]:
                raise ValueError("Noncausal receipt")
            e = next(e.envelope for e in ledger.entries if e.envelope.kind==kind)
            if e.as_of_utc is not None and utc(e.as_of_utc)>b:
                raise ValueError("Observation after receipt")
            cursor=b
        if canonical(value["stances"])!=canonical(_decision(ledger,self.plan)) or value["model_arms"]!="disabled":
            raise ValueError("Frozen rule or model labels mismatch")

    def _bar_validate(self, slot, at, value):
        if (slot not in self._bar_slots or type(value) is not dict
                or set(value)!={"started_utc","received_utc","open","close"}
                or not utc(slot)+HOUR<=utc(value["started_utc"])<=utc(value["received_utc"])<=utc(at)
                or any(timestamp(value[k])!=value[k] for k in ("started_utc","received_utc"))
                or price(value["open"])!=value["open"] or price(value["close"])!=value["close"]):
            raise ValueError("Invalid confirmed outcome")

    def _read(self,db):
        if db.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()!=[("table","events",_SCHEMA)]:
            raise ValueError("Unknown journal")
        n,size,largest=db.execute("SELECT count(*),coalesce(sum(length(payload)),0),coalesce(max(length(payload)),0) FROM events").fetchone()
        if not 1<=n<=_MAX_EVENTS or size>_MAX_TOTAL or largest>_MAX_ROW:
            raise ValueError("Journal bounds exceeded")
        rows=db.execute("SELECT seq,kind,slot,at,payload,digest FROM events ORDER BY seq").fetchall()
        prev,last=_ZERO,""
        captures,bars={},{}
        for i,(seq,kind,slot,at,data,digest) in enumerate(rows,1):
            if seq!=i or timestamp(at)!=at or at<last or _hash(seq,kind,slot,at,data,prev)!=digest:
                raise ValueError("Journal chain or clock invalid")
            value=json.loads(data)
            if canonical(value)!=data:
                raise ValueError("Noncanonical data")
            if i==1:
                if kind!="plan" or slot!=VERSION or data!=canonical(self._meta) or at>self.plan.start_utc:
                    raise ValueError("Plan mismatch")
            elif kind=="capture" and slot not in captures:
                self._capture_validate(slot,at,value)
                # A recorded outcome at/after effective open precludes a late prediction.
                if any(t>=timestamp(utc(slot)+HOUR) for t in bars):
                    raise ValueError("Outcome preceded freeze")
                captures[slot]=value
            elif kind=="bar" and slot not in bars:
                self._bar_validate(slot,at,value)
                bars[slot]=value
            else:
                raise ValueError("Invalid event")
            prev,last=digest,at
        if self._now()<last:
            raise ValueError("Wall clock rollback")
        return rows,captures,bars

    def _preflight(self,kind,slot):
        with self._tx() as db:
            _, captures,bars=self._read(db)
            if slot in (captures if kind=="capture" else bars):
                raise ValueError("Duplicate slot")

    def run_hour(self):
        """Collect only the current hour's first five minutes; no historical input API."""
        start=self._now()
        slot=timestamp(utc(start).replace(minute=0,second=0,microsecond=0))
        if slot not in self._decision_slots or utc(start)>=utc(slot)+_WINDOW:
            raise ValueError("Outside current capture window")
        self._preflight("capture",slot)
        if self._now()<start or utc(self._now())>=utc(slot)+_WINDOW:
            raise ValueError("Capture window expired during preflight")
        cutoff,items,receipts=self._reader.snapshot(self.origin)
        ledger=EvidenceLedger.seal(_hash(self.plan.instrument,timestamp(cutoff))[:32],cutoff,self.origin,items)
        payload={"started_utc":start,"cutoff_utc":timestamp(cutoff),"receipts":receipts,
                 "evidence":list(ledger.public_view()),"stances":_decision(ledger,self.plan),"model_arms":"disabled"}
        with self._tx() as db:
            rows,captures,bars=self._read(db)
            at=self._now()
            if slot in captures or at<rows[-1][3] or any(t>=timestamp(utc(slot)+HOUR) for t in bars):
                raise ValueError("Late or duplicate capture")
            self._capture_validate(slot,at,payload)
            self._insert(db,rows,"capture",slot,at,payload)
        return {"slot":slot,"frozen_utc":at,"stances":payload["stances"],"origin":self.origin.value,
                "model_arms":"disabled","external_model_calls":0,"real_orders":0}

    def collect_outcome(self, opened):
        """Only actual confirmed exchange bars; missed decisions cannot be backfilled."""
        slot=hour(opened)
        if slot not in self._bar_slots or utc(self._now())<utc(slot)+HOUR:
            raise ValueError("Outcome not due")
        self._preflight("bar",slot)
        (o,c),start,received=self._reader.confirmed_bar(utc(slot))
        payload={"started_utc":timestamp(start),"received_utc":timestamp(received),"open":o,"close":c}
        with self._tx() as db:
            rows,_,bars=self._read(db)
            at=self._now()
            if slot in bars or at<rows[-1][3]:
                raise ValueError("Duplicate or clock rollback")
            self._bar_validate(slot,at,payload)
            self._insert(db,rows,"bar",slot,at,payload)
        return {"slot":slot,"status":"confirmed","received_utc":payload["received_utc"]}

    def report(self):
        with self._tx() as db:
            rows,captures,bars=self._read(db)
        missing={"decisions":len(self._decision_slots)-len(captures),"bars":len(self._bar_slots)-len(bars)}
        out={"version":VERSION,"origin":self.origin.value,"capture_count":len(captures),"bar_count":len(bars),
             "missing":missing,"tail_digest":rows[-1][-1],"model_arms":"disabled",
             "actual_model_comparison":False,"investment_performance_measured":False,
             "externally_attested":False,"real_orders":0,"external_model_calls":0,"model_cost_usd":"0",
             "status":"incomplete","performance":None}
        if any(missing.values()):
            return out
        if self.plan.market=="SWAP":
            out["status"]="funding_outcomes_not_implemented"
            return out
        # Same fixed V2.3 arithmetic; only rules and non-model baselines are reported.
        report=simulate(self.plan.simulation_plan(),{k:v["stances"] for k,v in captures.items()},
                        {k:{"open":v["open"],"close":v["close"]} for k,v in bars.items()}, {})
        out.update(status="complete_hypothetical",performance={"rules":report["arms"]["rules"],
                   "benchmarks":report["benchmarks"]})
        return out
