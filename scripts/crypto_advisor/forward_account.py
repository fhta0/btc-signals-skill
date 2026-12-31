"""Explicit local-only account capture. Never imported by the public research CLI."""
from datetime import datetime, timezone
from decimal import Decimal, localcontext
import re

from .contracts import numeric, timestamp, epoch_ms, utc


def _number(value, *, nonnegative=False):
    # OKX documents numeric strings; blanks are missing, never zero.
    if type(value) is not str:
        return None
    return numeric(value, nonnegative=nonnegative)


def _currency(v):
    return v if type(v) is str and re.fullmatch(r"[A-Z0-9]{1,20}",v) else None


def _inst(v):
    return v if type(v) is str and re.fullmatch(r"[A-Z0-9]{1,20}(?:-[A-Z0-9]{1,20}){1,3}",v) else None


def _time(v, received):
    try:
        t=epoch_ms(v)
        return timestamp(t) if t<=utc(received) else None
    except (ValueError,TypeError,OverflowError):
        return None


def _project(result, started, received, *, simulated):
    """Allowlist only known fields; exclude unique account IDs, raw errors and free text."""
    missing=[]
    for name in ("valuation","spot","funding","derivatives"):
        if type(result.get(name)) is not dict or name in result.get("errors",{}):
            missing.append(name)
    valuation=result.get("valuation",{})
    vals={k:_number(valuation.get(k)) for k in ("funding_value","trading_value","all_accounts_total")}
    vals["observed_utc"]=_time(valuation.get("timestamp_ms"),received)
    # Signed trading equity is allowed; totals are exchange valuations rather than sum of notionals.
    total=None
    if vals["funding_value"] is not None and vals["trading_value"] is not None:
        with localcontext() as ctx:
            ctx.prec=80
            total=numeric(Decimal(vals["funding_value"])+Decimal(vals["trading_value"]))
    vals["requested_scope_total"]=total
    if total is None or vals["observed_utc"] is None:
        missing.append("valuation_fields")
    assets={}
    for section,fields in (("spot",("spotBal","cashBal","availBal","eq","eqUsd","liab","spotUpl")),
                           ("funding",("bal","availBal","frozenBal"))):
        rows=result.get(section,{}).get("assets",[])
        if type(rows) is not list or len(rows)>1000:
            raise ValueError("Account snapshot bounds")
        projected=[]
        seen=set()
        for r in rows:
            if type(r) is not dict:
                raise ValueError("Invalid balance")
            ccy=_currency(r.get("ccy"))
            if ccy is None or ccy in seen:
                missing.append(section+"_currency")
                continue
            seen.add(ccy)
            item={"ccy":ccy,**{k:_number(r.get(k)) for k in fields}}
            required=("bal","availBal","frozenBal") if section=="funding" else ("eq","eqUsd")
            if any(item[k] is None for k in required):
                missing.append(section+"_fields")
            projected.append(item)
        assets[section]=projected
    positions=[]
    pnl={}
    rows=result.get("derivatives",{}).get("positions",[])
    if type(rows) is not list or len(rows)>1000:
        raise ValueError("Account snapshot bounds")
    for r in rows:
        if type(r) is not dict:
            raise ValueError("Invalid position")
        ccy,inst=_currency(r.get("ccy")),_inst(r.get("instId"))
        side=r.get("posSide")
        kind=r.get("instType")
        if ccy is None or inst is None or side not in ("long","short","net") or kind not in ("SWAP","FUTURES"):
            missing.append("position_scope")
            continue
        item={"instrument":inst,"currency":ccy,"side":side,"market":kind,
              **{k:_number(r.get(k)) for k in ("pos","notionalUsd","upl","markPx","avgPx","liqPx","lever")}}
        if any(item[k] is None for k in ("pos","notionalUsd","upl","markPx")):
            missing.append("position_fields")
        if item["upl"] is not None:
            with localcontext() as ctx:
                ctx.prec=80
                pnl[ccy]=pnl.get(ccy,Decimal(0))+Decimal(item["upl"])
        positions.append(item)
    for ccy in pnl:
        pnl[ccy]=numeric(pnl[ccy])
    if any(v is None for v in pnl.values()):
        missing.append("pnl_overflow")
    complete=result.get("complete") is True and not missing
    return {"version":"2.4.0","scope":"private_local_only","simulated":simulated,
            "started_utc":started,"received_utc":received,"complete":complete,
            "missing_sections":sorted(set(missing)),"valuation_usd":vals,"spot_balances":assets["spot"],
            "funding_balances":assets["funding"],"positions":positions,
            "unrealized_pnl_by_currency":pnl,"risk_increase_authorized":False,
            "external_model_calls":0,"real_orders":0,"nav_reconciled":False}


def capture_account(*, allow_private=False):
    """Production opt-in only; no credentials, body or snapshot written or printed.
    Caller owns local handling. Region and read-only permission checked by existing Client.
    """
    if allow_private is not True:
        raise ValueError("Private account capture requires explicit authorization")
    from advisor.config import Config
    from advisor.client import Client
    from advisor.snapshot import collect
    config=Config.from_env()
    started=timestamp(datetime.now(timezone.utc))
    try:
        with Client(config) as client:
            result=collect(client)
        received=timestamp(datetime.now(timezone.utc))
        if received<started:
            raise ValueError("Clock rollback")
        return _project(result,started,received,simulated=config.demo)
    except Exception:
        raise ValueError("Private account capture stopped; check local configuration and read-only permissions") from None
