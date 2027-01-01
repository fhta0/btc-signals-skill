"""V2.5c-2 private archive research. No capture, execution, mail or private prompt.

Public market model stages are the existing V2.2c pipeline; private account,
strategy, risk and challenge stages use deterministic local rules. No claim
that local rules are LLMs or that either arm improves investment performance.
"""
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from fractions import Fraction
import os

from .account_ledger import AccountLedger
from .account_readonly import exact
from .agents import RunPolicy, run_agents, _coverage, _claims_for_gate
from .contracts import Kind, Market, Origin, Status, utc
from .evidence import EvidenceLedger, publication_gate

VERSION = "2.5c2.0"
_ERROR = "Private research rejected operation"
# Predeclared public universe, never inferred from holdings. Other instruments
# may appear in the archive but cannot silently be treated as covered.
UNIVERSE = frozenset((base+suffix, market) for base in ("BTC","ETH")
                     for suffix,market in (("-USDT",Market.SPOT),("-USDT-SWAP",Market.SWAP)))
FRESH_MS = 75*60*1000


def _reject():
    raise ValueError(_ERROR)


def _archive(store, allow_local_archive):
    # This gate covers reading existing local account records even for fixtures.
    # It does not enable exchange access or construct an adapter.
    if (allow_local_archive is not True or os.environ.get("OKX_ADVISOR_V25C2_LOCAL_RESEARCH") != "1"
            or type(store) is not AccountLedger):
        _reject()
    return store._read()


def _market(ledger):
    if type(ledger) is not EvidenceLedger:
        _reject()
    try:
        ledger.__post_init__()
        for e in ledger.entries:
            e.envelope.__post_init__()
        scopes={(e.envelope.instrument,e.envelope.market_type) for e in ledger.entries}
        # Canonical public input has exactly one item per kind/scope. No caller
        # IDs, custom universe or account-selected instruments in model prompt.
        if not scopes or not scopes <= UNIVERSE:
            _reject()
        identities=[(e.envelope.instrument,e.envelope.market_type,e.envelope.kind) for e in ledger.entries]
        sealed=EvidenceLedger.seal("v25c2-public-market",ledger.cutoff_utc,ledger.origin,
                                  [e.envelope for e in ledger.entries])
        valid=(len(set(identities))==len(identities) and _coverage(sealed)
               and publication_gate(sealed,_claims_for_gate(sealed))=="research_only")
        return sealed,scopes,valid
    except (ValueError,TypeError,AttributeError,KeyError,ArithmeticError):
        raise ValueError(_ERROR) from None


def _cutoff_ms(ledger):
    delta=utc(ledger.cutoff_utc)-datetime(1970,1,1,tzinfo=timezone.utc)
    return (delta.days*86400+delta.seconds)*1000+delta.microseconds//1000


