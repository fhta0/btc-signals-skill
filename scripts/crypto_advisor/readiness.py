"""V2.5d-1 local evidence preparation; never a production NAV authorizer.

Private evidence remains caller-local; no serialization, storage or signing
service. Independent public keys must be provisioned outside the evidence.
"""
import os
import time

from . import account_readonly as a
from .account_validation import _shape, _hash
from .account_ledger import _digest
from .contracts import canonical
from .public_quotes import quote_report

VERSION = "2.5d1.1"
GATE = "OKX_ADVISOR_V25D1_READINESS"
DIMENSIONS = ("funding", "trading", "positions", "collateral", "liabilities",
              "earn", "classic", "subaccounts", "cash_flows", "settlement", "stablecoin_quotes")
LABELS = ("inventory", "reconciliation", "ground_truth", "certificate", "revocations")
MAX_CONFIG_AGE = 60_000
MAX_CERT_AGE = 24 * 3600 * 1000
MAX_REVOCATION_AGE = 3600 * 1000


def inspect_mode(*, key, allow_private=False, transport=None, config=None, clock=None):
    """Only the existing signed config GET; no additional private endpoint.

    Scope uses the same keyed pseudonym as capture. No raw user/account ID,
    IP, permission string, API secret, or whole exchange response returned.
    """
    if type(key) is not bytes or len(key)!=32:
        a.reject()
    if transport is None and (allow_private is not True or os.environ.get(GATE)!="1"):
        a.reject()
    with a.OKXReadOnly(allow_private=allow_private, transport=transport, config=config, clock=clock) as adapter:
        adapter._deadline = time.monotonic()+10
        start = a.ms(adapter._clock())
        raw = a.one(adapter._get(a.CONFIG))
        end = a.ms(adapter._clock())
        if (raw.get("perm")!="read_only" or type(raw.get("acctLv")) is not str
                or raw["acctLv"] not in ("1","2","3","4") or type(raw.get("posMode")) is not str
                or not _position_mode(raw["acctLv"],raw["posMode"])
                or ("enableSpotBorrow" in raw and type(raw["enableSpotBorrow"]) is not bool)
                or type(raw.get("autoLoan")) is not bool or not start<=end<=start+MAX_CONFIG_AGE):
            a.reject()
        uid = a.digits(raw.get("uid"))
        main = a.digits(raw.get("mainUid"))
        return {"version":VERSION,"origin":adapter.origin,
                "scope_tag":a.tag(key,adapter._config.host+":"+uid+":"+adapter.origin),
                "account_mode":raw["acctLv"],"position_mode":raw["posMode"],
                "auto_borrow":raw["autoLoan"],"spot_borrow":raw.get("enableSpotBorrow"),"account_role":"master" if main==uid else "subaccount",
                "read_only":True,"received_ms":end}


def _position_mode(level, position):
    return type(position) is str and (position in ("net_mode","long_short_mode") or
                                      (level=="1" and position==""))


def _mode(mode, cutoff):
    _shape(mode,"version origin scope_tag account_mode position_mode auto_borrow spot_borrow account_role read_only received_ms")
    if (mode["version"]!=VERSION or mode["origin"] not in ("okx","fixture")
            or mode["account_mode"] not in ("1","2","3","4")
            or not _position_mode(mode["account_mode"],mode["position_mode"])
            or (mode["spot_borrow"] is not None and type(mode["spot_borrow"]) is not bool)
            or mode["account_role"] not in ("master","subaccount")
            or type(mode["auto_borrow"]) is not bool or mode["read_only"] is not True):
        a.reject()
    _hash(mode["scope_tag"])
    if not 0<=cutoff-a.ms(mode["received_ms"])<=MAX_CONFIG_AGE:
        a.reject()


