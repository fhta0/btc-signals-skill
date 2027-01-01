"""Private hourly account snapshots, separate from offline research and model prompts."""
from contextlib import closing, contextmanager
from fractions import Fraction
import hashlib
import json
import secrets
import sqlite3

from . import scheduler as q
from . import account_readonly as a
from .contracts import canonical
from .portfolio_fixture import _display

VERSION="2.5c1.1"
DB_NAME="account-research.sqlite3"
_LIMIT=744
_BYTES=10_000_000
_RECORD_BYTES=128_000
_ZERO="0"*64
_EXTRA=(
    """CREATE TABLE account_meta (id INTEGER PRIMARY KEY CHECK(id=1), salt TEXT NOT NULL CHECK(length(salt)=64),
        records INTEGER NOT NULL CHECK(records>=0), tail TEXT NOT NULL CHECK(length(tail)=64)) STRICT""",
    """CREATE TABLE account_history (slot INTEGER PRIMARY KEY CHECK(slot>=0 AND slot%3600=0),
        payload TEXT NOT NULL, digest TEXT NOT NULL CHECK(length(digest)=64)) STRICT""",
)


def _digest(value):
    return hashlib.sha256(canonical(value).encode("ascii")).hexdigest()


def _validated(capture, slot, prior):
    if type(capture) is not dict or set(capture)!={"origin","scope","scope_tag","started_ms","sampled_ms","received_ms","snapshot","pagination_complete","bills"}:
        a.reject()
    if capture["origin"] not in ("okx","fixture") or capture["scope"]!=a.SCOPE:
        a.reject()
    a.token(capture["scope_tag"],"[0-9a-f]{64}")
    start,sampled,received=(a.ms(capture[k]) for k in ("started_ms","sampled_ms","received_ms"))
    p=a.validate_projection(capture["snapshot"])
    observed=p["valuation_ms"]
    if not slot*1000<=start<=received<(slot+q.WINDOW)*1000:
        a.reject()
    a.validate_capture_times(start,sampled,received,p)
    flag=capture["pagination_complete"]
    if type(flag) is not bool or (not flag and capture["bills"]!=[]) or (flag and not a.current_valuation(start,sampled,p)):
        a.reject()
    if prior is None:
        if flag or capture["bills"]!=[]:
            a.reject()
    else:
        prev=prior["capture"]
        if capture["scope_tag"]!=prev["scope_tag"] or capture["origin"]!=prev["origin"] or capture["started_ms"]<prev["received_ms"] or observed<=prev["snapshot"]["valuation_ms"]:
            a.reject()
        if flag:
            if observed-prev["snapshot"]["valuation_ms"]>2*q.HOUR*1000:
                a.reject()
            a.validate_bills(capture["bills"],prev["snapshot"]["valuation_ms"],observed)
    return p