def _account(row, chain, cutoff, scopes):
    """Fixed-size local-only projection. No currency/instrument IDs in result."""
    p=row["capture"]["snapshot"]
    r=row["report"]
    eq=chain[3]
    current=(0<=cutoff-row["capture"]["received_ms"]<=FRESH_MS
             and row["capture"]["snapshot"]["valuation_ms"]<=cutoff)
    relevant=set()
    unsupported=False
    for x in p["funding"]:
        if exact(x["bal"]) and x["ccy"]!="USD":
            relevant.add((x["ccy"]+"-USDT",Market.SPOT))
    for x in p["spot"]:
        if x["spotBal"] is None and (exact(x["cashBal"]) or exact(x["eq"])):
            # cash/equity is not a verified pure spot balance.
            if x["ccy"]!="USD":
                unsupported=True
        elif x["spotBal"] is not None and exact(x["spotBal"]) and x["ccy"]!="USD":
            relevant.add((x["ccy"]+"-USDT",Market.SPOT))
        if x["ccy"]!="USD" and (exact(x["cashBal"]) or exact(x["eq"])):
            relevant.add((x["ccy"]+"-USDT",Market.SPOT))
    for x in p["positions"]:
        if x["instType"]=="SWAP":
            relevant.add((x["instId"],Market.SWAP))
        else:
            unsupported=True
    covered=not unsupported and relevant<=scopes
    gross=sum((abs(exact(x["notionalUsd"])) for x in p["positions"]),Fraction(0))
    exposure="unknown"
    if current and eq is not None and eq>0:
        ratio=gross/eq
        exposure=("none" if not gross else "below_equity" if ratio<1
                  else "one_to_two" if ratio<2 else "two_or_more")
    # Local partial concentration indicator, NOT portfolio or pure spot
    # concentration. Exclude USD from the risk-asset numerator (not from
    # total positive trading equity), and avoid both tiny trading subaccounts
    # and offsetting liabilities inflating a single positive component.
    positives=[(x["ccy"],exact(x["eqUsd"])) for x in p["spot"] if exact(x["eqUsd"])>0]
    concentration="unknown"
    if current and eq is not None and eq>0:
        denominator=max(eq,sum((value for _,value in positives),Fraction(0)))
        largest_non_usd=max((value for ccy,value in positives if ccy!="USD"),default=Fraction(0))
        concentration="above_half" if 2*largest_non_usd>denominator else "at_most_half"
    drawdown=maximum_drawdown="unknown"
    # Use exact internally replayed chain, not rounded display. Track both
    # current and historical maximum; a recovery does not erase a breach.
    def band(dd):
        return ("breach" if dd>=Fraction(1,5) else "critical" if dd>=Fraction(15,100)
                  else "warning" if dd>=Fraction(1,10) else "below_warning")
    if current and chain[0] is not None and r["origin"]=="fixture" and r["flow_verified"]:
        drawdown=band((chain[1]-chain[0])/chain[1])
        maximum_drawdown=band(chain[2])
    return {"origin":r["origin"],"fresh":current,"equity":"unknown" if not current or eq is None else
            "nonpositive" if eq<=0 else "positive_cross_checked",
            "gross_contract_exposure":exposure,"positive_trading_equity_concentration":concentration,
            "drawdown":drawdown,"maximum_drawdown":maximum_drawdown,"cashflow_verified":current and r["flow_verified"],
            "market_coverage":"covered" if covered and current else "incomplete"}


def _regime(ledger, valid):
    if not valid:
        return {"regime":"unknown","funding_pressure":"unknown","conflicting_frames":True}
    signs=set()
    for e in ledger.entries:
        if e.envelope.kind in (Kind.CANDLE_15M,Kind.CANDLE_1H,Kind.CANDLE_4H):
            h=exact(dict(e.envelope.values)["macd_histogram"])
            signs.add((h>0)-(h<0))
    conflict=1 in signs and -1 in signs
    regime=("mixed" if conflict else "upward" if signs=={1} else
            "downward" if signs=={-1} else "range_or_uncertain")
    funding=[abs(exact(dict(e.envelope.values)["funding_rate"])) for e in ledger.entries
             if e.envelope.kind==Kind.FUNDING and e.envelope.status==Status.OK]
    return {"regime":regime,"funding_pressure":"elevated" if any(v>=Fraction(1,1000) for v in funding)
            else "below_threshold" if funding else "not_applicable","conflicting_frames":conflict}


