"""V2.5d-2: local normalized statements, independent comparison and signed proof.

No transport, credentials, automatic signing, or production NAV integration.
The caller must acquire independently retained exports in an authorized environment.
"""
import os
from fractions import Fraction
from collections import defaultdict

from . import account_readonly as a, readiness as r
from .account_validation import _shape, _hash, COINS, DEPEG
from .account_ledger import _digest
from .contracts import canonical
from .public_quotes import quote_report, SOURCES

VERSION = "2.5d2.1"
LOCAL_GATE = "OKX_ADVISOR_V25D2_EVIDENCE"
LIVE_GATE = "OKX_ADVISOR_V25D2_LIVE_EVIDENCE"
ASSETS = ("funding","trading","earn","classic")
DIMENSIONS = (*ASSETS,"positions","collateral","liabilities","cash_flows","settlement")
MAX_ACCOUNTS = 16
MAX_ROWS = 128
MAX_PACKAGE = 256_000
CENT = Fraction(1,100)
PACKAGE_KEYS = "mode inventory reconciliation truth certificate revocations quote_batch primary reference roster cutoff_ms"


def consent(allow_local, origin=None, allow_live=False):
    if allow_local is not True or os.environ.get(LOCAL_GATE)!="1":
        a.reject()
    if origin=="okx":
        if allow_live is not True or os.environ.get(LIVE_GATE)!="1":
            a.reject()
    elif origin not in (None,"fixture") or allow_live is not False:
        a.reject()


def _decimal(value, *, signed=False):
    normalized=a.number(value,signed=signed)
    if value!=normalized: a.reject()
    return a.exact(normalized)


def _positive(value):
    n=_decimal(value)
    if n<=0: a.reject()
    return n


def _bounded(value, limit):
    if type(value) is not list or len(value)>limit:
        a.reject()
    return value


def _close(x,y):
    if abs(x-y)>CENT: a.reject()


def _bands(batch, valuation):
    report=quote_report(batch,valuation_ms=valuation)
    if any(s!="normal" for s in report["stablecoins"].values()): a.reject()
    latest={}
    for row in batch["quotes"]:
        if row["observed_ms"]<=valuation:
            latest[row["pair"],row["source"]]=_decimal(row["price"])
    return {coin: (min(p),max(p)) for coin in COINS
            for p in ([latest[coin+"-USD",source] for source in SOURCES],)}


def _valued(rows, bands):
    out={}
    for row in _bounded(rows,MAX_ROWS):
        ccy=a.currency(row["ccy"])
        _shape(row,"ccy amount usd market_usd" if ccy in bands else "ccy amount usd")
        if ccy in out: a.reject()
        amount,usd=_positive(row["amount"]),_positive(row["usd"])
        if ccy=="USD" and amount!=usd: a.reject()
        if ccy in bands:
            lo,hi=bands[ccy]
            # Independently priced market risk is distinct from exchange book
            # USD. Bound market mark by the observed band with a cent of
            # representational rounding, and book mark by the existing
            # normal/depeg sanity envelope, not by another venue's last trade.
            market=_positive(row["market_usd"])
            if not lo*amount-CENT<=market<=hi*amount+CENT: a.reject()
            if not (1-DEPEG)*amount-CENT<usd<(1+DEPEG)*amount+CENT: a.reject()
        out[ccy]=(amount,usd)
    if [x["ccy"] for x in rows]!=sorted(out): a.reject()
    return out


def _sum_usd(rows):
    return sum((x[1] for x in rows.values()),Fraction(0))


