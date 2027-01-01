"""V2.6a explicit private deployment operations. Not imported by public CLI.

No signers, credential storage, scheduler activation, email or order API.
Independent external sources and protected custody remain operator supplied.
"""
import argparse
from fractions import Fraction
import json
import os
import sqlite3
import sys
import time

from . import account_readonly as a, scheduler as q, evidence_validation as e, shadow_acceptance as s
from . import shadow_collection as c
from .account_validation import _shape, _hash, COINS, _decimal_string
from .contracts import canonical

VERSION="2.6a.0"
GATE="OKX_ADVISOR_V26A_DEPLOY"
LIVE_GATE="OKX_ADVISOR_V26A_LIVE"
KEY_NAME="OKX_ADVISOR_CAPTURE_HMAC_HEX"
CONFIG="deployment.private.json"
TRUST="trust.private.json"
FRAME="hour.private.json"
CAPTURE="capture.private.json"
# Independent policy, deliberately NOT the production reconciliation threshold.
# Pilot only, conservative fixed envelope; not independently calibrated.
BOOK_BAND=Fraction(1,100)
MARK_BAND=Fraction(1,100)
CREDENTIALS=("OKX_API_KEY","OKX_API_SECRET","OKX_API_PASSPHRASE","OKX_API_HOST",KEY_NAME)
DEFAULT=dict(version=VERSION,allow_live_read=False,windows_acl_acknowledged=False,
             allow_paid_model=False,allow_email=False,allow_trading=False)


def _out(status,**kw):
    return dict(version=VERSION,status=status,real_nav_authorized=False,
                reconciliation_changed=False,decision_status="wait_for_data",**kw)


def _local(allow_local):
    if allow_local is not True or os.environ.get(GATE)!="1": a.reject()


def _directory(directory):
    return q._directory(directory)


def _read(directory,name,limit):
    path=directory/name;info=q._private(path)
    with path.open("rb") as stream:
        if not os.path.samestat(info,os.fstat(stream.fileno())): a.reject()
        raw=stream.read(limit+1)
    if len(raw)>limit or not os.path.samestat(info,q._private(path)): a.reject()
    return json.loads(raw.decode("utf-8"),object_pairs_hook=q._unique_pairs)


def _absent(path):
    try: path.lstat()
    except FileNotFoundError: return
    a.reject()


def _write(directory,name,value,limit):
    raw=canonical(value).encode("ascii")
    if len(raw)>limit: a.reject()
    identity=q._private(directory,True)
    path=directory/name;_absent(path)
    if not os.path.samestat(identity,q._private(q._directory(directory),True)): a.reject()
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0),0o600)
    try:
        with os.fdopen(fd,"wb") as stream:
            info=os.fstat(stream.fileno())
            if not os.path.samestat(info,q._private(path)): a.reject()
            stream.write(raw);stream.flush();os.fsync(stream.fileno())
            if not os.path.samestat(info,q._private(path)) or not os.path.samestat(identity,q._private(directory,True)): a.reject()
    except BaseException:
        # Remove only the specific file created by this call, never overwrite.
        try:
            if os.path.samestat(info,q._private(path)): path.unlink()
        except (OSError,ValueError,UnboundLocalError): pass
        raise


def _config(directory):
    cfg=_read(directory,CONFIG,8192)
    if type(cfg) is not dict or set(cfg)!=set(DEFAULT) or cfg["version"]!=VERSION: a.reject()
    if any(type(cfg[k]) is not bool for k in DEFAULT if k!="version"): a.reject()
    if any(cfg[k] for k in ("allow_paid_model","allow_email","allow_trading")): a.reject()
    return cfg


def initialize(directory,*,allow_local=False):
    _local(allow_local);directory=_directory(directory)
    _write(directory,CONFIG,DEFAULT,8192)
    return _out("initialized",live_enabled=False)