def _public_model(ledger, valid, mode, *, policy, adapter, budget, allow_paid_public_model):
    if type(allow_paid_public_model) is not bool:
        _reject()
    policy=RunPolicy() if policy is None else policy
    if type(policy) is not RunPolicy:
        _reject()
    if allow_paid_public_model:
        from .provider import OpenAIResponsesAdapter
        from .provider_budget import PersistentBudget
        if (os.environ.get("OKX_ADVISOR_V25C2_PUBLIC_MODEL")!="1" or ledger.origin!=Origin.PUBLIC
                or type(adapter) is not OpenAIResponsesAdapter or type(budget) is not PersistentBudget
                or not adapter.authorized(policy,budget)):
            _reject()
    elif adapter is not None or budget is not None or policy.allow_external:
        _reject()
    result={"status":"not_run","kind":"disabled","stages":0,"unresolved":False,"external_model_calls":0,
            "input_tokens":0,"output_tokens":0,"reserved_cost_usd":"0",
            "run_budget_usd":"0","max_planned_reservation_usd":"0",
            "thesis":None,"challenge":None,"scenarios":None,"cited_public_envelopes":0,
            "reason":"model_disabled" if valid else "data_gate"}
    if not valid:
        return result
    if ledger.origin==Origin.PUBLIC and not allow_paid_public_model:
        return result
    # The only arguments here come from the independent PUBLIC/fixture ledger
    # and explicit provider/budget configuration. No account projection or ID.
    out=run_agents(ledger,mode=mode,adapter=adapter,policy=policy,budget=budget)
    stages=out["stages"]
    # Semantic disagreement is meaningful only for a completed, validated
    # pipeline. Execution/validation failure is a separate hard data gate.
    unresolved=(out["decision_status"]=="research_only" and
                any(s.get("output",{}).get("unresolved",False) for s in stages))
    final=stages[-1].get("output",{}) if stages and out["decision_status"]=="research_only" else {}
    with localcontext() as ctx:
        ctx.prec=60
        planned=(policy.cost(policy.max_input_tokens,policy.max_output_tokens)*(4 if mode=="team" else 1)
                 if allow_paid_public_model else Decimal(0))
    return {**result,"status":out["decision_status"],"kind":"public_model" if allow_paid_public_model else "fixture_model",
            "stages":len(stages),"unresolved":unresolved,"external_model_calls":out["external_model_calls"],
            "input_tokens":out["input_tokens"],"output_tokens":out["output_tokens"],
            "reserved_cost_usd":out["reserved_cost_usd"],"run_budget_usd":format(policy.budget_usd,"f"),
            "max_planned_reservation_usd":format(planned,"f"),
            "thesis":final.get("thesis"),"challenge":final.get("challenge"),"scenarios":final.get("scenarios"),
            "reason":out["reason"],
            "cited_public_envelopes":len({claim["evidence_id"] for claim in final.get("claims",[])})}


def _fuse(account, market, model, valid, mode):
    # Deterministic local analyst, strategy, risk and adversarial checklist.
    # Only a fixed set of labels can leave this function. No order instructions.
    concerns=[]
    if not valid: concerns.append("market_data_incomplete")
    if not account["fresh"]: concerns.append("account_stale")
    if account["market_coverage"]!="covered": concerns.append("holding_coverage_incomplete")
    if account["equity"]!="positive_cross_checked": concerns.append("equity_unverified")
    if account["drawdown"]=="unknown" or not account["cashflow_verified"]: concerns.append("nav_or_flow_unknown")
    if account["drawdown"] in ("warning","critical","breach"): concerns.append("drawdown_alert")
    if account["maximum_drawdown"]=="breach": concerns.append("historical_drawdown_breach")
    if account["gross_contract_exposure"] in ("unknown","two_or_more"): concerns.append("exposure_review")
    if model["kind"]!="disabled" and model["status"]!="research_only":
        concerns.append("model_execution_incomplete")
    caution=[]
    if market["conflicting_frames"]: caution.append("timeframe_conflict")
    if market["funding_pressure"]=="elevated": caution.append("funding_cost_uncertainty")
    if account["positive_trading_equity_concentration"]=="above_half": caution.append("concentration_review")
    if model["kind"]!="disabled" and model["status"]=="research_only" and model["unresolved"]:
        caution.append("model_disagreement")
    if ((model["thesis"]=="trend_continuation" and market["regime"] in ("mixed","range_or_uncertain"))
            or (model["thesis"]=="range_bound" and market["regime"] in ("upward","downward"))):
        caution.append("model_rule_disagreement")
    if mode=="team": concerns.extend(caution)
    # All modes retain the same hard data/risk gate. Single is a blinded
    # baseline without extra counterargument; never authorizes risk increase.
    status="wait_for_data" if any(x in concerns for x in ("market_data_incomplete","account_stale",
            "holding_coverage_incomplete","equity_unverified","nav_or_flow_unknown","model_execution_incomplete")) else (
            "risk_review" if concerns else "research_only")
    strategy={"hypothesis":market["regime"],"horizon_hours":4,
              "alternatives":["trend_continuation","range_bound","trend_reversal"],
              "public_model_thesis":model["thesis"],
              "status":"abstain" if status!="research_only" else "hypothesis_only"}
    return {"version":VERSION,"mode":mode,"account":account,"market":market,"model":model,
            "strategy":strategy,"risk":{"status":status,"concerns":concerns,"drawdown_target_percent":20},
            "challenger":{"status":"evaluated" if mode=="team" else "baseline_not_run",
                          "concerns":caution if mode=="team" else []},
            "decision_status":status,"risk_increase_authorized":False,"real_orders":0,
            "account_network_calls":0,"emails_sent":0,"private_data_sent_to_model":False,
            "investment_performance_measured":False}


