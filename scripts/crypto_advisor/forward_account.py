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
    if type(result) is not dict:
        raise ValueError("Invalid account snapshot")
    missing=[]
    errors=result.get("errors")
    if type(errors) is not dict:
        missing.append("snapshot_errors")
        errors=None
    sections={}
    for name in ("valuation","spot","funding","derivatives"):
        sec=result.get(name)
        if type(sec) is not dict or errors is None or name in errors:
            missing.append(name)
            sections[name]={}
        else:
            sections[name]=sec
    valuation=sections["valuation"]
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
        rows=sections[section].get("assets",[])
        if "assets" not in sections[section]:
            missing.append(section+"_fields")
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
    invalid_pnl_currencies=set()
    derivatives=sections["derivatives"]
    # Upstream exclusions do not identify the affected currency. If scope is
    # unknown, no aggregate can be presented as a complete sum for its currency.
    scope_unknown="derivatives" in missing
    excluded=derivatives.get("excluded_position_types")
    if type(excluded) is not dict or excluded:
        missing.append("excluded_position_types")
        scope_unknown=True
    upstream_complete=derivatives.get("complete") is True
    if type(derivatives.get("complete")) is not bool:
        scope_unknown=True
    if not upstream_complete:
        missing.append("derivatives_incomplete")
    rows=derivatives.get("positions",[])
    if "positions" not in derivatives:
        missing.append("position_fields")
        scope_unknown=True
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
            if ccy is None:
                scope_unknown=True
            else:
                invalid_pnl_currencies.add(ccy)
            continue
        item={"instrument":inst,"currency":ccy,"side":side,"market":kind,
              **{k:_number(r.get(k)) for k in ("pos","notionalUsd","upl","markPx","avgPx","liqPx","lever")}}
        if any(item[k] is None for k in ("pos","notionalUsd","upl","markPx")):
            missing.append("position_fields")
            invalid_pnl_currencies.add(ccy)
        else:
            with localcontext() as ctx:
                ctx.prec=80
                pnl[ccy]=pnl.get(ccy,Decimal(0))+Decimal(item["upl"])
        positions.append(item)
    # An unexplained upstream incomplete flag may mean additional rows were
    # lost. Only locally identified, currency-scoped omissions allow other
    # complete currency totals to survive.
    if not upstream_complete and not invalid_pnl_currencies:
        scope_unknown=True
    totals={}
    for ccy, amount in pnl.items():
        if ccy in invalid_pnl_currencies:
            continue
        value=numeric(amount)
        if value is None:
            missing.append("pnl_overflow")
            invalid_pnl_currencies.add(ccy)
        else:
            totals[ccy]=value
    if scope_unknown:
        totals={}
    if result.get("complete") is not True and not missing:
        missing.append("snapshot_incomplete")
    complete=result.get("complete") is True and not missing
    return {"version":"2.4.1","scope":"private_local_only","simulated":simulated,
            "started_utc":started,"received_utc":received,"complete":complete,
            "missing_sections":sorted(set(missing)),"valuation_usd":vals,"spot_balances":assets["spot"],
            "funding_balances":assets["funding"],"positions":positions,
            "unrealized_pnl_by_currency":totals,
            "pnl_scope_complete":not scope_unknown and not invalid_pnl_currencies and upstream_complete,
            "pnl_incomplete_currencies":sorted(invalid_pnl_currencies),"risk_increase_authorized":False,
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
