"""V2.5c-3 offline validation contracts. No transport or live attestation.

Only synthetic price/label evidence is admitted here. A hash binds a fixture
split, not independent authenticity. No result can mutate reconciliation or
authorize real NAV. Private archive access is local and explicitly gated.
"""
from collections import Counter
from fractions import Fraction
import os

from .account_readonly import exact, number, ms, currency
from .account_ledger import _digest
from .personal_research import _archive, _market, _cutoff_ms, _reject, FRESH_MS
from .contracts import Market, Origin

VERSION = "2.5c3.0"
COINS = ("USDT", "USDC")
SOURCES = ("fixture_direct_a", "fixture_direct_b")
QUOTE_AGE_MS = 60_000
QUOTE_SKEW_MS = 10_000
DEPEG = Fraction(1, 100)
DIVERGENCE = Fraction(1, 200)
CENTS = (0, 1, 10, 100)
BPS = (0, 1, 10)
WINDOWS = (0, 10, 100, 500, 2000)
MAX_CASES = 64
MAX_LEGS = 32


def _shape(value, keys):
    if type(value) is not dict or set(value) != set(keys.split()):
        _reject()


def _decimal(value, *, signed=True):
    return exact(number(value, signed=signed))


def _rows(value, maximum):
    if type(value) is not list or len(value) > maximum:
        _reject()
    return value


def _hash(value):
    if type(value) is not str or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        _reject()
    return value


def _quotes(quotes, valuation_ms, cutoff_ms, *, origin="fixture", sources=SOURCES):
    """Strict fixed two-slot direct USD quote contract; no account-selected scope."""
    ms(valuation_ms); ms(cutoff_ms)
    if valuation_ms > cutoff_ms:
        _reject()
    observations = {}
    for q in _rows(quotes, 4):
        _shape(q, "origin source pair price observed_ms received_ms")
        if (q["origin"] != origin or type(q["origin"]) is not str
                or type(q["pair"]) is not str or q["pair"] not in tuple(c+"-USD" for c in COINS)
                or type(q["source"]) is not str or q["source"] not in sources):
            _reject()
        t, r = ms(q["observed_ms"]), ms(q["received_ms"])
        price = _decimal(q["price"], signed=False)
        key = (q["pair"][:-4], q["source"])
        if not 0 < price <= 10 or not t <= r <= cutoff_ms or t > valuation_ms or key in observations:
            _reject()
        observations[key] = (price, t, r)
    result = {}
    for coin in COINS:
        entries = [observations.get((coin, source)) for source in sources]
        if any(e is None or valuation_ms-e[1] > QUOTE_AGE_MS or e[2]-e[1] > QUOTE_AGE_MS for e in entries):
            result[coin] = ("unknown", None)
            continue
        a,b = entries
        lo,hi = sorted((a[0],b[0]))
        if abs(a[1]-b[1]) > QUOTE_SKEW_MS:
            result[coin] = ("unknown", None)
        elif max(abs(lo-1), abs(hi-1)) >= DEPEG:
            # One current source indicating stress is enough to block.
            result[coin] = ("depeg", (lo,hi))
        elif hi-lo >= DIVERGENCE:
            result[coin] = ("disagreement", None)
        else:
            result[coin] = ("normal", (lo,hi))
    return result


def stablecoin_report(quotes, *, valuation_ms, cutoff_ms):
    """Public fixed-universe fixture diagnostics, no account access."""
    return {c:status for c,(status,_) in _quotes(quotes,valuation_ms,cutoff_ms).items()}


def _decimal_string(value):
    """Exact finite decimal from sums/products of bounded decimal inputs.

    Avoid Decimal context rounding and exponent or rational-slash notation.
    The denominator of a decimal-only arithmetic result has only factors 2/5.
    """
    numerator,denominator=value.numerator,value.denominator
    twos=fives=0
    while denominator%2==0:
        denominator//=2; twos+=1
    while denominator%5==0:
        denominator//=5; fives+=1
    if denominator!=1:
        _reject()
    scale=max(twos,fives)
    digits=str(abs(numerator)*2**(scale-twos)*5**(scale-fives)).zfill(scale+1)
    if scale:
        digits=digits[:-scale]+"."+digits[-scale:]
        digits=digits.rstrip("0").rstrip(".")
    return ("-" if numerator<0 else "")+digits