def _account(row,valuation,bands,from_ms):
    _shape(row,"scope_tag projection dimensions")
    _hash(row["scope_tag"])
    p=a.validate_projection(row["projection"])
    if p["valuation_ms"]!=valuation or p["trading_ms"]!=valuation or a.equity(p) is None:
        a.reject()
    dims=row["dimensions"]
    if type(dims) is not dict or set(dims)!=set(DIMENSIONS): a.reject()
    _bounded(dims["positions"],MAX_ROWS)
    values={d:_valued(dims[d],bands) for d in (*ASSETS,"collateral","liabilities")}
    assets=values["trading"]; debt=values["liabilities"]
    # Collateral is a subset of existing gross trading assets, never additional equity.
    for ccy,(units,usd) in values["collateral"].items():
        if ccy not in assets or units>assets[ccy][0] or usd>assets[ccy][1]: a.reject()
        # Compare exact rationals in USD; a partial valuation can be a
        # repeating decimal. Only representation rounding is tolerated.
        _close(usd,units*assets[ccy][1]/assets[ccy][0])
        if units==assets[ccy][0] and usd!=assets[ccy][1]: a.reject()
        if ccy in bands:
            gross_market=_positive(next(x["market_usd"] for x in dims["trading"] if x["ccy"]==ccy))
            pledged_market=_positive(next(x["market_usd"] for x in dims["collateral"] if x["ccy"]==ccy))
            if pledged_market>gross_market or (units==assets[ccy][0] and pledged_market!=gross_market): a.reject()
            _close(pledged_market,units*gross_market/assets[ccy][0])
    funding={x["ccy"]:_decimal(x["bal"]) for x in p["funding"] if _decimal(x["bal"])!=0}
    if funding!={k:v[0] for k,v in values["funding"].items()}: a.reject()
    _close(_sum_usd(values["funding"]),_decimal(p["valuation"]["funding"]))
    # Explicit liability rows are the only subtraction; derivative notional/P&L
    # and collateral are not added to exchange-reported net equity.
    zero=(Fraction(0),Fraction(0))
    spot={x["ccy"]:x for x in p["spot"]}
    for ccy in set(spot)|set(assets)|set(debt):
        u_a,usd_a=assets.get(ccy,zero); u_d,usd_d=debt.get(ccy,zero)
        if ccy in assets and ccy in debt:
            if abs(usd_a*u_d-usd_d*u_a)>CENT*(u_a+u_d): a.reject()
            if ccy in bands:
                mark_a=_positive(next(x["market_usd"] for x in dims["trading"] if x["ccy"]==ccy))
                mark_d=_positive(next(x["market_usd"] for x in dims["liabilities"] if x["ccy"]==ccy))
                if abs(mark_a*u_d-mark_d*u_a)>CENT*(u_a+u_d): a.reject()
        net=usd_a-usd_d
        if ccy not in spot:
            a.reject()
        reported=_decimal(spot[ccy]["eqUsd"],signed=True)
        units=u_a-u_d
        if (units==0 and abs(reported)>CENT or units>0 and reported<-CENT or units<0 and reported>CENT
                or units==0 and abs(net)>CENT or units>0 and net<-CENT or units<0 and net>CENT): a.reject()
        _close(net,reported)
        # The normalized scope supports gross trading units minus explicit debt;
        # unexplained derivatives/nonpure balance differences remain blocked.
        if assets.get(ccy,zero)[0]-debt.get(ccy,zero)[0]!=_decimal(spot[ccy]["eq"],signed=True):
            a.reject()
    _close(_sum_usd(assets)-_sum_usd(debt),_decimal(p["trading_equity"],signed=True))
    for d in ("earn","classic"):
        _close(_sum_usd(values[d]),_decimal(p["valuation"].get(d,"0")))
    if dims["positions"]!=p["positions"]: a.reject()
    positions={_digest(x):x["ccy"] for x in p["positions"]}
    settlement={}
    for x in _bounded(dims["settlement"],MAX_ROWS):
        _shape(x,"position_hash ccy")
        ident=_hash(x["position_hash"])
        if ident in settlement: a.reject()
        settlement[ident]=a.currency(x["ccy"])
    if settlement!=positions or list(settlement)!=sorted(settlement): a.reject()
    flows=[]
    for f in _bounded(dims["cash_flows"],MAX_ROWS):
        _shape(f,"id kind transfer_id observed_ms ccy amount usd")
        ident=_hash(f["id"]); t=a.ms(f["observed_ms"])
        ccy=a.currency(f["ccy"]); amount=_decimal(f["amount"],signed=True); usd=_decimal(f["usd"],signed=True)
        if not from_ms<t<=valuation or not amount or not usd or (amount>0)!=(usd>0): a.reject()
        if ccy=="USD" and amount!=usd: a.reject()
        if f["kind"]=="internal": _hash(f["transfer_id"])
        elif f["kind"]!="external" or f["transfer_id"] is not None: a.reject()
        flows.append((ident,f,amount,usd))
    if [x[0] for x in flows]!=sorted(set(x[0] for x in flows)): a.reject()
    gross=sum((_sum_usd(values[d]) for d in ASSETS),Fraction(0))
    _close(gross-_sum_usd(debt),_decimal(p["all_accounts_total"],signed=True))
    return _decimal(p["all_accounts_total"],signed=True),flows