def _signed(envelope, role, trust):
    """Exact role-bound public-key verification; no private signing API."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    _shape(envelope,"body signature")
    body=envelope["body"]
    if type(body) is not dict or body.get("role")!=role:
        a.reject()
    sig=envelope["signature"]
    if type(sig) is not str or len(sig)!=128 or any(c not in "0123456789abcdef" for c in sig):
        a.reject()
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(trust[role])).verify(
            bytes.fromhex(sig), canonical(body).encode("utf-8"))
    except Exception:
        a.reject()
    return body


def _bound(body, role, mode, cutoff, extra):
    mode_bound = role in ("inventory","reconciliation","ground_truth")
    _shape(body,"version role origin scope_tag available_ms "+("mode_hash " if mode_bound else "")+extra)
    if (body["version"]!=VERSION or body["role"]!=role or body["scope_tag"]!=mode["scope_tag"]
            or body["origin"]!=mode["origin"] or a.ms(body["available_ms"])>cutoff
            or (mode_bound and body["mode_hash"]!=_digest(mode))):
        a.reject()


def evaluate_readiness(*, mode, inventory, reconciliation, truth, certificate, revocations,
                       trust, quote_batch, cutoff_ms, now_ms):
    """Verify detached local evidence and lifecycle, not authenticity of exchange facts.

    A successful candidate means only the supplied role-separated signatures
    and contracts match. Missing/invalid/stale/revoked evidence fails closed.
    Caller must obtain trusted keys and latest revocation snapshot independently.
    No result can authorize real NAV or alter reconciliation thresholds.
    """
    out={"version":VERSION,"status":"blocked","real_nav_authorized":False,
         "reconciliation_changed":False,"decision_status":"wait_for_data"}
    try:
        cutoff,now=a.ms(cutoff_ms),a.ms(now_ms)
        if not cutoff<=now or now-cutoff>MAX_CERT_AGE:
            a.reject()
        _mode(mode,cutoff)
        if type(trust) is not dict or set(trust)!=set(LABELS):
            a.reject()
        for v in trust.values(): _hash(v)
        if len(set(trust.values()))!=len(LABELS):
            a.reject()
        i=_signed(inventory,"inventory",trust)
        _bound(i,"inventory",mode,cutoff,"snapshot_hash valuation_ms dimensions")
        valuation=a.ms(i["valuation_ms"])
        if not 0<=cutoff-valuation<=MAX_CONFIG_AGE or valuation>i["available_ms"]:
            a.reject()
        report=quote_report(quote_batch,valuation_ms=valuation)
        if (report["origin"]!=("fixture" if mode["origin"]=="fixture" else "public_trade")
                or not valuation<=a.ms(quote_batch["cutoff_ms"])<=i["available_ms"]<=cutoff
                or any(status!="normal" for status in report["stablecoins"].values())):
            a.reject()
        snapshot=_hash(i["snapshot_hash"])
        if type(i["dimensions"]) is not dict or set(i["dimensions"])!=set(DIMENSIONS):
            a.reject()
        hashes=[]
        for d in DIMENSIONS:
            row=i["dimensions"][d]
            _shape(row,"status evidence_hash")
            if row["status"] not in ("complete","verified_empty"):
                a.reject()
            hashes.append(_hash(row["evidence_hash"]))
        if (len(set(hashes))!=len(hashes)
                or i["dimensions"]["stablecoin_quotes"]!={"status":"complete","evidence_hash":_digest(quote_batch)}):
            a.reject()
        r=_signed(reconciliation,"reconciliation",trust)
        _bound(r,"reconciliation",mode,cutoff,"snapshot_hash evidence_hash equity_error_usd transfer_error_ms")
        if (r["snapshot_hash"]!=snapshot or r["available_ms"]<valuation or abs(a.exact(a.number(r["equity_error_usd"])))>a.exact("0.01")
                or type(r["transfer_error_ms"]) is not int or r["transfer_error_ms"]!=0):
            a.reject()
        independent=_hash(r["evidence_hash"])
        t=_signed(truth,"ground_truth",trust)
        _bound(t,"ground_truth",mode,cutoff,"snapshot_hash evidence_hash split_hash label")
        if t["snapshot_hash"]!=snapshot or t["available_ms"]<valuation or t["label"]!="verified" or len({*hashes,independent,_hash(t["evidence_hash"]),_hash(t["split_hash"]),snapshot})!=len(hashes)+4:
            a.reject()
        c=_signed(certificate,"certificate",trust)
        _bound(c,"certificate",mode,now,"serial evidence_hash cutoff_ms issued_ms expires_ms")
        bundle=_digest({"mode":mode,"inventory":inventory,"reconciliation":reconciliation,"truth":truth,"quote_batch":quote_batch})
        issued,expires=a.ms(c["issued_ms"]),a.ms(c["expires_ms"])
        serial=_hash(c["serial"])
        if (c["evidence_hash"]!=bundle or a.ms(c["cutoff_ms"])!=cutoff or not cutoff<=issued<=a.ms(c["available_ms"])<=now<expires
                or expires-issued>MAX_CERT_AGE or expires-cutoff>MAX_CERT_AGE):
            a.reject()
        v=_signed(revocations,"revocations",trust)
        _bound(v,"revocations",mode,now,"certificate_key sequence expires_ms revoked_serials")
        if (v["certificate_key"]!=trust["certificate"] or type(v["sequence"]) is not int
                or not 0<=v["sequence"]<=2**63-1
                or not issued<=a.ms(v["available_ms"])<=now<a.ms(v["expires_ms"])<=v["available_ms"]+MAX_REVOCATION_AGE):
            a.reject()
        revoked=v["revoked_serials"]
        if type(revoked) is not list or len(revoked)>4096:
            a.reject()
        if len({_hash(x) for x in revoked})!=len(revoked) or serial in revoked:
            a.reject()
        out["status"]="fixture_candidate" if mode["origin"]=="fixture" else "signed_candidate_only"
    except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError,RecursionError):
        pass
    return out