def collateral_report(components, quotes, *, valuation_ms, cutoff_ms):
    """Synthetic independent inventory exercise, not evidence of completeness.

    Report coverage separately for collateral and liabilities, value collateral
    at the lower observed USD price and liabilities at the higher price; do not
    net liabilities away or treat a depegged/disputed quote as verified.
    Report a separate scenario floor at USD 1 for priced stablecoin debt,
    without asserting parity or valuing any otherwise uncovered component.
    """
    prices=_quotes(quotes,valuation_ms,cutoff_ms)
    totals={role:{"valued":0,"uncovered":0,"usd_value":Fraction(0),"face_floor":Fraction(0)}
            for role in ("collateral","liability")}
    seen=set()
    for row in _rows(components,256):
        _shape(row,"origin role ccy amount")
        role,ccy=row["role"],currency(row["ccy"])
        if (type(row["origin"]) is not str or row["origin"]!="fixture"
                or type(role) is not str or role not in totals or (role,ccy) in seen):
            _reject()
        seen.add((role,ccy))
        amount=_decimal(row["amount"],signed=False)
        if amount<=0:
            _reject()
        band=(Fraction(1),Fraction(1)) if ccy=="USD" else (
            prices[ccy][1] if ccy in COINS and prices[ccy][0]=="normal" else None)
        if band is None:
            totals[role]["uncovered"]+=1
        else:
            totals[role]["valued"]+=1
            totals[role]["usd_value"]+=amount*band[0 if role=="collateral" else 1]
            if role=="liability":
                totals[role]["face_floor"]+=amount*(max(band[1],Fraction(1)) if ccy in COINS else band[1])
    # Values are exact finite decimal strings, synthetic priced components only.
    # The separate floor is a stress scenario, not a quote or adequacy proof.
    roles={k:{"valued_components":x["valued"],"uncovered_components":x["uncovered"],
              "observed_component_value_usd":_decimal_string(x["usd_value"]) if x["valued"] else None}
           for k,x in totals.items()}
    debt=totals["liability"]
    roles["liability"]["face_floor_component_value_usd"]=(
        _decimal_string(debt["face_floor"]) if debt["valued"] else None)
    return {"origin":"fixture","inventory_completeness":"unverified","roles":roles,
            "real_nav_authorized":False}


def _coverage(snapshot, scopes, prices):
    """Partial coverage only. Existing projection cannot prove margin/liability data."""
    unknown_assets = nonpure = liabilities = uncovered_settlement = 0
    stable_assets = unverified_usd = 0
    funding_low = funding_high = Fraction(0)
    funding_priced = True
    def price(ccy):
        # Exact USD numeraire only; stablecoins never implicitly equal USD.
        if ccy == "USD":
            return Fraction(1),Fraction(1)
        if ccy in COINS and prices[ccy][0] == "normal":
            return prices[ccy][1]
        return None
    for x in snapshot["funding"]:
        units=exact(x["bal"])
        if not units:
            continue
        ccy=x["ccy"]
        band=price(ccy)
        if ccy in COINS: stable_assets+=1
        if band is None:
            funding_priced=False
            unverified_usd+=1
            if ccy in COINS or (ccy+"-USDT",Market.SPOT) not in scopes:
                unknown_assets+=1
        else:
            funding_low+=units*band[0]; funding_high+=units*band[1]
    for x in snapshot["spot"]:
        ccy=x["ccy"]
        cash,units,usd=(exact(x[k]) for k in ("cashBal","eq","eqUsd"))
        spot=None if x["spotBal"] is None else exact(x["spotBal"])
        if not any((cash,units,usd,spot)):
            continue
        if min(cash,units,usd)<0:
            liabilities+=1
        if ccy=="USD":
            if cash!=units or units!=usd or min(cash,units,usd)<0 or (spot is not None and spot!=cash):
                nonpure+=1; unknown_assets+=1; unverified_usd+=1
            continue
        if ccy in COINS: stable_assets+=1
        if not (spot is not None and spot==cash==units>0 and usd>0):
            # Counts overlap intentionally: unsupported nonpure balances
            # also have unknown coverage and an unverified USD valuation.
            nonpure+=1; unknown_assets+=1; unverified_usd+=1
            continue
        if ccy in COINS:
            band=price(ccy)
            if band is None or not band[0]*units-Fraction(1,100)<=usd<=band[1]*units+Fraction(1,100):
                unknown_assets+=1; unverified_usd+=1
        else:
            unverified_usd+=1
            if (ccy+"-USDT",Market.SPOT) not in scopes:
                unknown_assets+=1
    for x in snapshot["positions"]:
        if (x["instType"]!="SWAP" or (x["instId"],Market.SWAP) not in scopes
                or price(x["ccy"]) is None or price(x["instId"].split("-")[1]) is None):
            uncovered_settlement+=1
    funding_disagreement=(funding_priced and not
        funding_low-Fraction(1,100)<=exact(snapshot["valuation"]["funding"])<=funding_high+Fraction(1,100))
    # The V2.5c-1 projection has no explicit liability/collateral/margin ledger.
    # A quoted settlement asset does NOT certify margin adequacy or borrowings.
    full=(not (unknown_assets or nonpure or liabilities or uncovered_settlement
               or unverified_usd or snapshot["positions"] or not funding_priced or funding_disagreement))
    return {"asset_quote_coverage":"partial_or_unknown" if not full else "fixture_components_covered",
            "unknown_asset_components":unknown_assets,"unverified_usd_valuation_components":unverified_usd,
            "nonpure_components":nonpure,
            "negative_equity_components":liabilities,"stablecoin_components":stable_assets,
            "uncovered_settlement_positions":uncovered_settlement,
            "funding_valuation_consistency":"unknown" if not funding_priced else
                "mismatch" if funding_disagreement else "within_fixture_band",
            "collateral_coverage":"unverified","liability_coverage":"unverified"}