def _manifest(m,mode,valuation,cutoff,bands):
    _shape(m,"origin scope_tag source_hash valuation_ms from_ms available_ms complete accounts")
    if (m["origin"]!=mode["origin"] or m["scope_tag"]!=mode["scope_tag"] or m["complete"] is not True
            or a.ms(m["valuation_ms"])!=valuation or not valuation<=a.ms(m["available_ms"])<=cutoff
            or not 0<valuation-a.ms(m["from_ms"])<=2*3600*1000): a.reject()
    _hash(m["source_hash"])
    accounts={}; flow_ids=set(); transfers=defaultdict(list)
    for row in _bounded(m["accounts"],MAX_ACCOUNTS):
        eq,flows=_account(row,valuation,bands,m["from_ms"])
        tag=row["scope_tag"]
        if tag==mode["scope_tag"]:
            positions=row["projection"]["positions"]
            if mode["account_mode"]=="1" and positions: a.reject()
            side=mode["position_mode"]
            if any(p["posSide"] not in (("net",) if side=="net_mode" else ("long","short") if side=="long_short_mode" else ()) for p in positions):
                a.reject()
        if tag in accounts: a.reject()
        accounts[tag]=eq
        for ident,f,amount,usd in flows:
            if ident in flow_ids: a.reject()
            flow_ids.add(ident)
            if f["kind"]=="internal": transfers[f["transfer_id"]].append((f["ccy"],f["observed_ms"],amount,usd))
    if list(accounts)!=sorted(accounts) or mode["scope_tag"] not in accounts: a.reject()
    for pair in transfers.values():
        if (len(pair)!=2 or pair[0][:2]!=pair[1][:2]
                or pair[0][2]+pair[1][2]!=0 or pair[0][3]+pair[1][3]!=0): a.reject()
    return accounts


def dimension_manifest(primary, quote_batch):
    """Canonical signed dimension digests for a normalized manifest; no signing."""
    out={}
    # Signers must normalize rather than silently accept alternate spellings.
    for row in primary["accounts"]:
        dims=row["dimensions"]
        for d in (*ASSETS,"collateral","liabilities"):
            for value in dims[d]:
                _positive(value["amount"]); _positive(value["usd"])
                if "market_usd" in value: _positive(value["market_usd"])
        for flow in dims["cash_flows"]:
            _decimal(flow["amount"],signed=True); _decimal(flow["usd"],signed=True)
        for position in dims["positions"]:
            for field in ("pos","notionalUsd","upl"):
                _decimal(position[field],signed=True)
            _positive(position["markPx"])
    for d in DIMENSIONS:
        data=[{"scope_tag":x["scope_tag"],"rows":x["dimensions"][d]} for x in primary["accounts"]]
        out[d]={"status":"complete" if any(x["rows"] for x in data) else "verified_empty",
                "evidence_hash":_digest({"version":VERSION,"dimension":d,"valuation_ms":primary["valuation_ms"],"accounts":data})}
    tags=[x["scope_tag"] for x in primary["accounts"] if x["scope_tag"]!=primary["scope_tag"]]
    out["subaccounts"]={"status":"complete" if tags else "verified_empty",
                        "evidence_hash":_digest({"version":VERSION,"dimension":"subaccounts","accounts":tags,"valuation_ms":primary["valuation_ms"]})}
    out["stablecoin_quotes"]={"status":"complete","evidence_hash":_digest(quote_batch)}
    return out


