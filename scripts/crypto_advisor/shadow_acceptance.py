"""V2.5d-3 independent attestation + hourly shadow acceptance (no NAV grant).

No model, email, trading, credential access or automatic scheduling.
All external evidence is caller supplied; signers and checkpoint custody
are independently provisioned, not asserted to be authentic by software.
"""
from . import account_readonly as a, evidence_validation as e, readiness as r, evidence_journal as j
from .account_validation import _shape, _hash, QUOTE_AGE_MS, QUOTE_SKEW_MS, DIVERGENCE, COINS
from .account_ledger import _digest
from .contracts import canonical
from .shadow_collection import VERSION, HOUR, WINDOW, GATE, consent, validate_capture, validate_replay
import os
from .checkpoint_custody import CheckpointVault

ROLES=("collection_reference","configuration","price_a","price_b")
SOURCES=("independent_a","independent_b")
MAX_HOURS=24
MAX_FRAME=1_000_000
MAX_CURRENCIES=128


def _trust(trust,evidence_trust):
    if type(trust) is not dict or set(trust)!=set(ROLES): a.reject()
    for v in trust.values(): _hash(v)
    if len(set(trust.values())|set(evidence_trust.values()))!=len(ROLES)+len(evidence_trust): a.reject()


def _signed(env,role,trust,package,valuation,at,fields):
    body=r._signed(env,role,trust)
    _shape(body,"version role origin scope_tag package_hash valuation_ms available_ms "+fields)
    ready=max(a.ms(package["certificate"]["body"]["available_ms"]),a.ms(package["revocations"]["body"]["available_ms"]))
    if (body["version"]!=VERSION or body["origin"]!=package["mode"]["origin"]
            or body["scope_tag"]!=package["mode"]["scope_tag"] or body["package_hash"]!=_digest(package)
            or a.ms(body["valuation_ms"])!=valuation or not max(valuation,ready)<=a.ms(body["available_ms"])<=at): a.reject()
    return body


def _positions_mode(mode,positions):
    if mode["account_mode"]=="1" and positions: a.reject()
    allowed={"net_mode":("net",),"long_short_mode":("long","short"),"":()}[mode["position_mode"]]
    if any(p["posSide"] not in allowed for p in positions): a.reject()


def _expected_flows(bills,flows):
    # V2.5c1 verifies within-account paired transfers and balance continuity.
    # For this slice only USD flow legs can be independently compared without
    # historical FX evidence; unsupported cross-account flow patterns fail closed.
    expected={}
    for b in bills:
        if b["source"]=="funding" and b["type"] in ("1","2","130","131"):
            kind="external" if b["type"] in ("1","2") else "internal"
        elif b["source"]=="trading" and b["type"]=="1": kind="internal"
        else: continue
        if b["ccy"]!="USD": a.reject()
        expected[b["id"]]=(kind,b["ts"],b["ccy"],b["delta"],b["delta"])
    actual={f["id"]:(f["kind"],f["observed_ms"],f["ccy"],f["amount"],f["usd"]) for f in flows}
    if expected!=actual: a.reject()
    # A globally balanced transfer identifier does not establish that the
    # particular funding/trading legs belong to the same account.
    sources={b["id"]:b["source"] for b in bills}
    pairs={}
    for f in flows:
        if f["kind"]=="internal":
            pairs.setdefault(f["transfer_id"],[]).append(f)
    for legs in pairs.values():
        if len(legs)!=2: a.reject()
        x,y=legs
        if (sources[x["id"]]==sources[y["id"]] or x["ccy"]!=y["ccy"]
                or x["observed_ms"]!=y["observed_ms"]
                or a.exact(x["amount"])+a.exact(y["amount"])!=0): a.reject()