def _derive(capture,slot,prior,chain):
    p=_validated(capture,slot,prior)
    current=a.current_valuation(capture["started_ms"],capture["sampled_ms"],p)
    eq=a.equity(p) if current and (p["trading_ms"] is None or p["trading_ms"]<=capture["sampled_ms"]) else None
    pnl={}
    gross=Fraction(0)
    for r in p["positions"]:
        gross+=abs(a.exact(r["notionalUsd"]))
        pnl[r["ccy"]]=pnl.get(r["ccy"],Fraction(0))+a.exact(r["upl"])
    flow,flow_reason=a.cashflow(prior["capture"]["snapshot"] if prior else None,p,capture["bills"],capture["pagination_complete"])
    # Real endpoints offer neither a common valuation boundary nor a final
    # completeness watermark; keep actual cashflow/NAV provisional until
    # separately verified in live integration. Mock proof cannot attest live data.
    coherent=p["valuation_ms"]==p["trading_ms"]==slot*1000
    nav=peak=maximum=drawdown=None
    reason="anchor_no_prior"
    verified=False
    if not current:
        reason="valuation_boundary_unverified"
    elif eq is None:
        reason="equity_mismatch"
    elif eq<=0:
        reason="nonpositive_equity"
    elif capture["origin"]=="okx":
        reason="live_coverage_unattested"
    elif not coherent:
        reason="valuation_boundary_unverified"
    elif prior is None:
        nav=peak=Fraction(1)
        maximum=drawdown=Fraction(0)
    elif slot!=prior["slot"]+q.HOUR:
        reason="missing_hour"
    elif chain[0] is None:
        reason="broken_history"
    elif flow is None:
        reason=flow_reason
    elif eq-flow<=0:
        reason="invalid_adjusted_equity"
    else:
        nav=chain[0]*(eq-flow)/chain[3]
        if not Fraction(1,10**18)<=nav<=10**18:
            nav=None
            reason="nav_bounds"
        else:
            peak=max(chain[1],nav)
            drawdown=(peak-nav)/peak
            maximum=max(chain[2],drawdown)
            reason="verified_fixture_interval"
            verified=True
    gate="unknown_no_new_risk"
    if verified:
        gate=("breach_no_new_risk" if drawdown>=Fraction(1,5) else
              "critical_no_new_risk" if drawdown>=Fraction(15,100) else
              "warning_no_risk_increase" if drawdown>=Fraction(1,10) else
              "within_band_other_checks_required")
    report={"origin":capture["origin"],"scope":a.SCOPE,"slot":slot,"equity_usd":_display(eq),
            "equity_cross_checked":eq is not None,"funding_value_usd":p["valuation"]["funding"],
            "trading_value_usd":p["valuation"]["trading"],
            "gross_contract_notional_usd":_display(gross),"gross_contract_notional_over_equity":_display(gross/eq) if eq is not None and eq>0 else None,
            "unrealized_pnl_by_currency":{k:_display(v) for k,v in sorted(pnl.items())},
            "pagination_complete":capture["pagination_complete"],"cashflow_reason":flow_reason,
            "candidate_external_flow_usd":_display(flow),"flow_verified":verified,
            "nav":_display(nav),"peak":_display(peak),"drawdown_fraction":_display(drawdown),
            "max_drawdown_fraction":_display(maximum),"nav_reason":reason,
            "drawdown_gate":gate,"risk_increase_authorized":False,"external_model_calls":0,"real_orders":0}
    return (nav,peak,maximum,eq),report