def doctor(directory,*,allow_local=False):
    _local(allow_local);directory=_directory(directory);cfg=_config(directory)
    # Never read credential values; presence is not permission verification.
    deps=True
    try:
        import httpx, cryptography
    except ImportError: deps=False
    return _out("ready_for_local_setup" if deps and sys.version_info>=(3,12) and sqlite3.sqlite_version_info>=(3,37) else "blocked",
                python_supported=sys.version_info>=(3,12),sqlite_supported=sqlite3.sqlite_version_info>=(3,37),
                dependencies_available=deps,credential_variables_present=all(n in os.environ for n in CREDENTIALS),
                config_live_enabled=cfg["allow_live_read"],live_gate_enabled=os.environ.get(LIVE_GATE)=="1",
                windows_acl_manual_verification_required=os.name=="nt",read_only_permissions_verified=False)


def _live(cfg,allow_live):
    if (allow_live is not True or os.environ.get(LIVE_GATE)!="1" or not cfg["allow_live_read"]
            or (os.name=="nt" and not cfg["windows_acl_acknowledged"])): a.reject()


def capture_hour(directory,*,previous_ms,allow_local=False,allow_live=False):
    """Single authorized account capture; writes exactly one private receipt.
    
    A previous verified valuation is required. This is not baseline discovery,
    signing or validation of independently retained raw bill pages.
    """
    _local(allow_local)
    if allow_live is not True or os.environ.get(LIVE_GATE)!="1": a.reject()
    # Existing adapter's consent is checked before reading even a local key.
    c.consent(True,"okx",True)
    if os.environ.get("OKX_ADVISOR_V25C_READONLY")!="1": a.reject()
    directory=_directory(directory);cfg=_config(directory);_live(cfg,allow_live)
    _absent(directory/CAPTURE)
    lo=a.ms(previous_ms)
    raw=os.environ.get(KEY_NAME,"")
    _hash(raw)
    if raw=="0"*64: a.reject()
    key=bytes.fromhex(raw)
    receipt=c.collect_readonly(key=key,previous_ms=lo,allow_local=True,allow_live=True)
    if receipt["origin"]!="okx": a.reject()
    c.validate_capture(receipt)
    _write(directory,CAPTURE,receipt,s.MAX_FRAME)
    return _out("private_capture_written",bills_checked=len(receipt["capture"]["bills"]),
                independently_validated=False)


def _bands(frame):
    p=frame["package"];t=p["primary"]["valuation_ms"]
    bands={"USD":(Fraction(1),Fraction(1)),**e._bands(p["quote_batch"],t)}
    left={x["ccy"]:e._positive(x["usd_price"]) for x in frame["price_a"]["body"]["quotes"]}
    right={x["ccy"]:e._positive(x["usd_price"]) for x in frame["price_b"]["body"]["quotes"]}
    for coin in left:
        bands[coin]=tuple(sorted((left[coin],right[coin])))
    return bands


def _market_values(frame):
    """Called only after verified full V2.5d-3 frame. Exact intervals separate from book.
    
    Pilot only: no NAV aggregation; collateral is reported separately, not
    added to gross assets. Compare markPx only for simple BASE-QUOTE-SWAP.
    """
    bands=_bands(frame)
    totals={d:[Fraction(0),Fraction(0)] for d in (*e.ASSETS,"liabilities","collateral")}
    count=0;positions=0
    for row in frame["package"]["primary"]["accounts"]:
        dims=row["dimensions"]
        for role,totals_pair in totals.items():
            for item in dims[role]:
                coin=item["ccy"];units=e._positive(item["amount"]);book=e._positive(item["usd"])
                lo,hi=bands[coin];low,high=units*lo,units*hi
                if coin not in (*COINS,"USD"):
                    if not low*(1-BOOK_BAND)-e.CENT<=book<=high*(1+BOOK_BAND)+e.CENT: a.reject()
                totals_pair[0]+=low;totals_pair[1]+=high;count+=1
        for p in dims["positions"]:
            parts=p["instId"].split("-")
            if p["instType"]!="SWAP" or len(parts)!=3 or parts[2]!="SWAP": a.reject()
            base,quote=parts[:2]
            if base==quote or p["ccy"] not in (base,quote): a.reject()
            blo,bhi=bands[base];qlo,qhi=bands[quote]
            mark=e._positive(p["markPx"])
            if not (blo/qhi)*(1-MARK_BAND)<=mark<=(bhi/qlo)*(1+MARK_BAND): a.reject()
            positions+=1
    # Do not print private totals in CLI. This private function result may
    # be retained by authorized caller; no replacement of book NAV.
    return dict(components_checked=count,positions_checked=positions,
                market_usd_intervals={k:[_decimal_string(x) for x in v] for k,v in totals.items()})


