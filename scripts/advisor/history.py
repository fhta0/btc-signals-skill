"""Private SQLite portfolio history. No network, orders, or mail transport."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path
from decimal import Decimal

from .risk import dec, text, review

SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS snapshots (
 observed_at TEXT PRIMARY KEY, valuation_at TEXT, equity_usd TEXT,
 valid INTEGER NOT NULL, account_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS flow_attestations (
 observed_at TEXT PRIMARY KEY REFERENCES snapshots(observed_at),
 net_flow_usd TEXT NOT NULL, timing TEXT NOT NULL, attested_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (
 id INTEGER PRIMARY KEY AUTOINCREMENT, event_key TEXT UNIQUE NOT NULL,
 kind TEXT NOT NULL, created_at TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alert_state (
 name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def utc(value):
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Time zone required")
    return dt.astimezone(timezone.utc)


def stamp(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def now_utc():
    return datetime.now(timezone.utc)


def guard_local():
    if os.environ.get("GITHUB_ACTIONS", "").lower() == "true" or os.environ.get("CI", "").lower() in {"true", "1"}:
        raise ValueError("Private history is disabled in CI")


def private_path(path, repo, must_exist=False):
    guard_local()
    p = Path(path).expanduser().resolve()
    if p.is_relative_to(Path(repo).resolve()) or not p.parent.is_dir():
        raise ValueError("Private files must be outside repository")
    if p.exists() and not p.is_file():
        raise ValueError("Expected a regular private file")
    if must_exist and not p.is_file():
        raise ValueError("Private file not found")
    return p


def _scalar(v):
    return v if v is None or isinstance(v, (str, int, float, bool)) else None


def _pick(obj, fields):
    return {k:_scalar(obj.get(k)) for k in fields} if isinstance(obj,dict) else {}


def _rows(obj, fields):
    return [_pick(row,fields) for row in obj] if isinstance(obj,list) and all(isinstance(row,dict) for row in obj) else None


def normalize(report):
    if report.get("mode") != "private_account" or report.get("account_environment") not in {"real","simulated"}:
        raise ValueError("Only current private account reports with explicit environment metadata may be imported")
    snap = report.get("account")
    if not isinstance(snap,dict):
        raise ValueError("Invalid snapshot")
    observed = utc(snap.get("collected_utc"))
    if observed > now_utc()+timedelta(minutes=1):
        raise ValueError("Future collection time")
    raw = snap.get("valuation") or {}
    try:
        val_time = datetime.fromtimestamp(int(raw.get("timestamp_ms"))/1000,timezone.utc)
    except (ValueError,TypeError,OverflowError,OSError):
        val_time = None
    equity = dec(raw.get("requested_scope_total"))
    fresh = val_time is not None and abs((observed-val_time).total_seconds()) <= 300
    spot_rows = _rows((snap.get("spot") or {}).get("assets"), ("ccy","spotBal","cashBal","availBal","eq","eqUsd","liab","spotUpl","uTime"))
    funding_rows = _rows((snap.get("funding") or {}).get("assets"), ("ccy","bal","availBal","frozenBal"))
    deriv = snap.get("derivatives") or {}
    positions = _rows(deriv.get("positions"), ("instType","instId","posSide","pos","ccy","mgnMode","lever","avgPx","markPx","liqPx","notionalUsd","upl","uplRatio","uTime"))
    excluded_raw = deriv.get("excluded_position_types", {})
    excluded_clean = {k:v for k,v in excluded_raw.items()
                      if k in {"MARGIN","OPTION","SPOT","UNKNOWN"} and type(v) is int and v>0} if isinstance(excluded_raw,dict) else {}
    # Fail closed even for a hand-authored or inconsistent imported report.
    exposure_complete = deriv.get("complete") is True and isinstance(excluded_raw,dict) and not excluded_raw
    gross_known = positions is not None and all(dec(r.get("notionalUsd")) is not None for r in positions)
    valid = (snap.get("complete") is True and not snap.get("errors") and raw.get("currency") == "USD"
             and equity is not None and equity > 0 and fresh and spot_rows is not None
             and funding_rows is not None and positions is not None and gross_known
             and exposure_complete)
    # Store only allowlisted numeric/account data. No arbitrary upstream error text or secrets.
    clean = {"complete": bool(valid), "valuation":_pick(raw,("currency","timestamp_ms","requested_scope_total","funding_value","trading_value")),
             "spot":{"assets":spot_rows}, "funding":{"assets":funding_rows},
             "derivatives":{"positions":positions,"complete":exposure_complete,
                            "excluded_position_types":excluded_clean},
             "source_report_complete":snap.get("complete") is True,
             "valuation_fresh":fresh}
    return stamp(observed), stamp(val_time) if val_time else None, text(equity), int(valid), json.dumps(clean,ensure_ascii=False,sort_keys=True,allow_nan=False)


class History:
    def __init__(self, path, scope, environment=None, repo=None):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}",scope):
            raise ValueError("Use a non-identifying scope alias")
        if repo is None:
            module = Path(__file__).resolve()
            repo = module.parents[2]
            if (any(part.lower() in {"site-packages", "dist-packages"} for part in module.parts)
                    or not (repo / ".git").exists()
                    or module != repo / "scripts" / "advisor" / "history.py"):
                raise ValueError("Explicit trusted repository root required outside a source checkout")
        p = private_path(path,repo)
        existed = p.exists()
        if not existed:
            if environment not in {"real","simulated"}:
                raise ValueError("Create history by importing a snapshot first")
            fd = os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
            os.close(fd)
        self.db = None
        try:
            self.db = sqlite3.connect(str(p),timeout=10)
            self.db.row_factory=sqlite3.Row
            self.db.execute("PRAGMA foreign_keys = ON")
            if not existed:
                self.db.execute("PRAGMA journal_mode = DELETE")
                self.db.executescript("BEGIN IMMEDIATE;\n"+SCHEMA)
                self.db.executemany("INSERT INTO metadata VALUES (?,?)", [
                    ("version","1"),("scope",scope),("environment",environment)])
                self.db.commit()
            # Never initialize or change an unrelated existing SQLite database.
            meta=dict(self.db.execute("SELECT name,value FROM metadata"))
            if meta.get("version") != "1" or meta.get("scope") != scope or meta.get("environment") not in {"real","simulated"}:
                raise ValueError("Wrong history scope or unsupported schema")
            if environment is not None and meta["environment"] != environment:
                raise ValueError("Cannot mix live and simulated accounts")
            self.environment=meta["environment"]
        except BaseException:
            if self.db is not None:
                self.db.close()
            if not existed:
                p.unlink(missing_ok=True)
            raise

    def __enter__(self):
        return self

    def __exit__(self,*_):
        self.db.close()

    def record(self, report):
        if report.get("account_environment") != self.environment:
            raise ValueError("Account environment mismatch")
        row=normalize(report)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            prior=self.db.execute("SELECT valuation_at FROM snapshots WHERE valid=1 AND observed_at<? ORDER BY observed_at DESC LIMIT 1",(row[0],)).fetchone()
            if row[3] and prior and row[1] <= prior[0]:
                clean=json.loads(row[4]); clean["complete"]=False
                clean["valuation_time_nonincreasing"]=True
                row=(*row[:3],0,json.dumps(clean,ensure_ascii=False,sort_keys=True,allow_nan=False))
            existing=self.db.execute("SELECT * FROM snapshots WHERE observed_at=?",(row[0],)).fetchone()
            if existing:
                if tuple(existing)==row:
                    return False
                raise ValueError("Conflicting snapshot timestamp; existing observation retained")
            last=self.db.execute("SELECT MAX(observed_at) FROM snapshots").fetchone()[0]
            if last is not None and row[0] <= last:
                raise ValueError("Backdated observations not supported by this append-only version")
            self.db.execute("INSERT INTO snapshots VALUES (?,?,?,?,?)",row)
        return True

    def attest(self, observed_at, net_flow_usd, at_end=False):
        when=stamp(utc(observed_at))
        flow=dec(net_flow_usd)
        if flow is None or (flow != 0 and not at_end):
            raise ValueError("Nonzero flow requires verified end-boundary valuation")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row=self.db.execute("SELECT valid,valuation_at,equity_usd FROM snapshots WHERE observed_at=?",(when,)).fetchone()
            prior=self.db.execute("SELECT valid,valuation_at FROM snapshots WHERE observed_at<? AND valid=1 ORDER BY observed_at DESC LIMIT 1",(when,)).fetchone()
            if not row or not row[0] or not prior or row[1]<=prior[1]:
                raise ValueError("Attestation requires increasing valuation times and previous valid observation")
            equity=dec(row[2])
            if equity is None or equity-flow<=0:
                raise ValueError("Cash-flow-adjusted ending equity must be positive")
            existing=self.db.execute("SELECT net_flow_usd,timing FROM flow_attestations WHERE observed_at=?",(when,)).fetchone()
            timing="no_external_flows" if flow==0 else "verified_end_boundary"
            if existing:
                if dec(existing[0])==flow and existing[1]==timing:
                    return False
                raise ValueError("Conflicting flow attestation; existing record retained")
            self.db.execute("INSERT INTO flow_attestations VALUES (?,?,?,?)",(when,text(flow),timing,stamp(now_utc())))
        return True

    def series(self):
        rows=self.db.execute("""SELECT s.*,a.net_flow_usd,a.timing FROM snapshots s
                    LEFT JOIN flow_attestations a USING(observed_at) ORDER BY observed_at""").fetchall()
        result=[]
        nav=peak=max_dd=None
        prev_valid=None
        chain_broken=False
        for r in rows:
            equity=dec(r["equity_usd"])
            valid=bool(r["valid"])
            gap=False
            if valid:
                if prev_valid is None:
                    nav=peak=Decimal(1)
                    max_dd=Decimal(0)
                else:
                    gap=(utc(r["observed_at"])-utc(prev_valid["observed_at"])).total_seconds()>7200
                    if not chain_broken:
                        flow=dec(r["net_flow_usd"])
                        old=dec(prev_valid["equity_usd"])
                        if flow is None or equity is None or equity-flow<=0 or old is None or old<=0 or r["valuation_at"]<=prev_valid["valuation_at"]:
                            chain_broken=True
                        else:
                            nav=nav*(equity-flow)/old
                            peak=max(peak,nav)
                            max_dd=max(max_dd,(peak-nav)/peak)
                prev_valid=r
            known=valid and not chain_broken
            result.append({"observed_at":r["observed_at"],"valuation_at":r["valuation_at"],
                           "equity_usd":r["equity_usd"],"valid":valid,
                           "net_flow_usd":r["net_flow_usd"],"flow_timing":r["timing"],
                           "nav":text(nav) if known else None,"peak":text(peak) if known else None,
                           "max_drawdown_observed":text(max_dd) if known else None,
                           "gap_gt_2h":gap,"account":json.loads(r["account_json"])})
        return result

    def risk(self, now=None):
        rows=self.series()
        if not rows:
            return {"level":"unknown","reason":"no_snapshot","latest":None}
        last=rows[-1]
        result=review(last["account"],last["nav"],last["peak"])
        age=((now or now_utc())-utc(last["observed_at"])).total_seconds()
        gate=result["drawdown_gate"]
        if age>75*60 or age< -60:
            level,reason="unknown","stale_or_future_snapshot"
        elif sum(r["valid"] for r in rows)<2:
            level,reason="unknown","insufficient_verified_history"
        else:
            level,reason={
                "unknown_no_new_risk":("unknown","missing_verified_data"),
                "breach_no_new_risk":("breach","drawdown_target_breached"),
                "critical_no_new_risk":("critical","drawdown_critical"),
                "warning_no_risk_increase":("warning","drawdown_warning"),
                "within_drawdown_band_other_checks_required":("within_band","other_risk_checks_still_required"),
            }[gate]
        if level=="unknown":
            result["drawdown_gate"]="unknown_no_new_risk"
            result["cashflow_adjusted_drawdown_fraction"]=None
        return {"level":level,"reason":reason,"latest":last["observed_at"],"risk":result}