class AccountLedger(q.Scheduler):
    """Inherit private filesystem/transaction guards, not queue execution."""
    _db_name=DB_NAME
    _version=VERSION
    _schema=q._SCHEMA+_EXTRA
    _expected={**q._EXPECTED,"account_meta":_EXTRA[0],"account_history":_EXTRA[1]}

    def _initialize_extra(self,db):
        db.execute("INSERT INTO account_meta VALUES(1,?,0,?)",(secrets.token_hex(32),_ZERO))

    def _validate(self,db,now):
        super()._validate(db,now)
        if db.execute("SELECT 1 FROM jobs LIMIT 1").fetchone() or db.execute("SELECT 1 FROM events LIMIT 1").fetchone():
            a.reject()
        count,size=db.execute("SELECT count(*),coalesce(sum(length(payload)),0) FROM account_history").fetchone()
        meta=db.execute("SELECT id,salt,records,tail FROM account_meta LIMIT 2").fetchall()
        if count>_LIMIT or size>_BYTES or len(meta)!=1 or meta[0][0]!=1 or meta[0][2]!=count:
            a.reject()
        salt=bytes.fromhex(a.token(meta[0][1],"[0-9a-f]{64}"))
        tail,prior,chain,rows=_ZERO,None,None,[]
        try:
            for slot,raw,digest in db.execute("SELECT slot,payload,digest FROM account_history ORDER BY slot"):
                if type(slot) is not int or slot%q.HOUR or slot>now or len(raw)>_RECORD_BYTES:
                    a.reject()
                value=json.loads(raw,object_pairs_hook=q._unique_pairs)
                if value["slot"]!=slot or value["capture"]["received_ms"]//1000>now:
                    a.reject()
                chain,report=_derive(value["capture"],slot,prior,chain)
                expected={"slot":slot,"capture":value["capture"],"report":report}
                if canonical(expected)!=raw or _digest([tail,slot,raw])!=digest:
                    a.reject()
                rows.append(expected)
                prior,tail=expected,digest
        except (ValueError,TypeError,KeyError,ArithmeticError,RecursionError):
            raise ValueError(a._ERROR) from None
        if meta[0][3]!=tail:
            a.reject()
        return salt,tail,rows,chain,size

    @contextmanager
    def _read(self):
        try:
            self._paths()
            with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA query_only=ON")
                db.execute("PRAGMA foreign_keys=ON")
                if db.execute("PRAGMA journal_mode").fetchone()!=("delete",):
                    a.reject()
                db.execute("BEGIN")
                self._paths()
                row=db.execute("SELECT last_clock FROM meta WHERE id=1").fetchone()
                if row is None or type(row[0]) is not int or not 0<=row[0]<=q.MAX_TIME-q.HOUR:
                    a.reject()
                yield row[0], self._validate(db,row[0])
                self._paths()
        except (OSError,sqlite3.Error):
            raise ValueError(a._ERROR) from None

    def _open_existing(self):
        with self._read():
            pass

    def capture_hour(self,adapter):
        if type(adapter) is not a.OKXReadOnly:
            a.reject()
        # No network under SQLite write lock. Save only if tail and current hour
        # remain unchanged. A failed capture never creates a synthetic snapshot.
        with self._read() as (watermark,(salt,tail,rows,_,size)):
            # Sample only once the committed read snapshot has been acquired.
            now=self._now()
            slot=now//q.HOUR*q.HOUR
            if now>=slot+q.WINDOW or now<watermark:
                a.reject()
            if rows and (rows[-1]["capture"]["origin"]!=adapter.origin or now<rows[-1]["capture"]["received_ms"]//1000):
                a.reject()
            if rows and rows[-1]["slot"]==slot:
                return rows[-1]["report"]
            if len(rows)>=_LIMIT or size+_RECORD_BYTES>_BYTES or (rows and rows[-1]["slot"]>slot):
                a.reject()
            previous=rows[-1]["capture"]["snapshot"]["valuation_ms"] if rows else None
        captured=adapter.capture(key=salt,previous_ms=previous)
        with self._tx(include_validation=True) as (db,now,result):
            current_salt,current_tail,rows,chain,size=result
            if current_salt!=salt or current_tail!=tail or not slot<=now<slot+q.WINDOW or captured["received_ms"]//1000>now:
                a.reject()
            if len(rows)>=_LIMIT or size+_RECORD_BYTES>_BYTES:
                a.reject()
            prior=rows[-1] if rows else None
            _,report=_derive(captured,slot,prior,chain)
            raw=canonical({"slot":slot,"capture":captured,"report":report})
            if len(raw)>_RECORD_BYTES:
                a.reject()
            digest=_digest([tail,slot,raw])
            db.execute("INSERT INTO account_history VALUES(?,?,?)",(slot,raw,digest))
            db.execute("UPDATE account_meta SET records=records+1,tail=? WHERE id=1",(digest,))
            return report

    def history(self,limit=24):
        if type(limit) is not int or not 1<=limit<=24:
            a.reject()
        with self._read() as (_,(_,_,rows,_,_)):
            # No salt, account tag, bill IDs, raw payload or credentials in output.
            return {"version":VERSION,"total_records":len(rows),
                    "records":[{"report":r["report"],"snapshot":r["capture"]["snapshot"]} for r in rows[-limit:]],
                    "risk_increase_authorized":False}

    def _disabled(self,*args,**kwargs):
        a.reject()
    tick=claim=complete=run_once=status=_disabled

    def _finish(self,*args,**kwargs):
        a.reject()

    def _event(self,*args,**kwargs):
        a.reject()