def validate_archive(store, ledger, quotes, *, allow_local_archive=False):
    """Local-only projection; one verified snapshot; no real price admission."""
    if (allow_local_archive is not True or os.environ.get("OKX_ADVISOR_V25C3_VALIDATION")!="1"):
        _reject()
    market,scopes,valid=_market(ledger)
    cutoff=_cutoff_ms(market)
    with _archive(store,allow_local_archive) as (_,(_,_,rows,_,_)):
        if not rows:
            _reject()
        c=rows[-1]["capture"]; p=c["snapshot"]
        if ((c["origin"]=="fixture")!=(market.origin==Origin.FIXTURE) or c["received_ms"]>cutoff
                or p["valuation_ms"]>cutoff):
            _reject()
        if c["origin"]=="okx" and quotes:
            _reject()  # never mix synthetic FX with actual account evidence
        prices=_quotes(quotes,p["valuation_ms"],cutoff)
        if not valid:
            scopes=set()
        coverage=_coverage(p,scopes,prices)
        fresh=0<=cutoff-c["received_ms"]<=FRESH_MS
        if (not fresh or not valid or c["origin"]!="fixture"
                or not rows[-1]["report"]["equity_cross_checked"]
                or any(exact(p["valuation"].get(k,"0"))!=0 for k in ("earn","classic"))):
            coverage["asset_quote_coverage"]="partial_or_unknown"
    return {"version":VERSION,"origin":c["origin"],"fresh":fresh,
            "stablecoins":{k:v[0] for k,v in prices.items()}, "coverage":coverage,
            "market_valid":valid,"decision_status":"wait_for_data",
            "nav_certification":"not_authorized","real_nav_authorized":False,
            "reconciliation_changed":False,"risk_increase_authorized":False,
            "account_network_calls":0,"external_model_calls":0,"real_orders":0,"emails_sent":0}


def _case(case):
    """Each fixture has separately supplied labels; type/size/time contracts."""
    _shape(case,"origin id as_of_ms available_ms reported reference equity_valid funding trading truth_pairs quotes stablecoin_truth")
    if type(case["origin"]) is not str or case["origin"]!="fixture":
        _reject()
    ident=_hash(case["id"])
    t,r=ms(case["as_of_ms"]),ms(case["available_ms"])
    if r<t or type(case["equity_valid"]) is not bool:
        _reject()
    reported,reference=(_decimal(case[k]) for k in ("reported","reference"))
    if reference<=0:
        _reject()
    def legs(name):
        result=[]
        for x in _rows(case[name],MAX_LEGS):
            _shape(x,"ccy delta ts")
            d=_decimal(x["delta"]); ts=ms(x["ts"])
            if not d or not t-7_200_000<=ts<=t:
                _reject()
            result.append((currency(x["ccy"]),d,ts))
        return result
    f,g=legs("funding"),legs("trading")
    truth=set()
    for pair in _rows(case["truth_pairs"],MAX_LEGS):
        if (type(pair) is not list or len(pair)!=2 or any(type(i) is not int for i in pair)
                or not 0<=pair[0]<len(f) or not 0<=pair[1]<len(g)):
            _reject()
        i,j=pair
        if any(i==a or j==b for a,b in truth) or f[i][:2]!=(g[j][0],-g[j][1]):
            _reject()
        truth.add((i,j))
    statuses=stablecoin_report(case["quotes"],valuation_ms=t,cutoff_ms=r)
    labels=case["stablecoin_truth"]
    _shape(labels,"USDT USDC")
    if any(type(v) is not str or v not in ("normal","depeg") for v in labels.values()):
        _reject()
    return ident,t,r,reported,reference,case["equity_valid"],f,g,truth,statuses,labels