def verify_package(package, *, trust, now_ms):
    """Pure check of concrete inputs and existing signatures. Never grants NAV.

    Internal pure verifier (used during journal replay); it has no IO or gates
    because the caller must already possess the values.
    """
    _shape(package,PACKAGE_KEYS)
    if isinstance(now_ms,bool): a.reject()
    if len(canonical(package))>MAX_PACKAGE: a.reject()
    mode=package["mode"]; cutoff=a.ms(package["cutoff_ms"])
    if mode["account_role"]!="master": a.reject()
    args={k:package[k] for k in ("mode","inventory","reconciliation","truth","certificate","revocations","quote_batch","cutoff_ms")}
    if r.evaluate_readiness(**args,trust=trust,now_ms=now_ms)["status"] not in ("fixture_candidate","signed_candidate_only"):
        a.reject()
    i=package["inventory"]["body"]; recon=package["reconciliation"]["body"]; truth=package["truth"]["body"]
    valuation=a.ms(i["valuation_ms"]); p=package["primary"]; ref=package["reference"]; roster=package["roster"]
    bands=_bands(package["quote_batch"],valuation)
    accounts=_manifest(p,mode,valuation,cutoff,bands)
    other=_manifest(ref,mode,valuation,cutoff,bands)
    _shape(roster,"origin scope_tag source_hash valuation_ms available_ms complete accounts")
    if (roster["origin"]!=mode["origin"] or roster["scope_tag"]!=mode["scope_tag"] or roster["complete"] is not True
            or a.ms(roster["valuation_ms"])!=valuation or not valuation<=a.ms(roster["available_ms"])<=truth["available_ms"]
            or roster["accounts"]!=list(accounts) or list(accounts)!=list(other)
            or p["from_ms"]!=ref["from_ms"] or p["available_ms"]>i["available_ms"] or ref["available_ms"]>recon["available_ms"]
            or len({_hash(x["source_hash"]) for x in (p,ref,roster)})!=3): a.reject()
    # Each underlying normalized dimension and economic amount is checked,
    # not just a signed label. Compare by account, not net across accounts.
    for x,y in zip(p["accounts"],ref["accounts"]):
        if x["dimensions"]!=y["dimensions"]: a.reject()
        # Require matching underlying normalized account projection, apart
        # from the separately cross-checked top-level total within one cent.
        if any(x["projection"][k]!=y["projection"][k] for k in x["projection"] if k!="all_accounts_total"):
            a.reject()
    if sum(abs(accounts[tag]-other[tag]) for tag in accounts)>CENT: a.reject()
    error=sum(accounts.values())-sum(other.values())
    if (_decimal(recon["equity_error_usd"],signed=True)!=error
            or i["snapshot_hash"]!=_digest(p) or i["dimensions"]!=dimension_manifest(p,package["quote_batch"])
            or recon["evidence_hash"]!=_digest(ref) or truth["evidence_hash"]!=_digest(roster)): a.reject()
    return {"version":VERSION,"status":"fixture_evidence_candidate" if mode["origin"]=="fixture" else "signed_evidence_candidate_only",
            "accounts_checked":len(accounts),"dimensions_checked":len(r.DIMENSIONS),
            "real_nav_authorized":False,"reconciliation_changed":False,"decision_status":"wait_for_data"}


def validate_evidence(package, *, trust, now_ms, allow_local=False, allow_live=False):
    """Explicit local-only validation; never reads files or credentials."""
    consent(allow_local)
    try:
        consent(allow_local,package["mode"]["origin"],allow_live)
        return verify_package(package,trust=trust,now_ms=now_ms)
    except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError,RecursionError):
        return {"version":VERSION,"status":"blocked","real_nav_authorized":False,
                "reconciliation_changed":False,"decision_status":"wait_for_data"}