def research_archive(store, ledger, *, allow_local_archive=False, mode="team",
                     allow_paid_public_model=False, policy=None, adapter=None,budget=None):
    """Return a local minimal report from one immutable, committed archive view.

    Live account access is not a capability here. Paid model gate is separately
    explicit, and permits only a predeclared public ledger via existing adapter.
    No IO under the archive read transaction after projecting the account.
    """
    if (type(mode) is not str or mode not in ("single","team")
            or type(allow_paid_public_model) is not bool):
        _reject()
    market,scopes,valid=_market(ledger)
    cutoff=_cutoff_ms(market)
    with _archive(store,allow_local_archive) as (_watermark,(_salt,_tail,rows,chain,_size)):
        if not rows:
            _reject()
        row=rows[-1]
        if ((row["capture"]["origin"]=="fixture")!=(market.origin==Origin.FIXTURE)
                or row["capture"]["received_ms"]>cutoff):
            _reject()
        account=_account(row,chain,cutoff,scopes)
    model=_public_model(market,valid,mode,policy=policy,adapter=adapter,budget=budget,
                        allow_paid_public_model=allow_paid_public_model)
    return _fuse(account,_regime(market,valid),model,valid,mode)


def evaluate_archive_fixture(store, ledger, *, allow_local_archive=False):
    """Paired same snapshot, no provider, zero budget; no P&L/outcome claims."""
    market,scopes,valid=_market(ledger)
    if market.origin!=Origin.FIXTURE:
        _reject()
    with _archive(store,allow_local_archive) as (_watermark,(_salt,_tail,rows,chain,_size)):
        if not rows or rows[-1]["capture"]["origin"]!="fixture" or rows[-1]["capture"]["received_ms"]>_cutoff_ms(market):
            _reject()
        account=_account(rows[-1],chain,_cutoff_ms(market),scopes)
    regime=_regime(market,valid)
    arms={}
    for mode in ("single","team"):
        report=_fuse(account,regime,_public_model(market,valid,mode,policy=None,adapter=None,
                      budget=None,allow_paid_public_model=False),valid,mode)
        arms[mode]={"status":report["decision_status"],"concerns":len(report["risk"]["concerns"]),
                    "validated_model_stages":report["model"]["stages"],"risk_increase_authorized":False,
                    "external_model_calls":0,"cost_usd":"0"}
    return {"version":VERSION,"origin":"fixture","arms":arms,"same_snapshot":True,
            "investment_performance_measured":False,"limitations":["synthetic_safety_only","no_forward_outcomes"]}