def _prices(package,frame,trust,valuation,at):
    needed=set()
    for account in package["primary"]["accounts"]:
        dims=account["dimensions"]
        for d in (*e.ASSETS,"liabilities","collateral"):
            needed.update(x["ccy"] for x in dims[d])
        for p in dims["positions"]:
            needed.add(p["ccy"])
            needed.update(a.currency(part) for part in p["instId"].split("-")[:2])
    needed-=set(COINS)|{"USD"}
    if len(needed)>MAX_CURRENCIES: a.reject()
    prices=[]
    for role,source in zip(("price_a","price_b"),SOURCES):
        b=_signed(frame[role],role,trust,package,valuation,at,"source source_hash quotes")
        if b["source"]!=source: a.reject()
        _hash(b["source_hash"]);rows=b["quotes"]
        if type(rows) is not list or len(rows)!=len(needed): a.reject()
        marks={}
        for row in rows:
            _shape(row,"ccy usd_price observed_ms received_ms")
            ccy=a.currency(row["ccy"]); observed=a.ms(row["observed_ms"]);received=a.ms(row["received_ms"])
            if ccy in marks or ccy not in needed or not valuation-QUOTE_AGE_MS<=observed<=valuation or not observed<=received<=b["available_ms"] or received-observed>QUOTE_AGE_MS: a.reject()
            marks[ccy]=(e._positive(row["usd_price"]),observed)
        if list(marks)!=sorted(needed): a.reject()
        prices.append((b["source_hash"],marks))
    if len({prices[0][0],prices[1][0],frame["collection_reference"]["body"]["source_hash"],
            frame["configuration"]["body"]["source_hash"],package["primary"]["source_hash"],
            package["reference"]["source_hash"],package["roster"]["source_hash"]})!=7: a.reject()
    a_marks,b_marks=prices[0][1],prices[1][1]
    for ccy in needed:
        x,t=a_marks[ccy];y,u=b_marks[ccy]
        if abs(t-u)>QUOTE_SKEW_MS or abs(x-y)>min(x,y)*DIVERGENCE: a.reject()
    # Coverage and dual-source agreement only. No independent market_usd or
    # reasonableness comparison to book USD / derivative markPx yet. Do not
    # equate spot observations with exchange book prices or add marks to NAV.
    return len(needed)


def verify_hour(frame,*,evidence_trust,trust,at_ms,allow_local=False,allow_live=False):
    """Validate one independently attested hour. Never calls transport or signs.

    Caller time is evidence evaluation time only; live-shaped actual acceptance
    uses journal-recorded milliseconds in accept_shadow, not caller time.
    """
    if allow_local is not True or os.environ.get(GATE)!="1": a.reject()
    try:
        origin=frame["package"]["mode"]["origin"]
        consent(allow_local,origin,allow_live)
        e.consent(allow_local,origin,allow_live)
        return _verify_hour(frame,evidence_trust,trust,a.ms(at_ms))
    except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError,RecursionError):
        return _out("blocked")


def _out(status,**kw):
    return dict(version=VERSION,status=status,real_nav_authorized=False,reconciliation_changed=False,
                decision_status="wait_for_data",**kw)