def verify_hour(frame,*,evidence_trust,trust,at_ms,allow_local=False,allow_live=False):
    _local(allow_local)
    try:
        origin=frame["package"]["mode"]["origin"]
        if origin=="okx" and (allow_live is not True or os.environ.get(LIVE_GATE)!="1"): a.reject()
        base=s.verify_hour(frame,evidence_trust=evidence_trust,trust=trust,at_ms=at_ms,
                           allow_local=True,allow_live=allow_live)
        if base["status"] not in ("fixture_hour_candidate","signed_hour_candidate_only"): a.reject()
        values=_market_values(frame)
        return _out("fixture_deployment_candidate" if origin=="fixture" else "signed_deployment_candidate_only",
                    accounts_checked=base["accounts_checked"],**values)
    except (ValueError,KeyError,TypeError,ArithmeticError,AttributeError,RecursionError): return _out("blocked")


def accept_hour(directory,*,allow_local=False,allow_live=False):
    """Read a private frame and independently provisioned pinned public keys.

    No caller-time injection in the CLI; no automatic signing or journal write.
    """
    _local(allow_local)
    if allow_live is True and os.environ.get(LIVE_GATE)!="1": a.reject()
    directory=_directory(directory);cfg=_config(directory)
    if allow_live: _live(cfg,allow_live)
    keys=_read(directory,TRUST,8192);_shape(keys,"evidence_trust shadow_trust expected_scope_tag")
    scope=_hash(keys["expected_scope_tag"])
    frame=_read(directory,FRAME,s.MAX_FRAME)
    origin=frame["package"]["mode"]["origin"]
    if frame["package"]["mode"]["scope_tag"]!=scope: a.reject()
    if origin=="okx":
        _live(cfg,allow_live)
        saved=_read(directory,CAPTURE,s.MAX_FRAME)
        if sum(x==saved for x in frame["captures"])!=1: a.reject()
    result=verify_hour(frame,evidence_trust=keys["evidence_trust"],trust=keys["shadow_trust"],
                       at_ms=time.time_ns()//1_000_000,allow_local=True,allow_live=allow_live)
    # No amounts, scope ID, hashes, file paths or credential values on stdout.
    result.pop("market_usd_intervals",None)
    return result


def main(argv=None):
    parser=argparse.ArgumentParser(description="Private deployment: explicit local consent, no automatic network")
    parser.add_argument("operation",choices=("init","doctor","capture-hour","accept-hour"))
    parser.add_argument("--directory",required=True)
    parser.add_argument("--allow-local",action="store_true")
    parser.add_argument("--allow-live",action="store_true")
    parser.add_argument("--previous-ms",type=int)
    args=parser.parse_args(argv)
    try:
        if args.operation!="capture-hour" and args.previous_ms is not None: a.reject()
        if args.operation in ("init","doctor") and args.allow_live: a.reject()
        if args.operation=="init": result=initialize(args.directory,allow_local=args.allow_local)
        elif args.operation=="doctor": result=doctor(args.directory,allow_local=args.allow_local)
        elif args.operation=="capture-hour": result=capture_hour(args.directory,previous_ms=args.previous_ms,allow_local=args.allow_local,allow_live=args.allow_live)
        else: result=accept_hour(args.directory,allow_local=args.allow_local,allow_live=args.allow_live)
    except (ValueError,TypeError,KeyError,OSError,ArithmeticError,AttributeError,RecursionError): result=_out("blocked")
    print(canonical(result))
    return 2 if result["status"]=="blocked" else 0


if __name__=="__main__":
    raise SystemExit(main())