def _dataset(cases):
    rows=[_case(x) for x in _rows(cases,MAX_CASES)]
    if (len(rows)<2 or len({x[0] for x in rows})!=len(rows)
            or len({x[1] for x in rows})!=len(rows)):
        _reject()
    # Both classes, plus at least one labelled pair and nonpair opportunity.
    if ({x[5] for x in rows}!={True,False} or not any(x[8] for x in rows)
            or not any(len(x[6])*len(x[7])>len(x[8]) for x in rows)
            or any({x[10][coin] for x in rows}!={"normal","depeg"} for coin in COINS)):
        _reject()
    return rows


def _pairs(f,g,window):
    edges={(i,j) for i,x in enumerate(f) for j,y in enumerate(g)
           if x[:2]==(y[0],-y[1]) and abs(x[2]-y[2])<=window}
    fc,tc=Counter(i for i,j in edges),Counter(j for i,j in edges)
    return {(i,j) for i,j in edges if fc[i]==tc[j]==1}


def _score(rows,cents,bps,window):
    eq_errors=transfer_fp=transfer_fn=stable_errors=0
    for _,_,_,reported,reference,label,f,g,truth,statuses,labels in rows:
        diff=abs(reported-reference)
        accepted=reported>0 and diff*100<=cents and diff*10000<=reference*bps
        eq_errors+=accepted!=label
        predicted=_pairs(f,g,window)
        transfer_fp+=len(predicted-truth); transfer_fn+=len(truth-predicted)
        stable_errors+=sum(statuses[c]!=labels[c] for c in COINS)
    return {"equity_errors":eq_errors,"transfer_false_pairs":transfer_fp,
            "transfer_missed_pairs":transfer_fn,"stablecoin_errors":stable_errors}


def freeze_calibration(training, *, holdout_commitment):
    """Select a bounded candidate using only training; precommit held-out bytes."""
    _hash(holdout_commitment)
    rows=_dataset(training)
    choices=[]
    for cents in CENTS:
        for bps in BPS:
            for window in WINDOWS:
                if not any(_score(rows,cents,bps,window).values()):
                    choices.append((cents,bps,window))
    selected=list(min(choices)) if choices else None
    return {"version":VERSION,"training_digest":_digest(training),
            "holdout_commitment":holdout_commitment,"candidate":selected}


def evaluate_holdout(training, holdout, plan):
    """Recompute frozen plan; never refit on holdout; no production approval."""
    _shape(plan,"version training_digest holdout_commitment candidate")
    if type(plan["version"]) is not str or plan["version"]!=VERSION:
        _reject()
    _hash(plan["training_digest"])
    commitment=_hash(plan["holdout_commitment"])
    candidate=plan["candidate"]
    if candidate is not None and (type(candidate) is not list or len(candidate)!=3
            or any(type(x) is not int for x in candidate)
            or any(x not in grid for x,grid in zip(candidate,(CENTS,BPS,WINDOWS)))):
        _reject()
    frozen=freeze_calibration(training,holdout_commitment=commitment)
    tr,te=_dataset(training),_dataset(holdout)
    if frozen!=plan or _digest(holdout)!=commitment:
        _reject()
    train_end=max(x[2] for x in tr)
    if ({x[0] for x in tr}&{x[0] for x in te} or train_end>=min(x[1] for x in te)
            or any(leg[2]<=train_end for x in te for leg in x[6]+x[7])
            or any(q["observed_ms"]<=train_end for case in holdout for q in case["quotes"])):
        _reject()
    candidate=frozen["candidate"]
    errors=None if candidate is None else _score(te,*candidate)
    passed=errors is not None and not any(errors.values())
    return {"version":VERSION,"fixture_holdout_passed":passed,"errors":errors,
            "training_cases":len(tr),"holdout_cases":len(te),
            "independent_truth_verified":False,"certified_tolerance":None,
            "certified_transfer_window_ms":None,"real_nav_authorized":False,
            "reconciliation_changed":False}


def fixture_commitment(cases):
    """Canonical dataset hash; must be retained independently before fitting."""
    _dataset(cases)
    return _digest(cases)