def _verify_hour(frame,evidence_trust,trust,at):
    _shape(frame,"package captures previous references collection_reference configuration price_a price_b")
    if len(canonical(frame))>MAX_FRAME: a.reject()
    p=frame["package"];_trust(trust,evidence_trust)
    e.verify_package(p,trust=evidence_trust,now_ms=at)
    origin=p["mode"]["origin"];master=p["mode"]["scope_tag"];cutoff=p["cutoff_ms"]
    valuation=p["primary"]["valuation_ms"];lo=p["primary"]["from_ms"]
    slot=valuation//HOUR*HOUR
    if not 0<=valuation-slot<WINDOW or not slot-HOUR<=lo<slot-HOUR+WINDOW: a.reject()
    if not cutoff<=at<slot+WINDOW: a.reject()
    rows=p["primary"]["accounts"];scopes=[x["scope_tag"] for x in rows]
    caps=frame["captures"];previous=frame["previous"];exports=frame["references"]
    if any(type(x) is not list or len(x)!=len(rows) for x in (caps,previous,exports)): a.reject()
    ref=_signed(frame["collection_reference"],"collection_reference",trust,p,valuation,at,"source_hash accounts")
    cfg=_signed(frame["configuration"],"configuration",trust,p,valuation,at,"source_hash accounts")
    if len({_hash(ref["source_hash"]),_hash(cfg["source_hash"]),p["primary"]["source_hash"],p["reference"]["source_hash"],p["roster"]["source_hash"]})!=5: a.reject()
    if type(ref["accounts"]) is not list or len(ref["accounts"])!=len(rows) or type(cfg["accounts"]) is not list or len(cfg["accounts"])!=len(rows): a.reject()
    references=set();bill_ids=set()
    for row,cap,prev,export,refrow,configrow in zip(rows,caps,previous,exports,ref["accounts"],cfg["accounts"]):
        tag=row["scope_tag"]
        c=validate_capture(cap)
        _shape(prev,"scope_tag projection")
        _shape(refrow,"scope_tag capture_hash previous_hash bills_hash reference_hash")
        _shape(configrow,"scope_tag master_scope_tag mode")
        if (cap["scope_tag"]!=tag or prev["scope_tag"]!=tag or refrow["scope_tag"]!=tag or configrow["scope_tag"]!=tag
                or cap["origin"]!=origin or cap["master_scope_tag"]!=master or configrow["master_scope_tag"]!=master
                or cap["from_ms"]!=lo or c["snapshot"]!=row["projection"]
                or not c["received_ms"]<=p["primary"]["available_ms"]
                or not c["received_ms"]<=ref["available_ms"] or not cap["mode"]["received_ms"]<=cfg["available_ms"]
                or refrow["capture_hash"]!=_digest(cap) or refrow["bills_hash"]!=_digest(c["bills"])
                or refrow["previous_hash"]!=_digest(prev["projection"])): a.reject()
        _shape(export,"scope_tag funding trading")
        if export["scope_tag"]!=tag: a.reject()
        reference_bills=[]
        for source in ("funding","trading"):
            reference_bills.extend(validate_replay(export[source],source=source,scope=tag,origin=origin,lo=lo,hi=valuation))
        reference_bills.sort(key=a.bill_order)
        if reference_bills!=c["bills"] or refrow["reference_hash"]!=_digest(export): a.reject()
        ident=_hash(refrow["reference_hash"])
        if ident in references or ident in (ref["source_hash"],cfg["source_hash"],_digest(cap)): a.reject()
        references.add(ident)
        mode=configrow["mode"];r._mode(mode,cutoff)
        if mode!=cap["mode"] or (tag==master and mode!=p["mode"]): a.reject()
        _positions_mode(mode,row["projection"]["positions"])
        prior=a.validate_projection(prev["projection"])
        if prior["valuation_ms"]!=lo or a.equity(prior) is None: a.reject()
        flow,status=a.cashflow(prior,c["snapshot"],c["bills"],True)
        if status!="reconciled_candidate" or flow is None: a.reject()
        _expected_flows(c["bills"],row["dimensions"]["cash_flows"])
        for bill in c["bills"]:
            if bill["id"] in bill_ids: a.reject()
            bill_ids.add(bill["id"])
    count=_prices(p,frame,trust,valuation,at)
    return _out("fixture_hour_candidate" if origin=="fixture" else "signed_hour_candidate_only",slot_ms=slot,
                accounts_checked=len(scopes),bills_checked=len(bill_ids),nonstable_prices_checked=count)


def accept_shadow(journal,vault,*,frames,expected_checkpoint,trust,allow_local=False,allow_live=False):
    """Check contiguous already-journaled hours against independently held head.

    No write to evidence or vault, no automatic scheduled invocation. Latest
    revocation must be current and none of the reviewed serials revoked.
    """
    if type(journal) is not j.EvidenceJournal or type(vault) is not CheckpointVault: a.reject()
    consent(allow_local,journal._origin,allow_live)
    try:
        vault._separate(journal);_hash(expected_checkpoint)
        if type(frames) is not list or not 2<=len(frames)<=MAX_HOURS: a.reject()
        with journal._read(include_history=True) as (now,result,events):
            tail,latest,records,count,_=result
            with vault._read() as (n,head):
                if tail!=expected_checkpoint or tail!=head or n!=count or latest is None: a.reject()
                rev=journal._revocation(latest,now)
                recorded={x["value"]["certificate"]["body"]["serial"]:(x["value"],x["at"])
                          for _,x in events if x["kind"]=="candidate"}
                prior_slot=None;prior_rows=None;serials=set()
                for frame in frames:
                    package=frame["package"];serial=package["certificate"]["body"]["serial"]
                    if serial in serials or serial in rev["revoked_serials"] or serial not in recorded or recorded[serial][0]!=package: a.reject()
                    serials.add(serial)
                    out=_verify_hour(frame,journal._trust,trust,recorded[serial][1])
                    slot=out["slot_ms"]
                    if prior_slot is not None and (slot!=prior_slot+HOUR or frame["previous"]!=prior_rows): a.reject()
                    prior_slot=slot
                    prior_rows=[{"scope_tag":x["scope_tag"],"projection":x["projection"]} for x in package["primary"]["accounts"]]
                # Latest hour must be current (or its immediately following
                # hour's five-minute collection window), never old backlog.
                if not prior_slot<=now<prior_slot+HOUR+WINDOW: a.reject()
                return _out("fixture_shadow_candidate" if journal._origin=="fixture" else "signed_shadow_candidate_only",
                            hours_checked=len(frames),last_slot_ms=prior_slot)
    except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError,RecursionError):
        return _out("blocked")
