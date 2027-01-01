"""V2.5c-1 dedicated OKX read-only transport and conservative account projection.

No call on import. Explicit opt-in plus local environment gate for live transport.
Only MockTransport can be injected; mock responses never acquire live provenance.
"""
from collections import Counter
from contextlib import closing
from decimal import Decimal
from fractions import Fraction
import hashlib
import hmac
import json
import os
import re
import time
import threading
from urllib.parse import urlencode
from datetime import datetime, timezone

from .contracts import canonical, numeric
from . import scheduler as q

CONFIG = "/api/v5/account/config"
BALANCE = "/api/v5/account/balance"
FUNDING = "/api/v5/asset/balances"
POSITIONS = "/api/v5/account/positions"
VALUATION = "/api/v5/asset/asset-valuation"
TRADING_BILLS = "/api/v5/account/bills"
FUNDING_BILLS = "/api/v5/asset/bills"
LIMIT = 100
MAX_PAGES = 8
MAX_BODY = 2 * 1024 * 1024
MAX_ROWS = 256
MAX_CAPTURE_MS = 120_000
VALUATION_AGE_MS = 5000
CLOCK_SKEW_MS = 2000
SCOPE = "okx_funding_trading_usd"
_ERROR = "Private account reconciliation rejected operation"


def reject():
    raise ValueError(_ERROR)


def number(value, *, signed=True):
    if type(value) is not str:
        reject()
    result = numeric(value)
    if result is None or abs(Decimal(result)) > 10**15 or (not signed and Decimal(result) < 0):
        reject()
    # Bounded denominator and fixed display; reject unsupported precision.
    if len(result.partition(".")[2]) > 24:
        reject()
    return result


def optional(value, *, signed=True):
    return None if value is None or value == "" else number(value, signed=signed)


def exact(value):
    return Fraction(Decimal(value))


def ms(value):
    if type(value) is not int or not 10**12 <= value < (q.MAX_TIME - q.HOUR) * 1000:
        reject()
    return value


def exchange_ms(value):
    if type(value) is not str or not re.fullmatch("[0-9]{13,15}", value):
        reject()
    return ms(int(value))


def trading_update_ms(value):
    # OKX uTime describes the last account change, not the GET response.
    return None if value == "" else exchange_ms(value)


def validate_capture_times(start, sampled, received, projection):
    start, sampled, received = ms(start), ms(sampled), ms(received)
    if not start <= sampled <= received <= start + MAX_CAPTURE_MS:
        reject()
    if not start - VALUATION_AGE_MS <= projection["valuation_ms"] <= sampled + CLOCK_SKEW_MS:
        reject()
    updated = projection["trading_ms"]
    if updated is not None and updated > sampled + CLOCK_SKEW_MS:
        reject()


def current_valuation(start, sampled, projection):
    # The small transport tolerance is not an attestation of current-hour equity.
    slot_ms = start // (q.HOUR * 1000) * q.HOUR * 1000
    return slot_ms <= projection["valuation_ms"] <= sampled


def digits(value):
    if type(value) is not str or not re.fullmatch("[1-9][0-9]{0,29}", value):
        reject()
    return value


def token(value, pattern):
    if type(value) is not str or not re.fullmatch(pattern, value):
        reject()
    return value


def currency(value):
    return token(value, "[A-Z0-9]{1,20}")


def tag(key, value):
    return hmac.new(key, value.encode("ascii"), hashlib.sha256).hexdigest()


def one(rows):
    if type(rows) is not list or len(rows) != 1 or type(rows[0]) is not dict:
        reject()
    return rows[0]


def _rows(rows):
    if type(rows) is not list or len(rows) > MAX_ROWS or any(type(r) is not dict for r in rows):
        reject()
    return rows


def _assets(rows, funding):
    out, seen = [], set()
    for row in _rows(rows):
        ccy = currency(row.get("ccy"))
        if ccy in seen:
            reject()
        seen.add(ccy)
        if funding:
            bal, avail, frozen = (number(row.get(k), signed=False) for k in ("bal", "availBal", "frozenBal"))
            if exact(bal) != exact(avail) + exact(frozen):
                reject()
            out.append({"ccy": ccy, "bal": bal, "availBal": avail, "frozenBal": frozen})
        else:
            out.append({"ccy": ccy, "cashBal": number(row.get("cashBal")),
                        "eq": number(row.get("eq")), "eqUsd": number(row.get("eqUsd")),
                        "spotBal": optional(row.get("spotBal"), signed=False)})
    return sorted(out, key=lambda r:r["ccy"])


def _positions(rows):
    out = []
    for row in _rows(rows):
        pos = number(row.get("pos"))
        if exact(pos) == 0:
            continue
        kind, side = row.get("instType"), row.get("posSide")
        if kind not in ("SWAP", "FUTURES") or side not in ("net", "long", "short"):
            reject()
        if side != "net" and exact(pos) < 0:
            reject()
        if exact(number(row.get("markPx"), signed=False)) <= 0:
            reject()
        out.append({"instType": kind, "instId": token(row.get("instId"), "[A-Z0-9]{1,20}(?:-[A-Z0-9]{1,20}){1,3}"),
                    "posSide": side, "ccy": currency(row.get("ccy")), "pos": pos,
                    "notionalUsd": number(row.get("notionalUsd")), "upl": number(row.get("upl")),
                    "markPx": number(row.get("markPx"), signed=False)})
    if len({canonical(r) for r in out}) != len(out):
        reject()  # identical normalized position rows cannot prove distinct exposure
    return sorted(out, key=canonical)


def project(valuation, balance, funding, positions):
    v, b = one(valuation), one(balance)
    breakdown = v.get("details")
    if type(breakdown) is not dict or not {"funding", "trading"} <= breakdown.keys() or set(breakdown) - {"funding", "trading", "earn", "classic"}:
        reject()
    values = {k: number(val, signed=(k=="trading")) for k,val in breakdown.items()}
    total = number(v.get("totalBal"))
    trading = number(b.get("totalEq"))
    return {"valuation_ms": exchange_ms(v.get("ts")), "trading_ms": trading_update_ms(b.get("uTime")),
            "valuation": values, "all_accounts_total": total, "trading_equity": trading,
            "spot": _assets(b.get("details"), False), "funding": _assets(funding, True),
            "positions": _positions(positions)}


def validate_projection(p):
    """Exact allowlist and canonical reconstruction during history replay."""
    if type(p) is not dict:
        reject()
    try:
        rebuilt = project([{"ts": str(p["valuation_ms"]), "details": p["valuation"], "totalBal": p["all_accounts_total"]}],
                          [{"uTime": "" if p["trading_ms"] is None else str(p["trading_ms"]), "totalEq": p["trading_equity"], "details": p["spot"]}],
                          p["funding"], p["positions"])
        if canonical(rebuilt) != canonical(p):
            reject()
        return rebuilt
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise ValueError(_ERROR) from None


def equity(snapshot):
    values = snapshot["valuation"]
    if snapshot["trading_ms"] is None or abs(snapshot["valuation_ms"]-snapshot["trading_ms"])>VALUATION_AGE_MS:
        return None
    # Do not add spot or derivative notionals/P&L to the exchange equity.
    # Independent reported totals must agree, to a cent; never round NAV here.
    if abs(exact(snapshot["all_accounts_total"]) - sum(map(exact, values.values()))) > Fraction(1,100):
        return None
    if abs(exact(snapshot["trading_equity"]) - exact(values["trading"])) > Fraction(1,100):
        return None
    if abs(sum(exact(r["eqUsd"]) for r in snapshot["spot"]) - exact(snapshot["trading_equity"])) > Fraction(1,100):
        return None
    return exact(values["funding"]) + exact(values["trading"])


def _bill(raw, source, key):
    ccy = currency(raw.get("ccy"))
    typ = token(raw.get("type"), "[0-9]{1,4}")
    result = {"id": tag(key, source + ":" + digits(raw.get("billId"))),
              "source": source, "ts": exchange_ms(raw.get("ts")), "ccy": ccy, "type": typ,
              "delta": number(raw.get("balChg")), "balance": number(raw.get("bal"))}
    if source == "trading":
        result.update(subtype=token(raw.get("subType"), "[0-9]{1,4}"),
                      from_=token(raw.get("from"), "(?:|[0-9]{1,4})"), to=token(raw.get("to"), "(?:|[0-9]{1,4})"))
    return result


def bill_order(row):
    return (row["ts"], row["source"], row.get("seq", 0), row["id"])


def validate_bills(rows, lo, hi):
    seen = set()
    seq = 0
    if type(rows) is not list or len(rows) > 2*LIMIT*MAX_PAGES:
        reject()
    for row in rows:
        if type(row) is not dict:
            reject()
        source = row.get("source")
        fields = {"id","source","ts","ccy","type","delta","balance"}
        if source == "trading":
            fields |= {"subtype","from_","to","seq"}
            seq += 1
            if type(row.get("seq")) is not int or row["seq"] != seq:
                reject()
            token(row.get("subtype"), "[0-9]{1,4}")
            token(row.get("from_"), "(?:|[0-9]{1,4})")
            token(row.get("to"), "(?:|[0-9]{1,4})")
        elif source != "funding":
            reject()
        if set(row) != fields or not lo < ms(row["ts"]) <= hi:
            reject()
        ident = token(row["id"], "[0-9a-f]{64}")
        if ident in seen:
            reject()
        seen.add(ident)
        currency(row["ccy"])
        token(row["type"], "[0-9]{1,4}")
        for k in ("delta","balance"):
            if number(row[k]) != row[k]:
                reject()
    if rows != sorted(rows, key=bill_order):
        reject()


def cashflow(previous, current, bills, complete):
    """Conservative proof: per-currency balance continuity + matched transfer legs.

    Output USD candidate only for exact USD ending-boundary external movements;
    never equate USDT with USD or pretend mid-interval market value is known.
    """
    if previous is None or not complete:
        return None, "unverified_pagination"
    balances = {}
    end = {}
    for source, field, amount in (("funding","funding","bal"),("trading","spot","cashBal")):
        for row in previous[field]:
            balances[source,row["ccy"]] = exact(row[amount])
        for row in current[field]:
            end[source,row["ccy"]] = exact(row[amount])
    transfer_f, transfer_t = Counter(), Counter()
    # Reject timestamp ties before replaying funding balances: HMAC sort
    # order is arbitrary and must not affect the diagnostic.
    funding_times = [(r["ccy"],r["ts"]) for r in bills if r["source"]=="funding"]
    if len(funding_times)!=len(set(funding_times)):
        return None,"ambiguous_bill_order"
    flow = Fraction(0)
    for r in bills:
        source, ccy, ts = r["source"],r["ccy"],r["ts"]
        k = source,ccy
        delta = exact(r["delta"])
        balances[k] = balances.get(k,Fraction(0)) + delta
        if balances[k] != exact(r["balance"]):
            return None, "bill_balance_mismatch"
        typ = r["type"]
        if source=="funding" and typ in ("1","2"):
            if (typ=="1" and delta<=0) or (typ=="2" and delta>=0):
                return None,"invalid_flow_sign"
            if ccy!="USD" or ts!=current["valuation_ms"]:
                return None,"unpriced_or_intraperiod_flow"
            flow += delta
        elif source=="funding" and typ in ("130","131"):
            if (typ=="130" and delta<=0) or (typ=="131" and delta>=0):
                return None,"invalid_transfer"
            transfer_f[ccy,ts,delta] += 1
        elif source=="trading" and typ=="1":
            direction = (r["from_"],r["to"],r["subtype"])
            if not ((direction==("6","18","11") and delta>0) or (direction==("18","6","12") and delta<0)):
                return None,"unknown_transfer_scope"
            transfer_t[ccy,ts,-delta] += 1
        elif source=="trading" and typ=="2" and r["subtype"] in ("1","2","3","4","5","6"):
            if r["from_"] or r["to"]:
                return None,"unknown_transfer_scope"
        else:
            return None,"unsupported_bill_type"
    if transfer_f!=transfer_t:
        return None,"unmatched_transfer"
    if any(balances.get(k,0)!=end.get(k,0) for k in balances.keys()|end.keys()):
        return None,"balance_delta_mismatch"
    return flow,"reconciled_candidate"


class OKXReadOnly:
    """Dedicated fixed endpoints; live requires explicit Python opt-in and env gate."""
    def __init__(self, *, allow_private=False, transport=None, config=None, clock=None):
        import httpx
        from advisor.config import Config
        if transport is not None:
            if type(transport) is not httpx.MockTransport or type(config) is not Config or allow_private is not False:
                reject()
            self.origin = "fixture"
        else:
            if allow_private is not True or os.environ.get("OKX_ADVISOR_V25C_READONLY") != "1" or config is not None or clock is not None:
                reject()
            try:
                config = Config.from_env()
            except (ValueError, OSError):
                raise ValueError(_ERROR) from None
            self.origin = "okx"
        # Neither real nor fixture mode accepts simulated-trading credentials.
        if config.demo:
            reject()
        self._config = config
        self._clock = clock or (lambda: time.time_ns() // 1_000_000)
        self._transport = transport if transport is not None else httpx.HTTPTransport(trust_env=False, retries=0)
        self._verified = False
        self._deadline = 0
        self._last = 0
        self._capture_lock = threading.Lock()

    def __enter__(self):
        return self

    def __exit__(self,*_):
        self._transport.close()

    def _get(self, endpoint, params=None):
        # No caller-controlled URLs or query keys; separate cursor types.
        if endpoint == VALUATION:
            if params != {"ccy":"USD"}:
                reject()
        elif endpoint in (FUNDING_BILLS,TRADING_BILLS):
            keys = {"limit","after"} if endpoint==FUNDING_BILLS else {"limit","begin","end","after"}
            required = {"limit","after"} if endpoint==FUNDING_BILLS else {"limit","begin","end"}
            if type(params) is not dict or not required<=params.keys() or set(params)-keys or params["limit"]!=str(LIMIT):
                reject()
            for k,v in params.items():
                if k!="limit":
                    digits(v)
        elif endpoint not in (CONFIG,BALANCE,FUNDING,POSITIONS) or params is not None:
            reject()
        if endpoint!=CONFIG and not self._verified:
            reject()
        if self.origin=="okx":
            if os.environ.get("OKX_ADVISOR_V25C_READONLY")!="1":
                reject()
            time.sleep(max(0, .25-(time.monotonic()-self._last)))
        if time.monotonic()>=self._deadline:
            reject()
        path = endpoint + ("?"+urlencode(params) if params else "")
        from advisor.client import signature
        conf=self._config
        now=ms(self._clock())
        ts=datetime.fromtimestamp(now/1000,timezone.utc).isoformat(timespec="milliseconds").replace("+00:00","Z")
        headers={"OK-ACCESS-KEY":conf.api_key,"OK-ACCESS-SIGN":signature(conf.secret_key,ts,path),
                 "OK-ACCESS-TIMESTAMP":ts,"OK-ACCESS-PASSPHRASE":conf.passphrase,"Accept":"application/json","Accept-Encoding":"identity"}
        try:
            data=bytearray()
            import httpx
            request=httpx.Request("GET","https://"+conf.host+path,headers=headers,
                                  extensions={"timeout":{k:10.0 for k in ("connect","read","write","pool")}})
            # Bypass Client's INFO logging of private URLs/ID cursors; no automatic redirects.
            with closing(self._transport.handle_request(request)) as response:
                if response.status_code!=200 or response.headers.get("Content-Encoding","identity").lower()!="identity":
                    reject()
                for part in response.iter_bytes(chunk_size=8192):
                    if len(data)+len(part)>MAX_BODY or time.monotonic()>=self._deadline:
                        reject()
                    data.extend(part)
            if time.monotonic()>=self._deadline:
                reject()
            obj=json.loads(data,object_pairs_hook=q._unique_pairs)
            if type(obj) is not dict or obj.get("code")!="0" or type(obj.get("data")) is not list or any(type(r) is not dict for r in obj["data"]):
                reject()
            return obj["data"]
        except Exception:
            raise ValueError(_ERROR) from None
        finally:
            self._last=time.monotonic()

    def _pages(self, source, lo, hi, key):
        endpoint = FUNDING_BILLS if source=="funding" else TRADING_BILLS
        cursor, overlap, seen, out = None, None, set(), []
        if source=="funding":
            cursor=str(hi+1)
        for _ in range(MAX_PAGES):
            params={"limit":str(LIMIT)}
            if source=="trading":
                params.update(begin=str(lo),end=str(hi+1))
            if cursor is not None:
                params["after"]=cursor
            rows=self._get(endpoint,params)
            if len(rows)>LIMIT:
                reject()
            ids=[int(digits(r.get("billId"))) for r in rows]
            times=[exchange_ms(r.get("ts")) for r in rows]
            if len(ids)!=len(set(ids)) or times!=sorted(times,reverse=True):
                reject()
            if source=="trading" and (ids!=sorted(ids,reverse=True) or (cursor is not None and any(i>=int(cursor) for i in ids))):
                reject()
            if source=="funding" and any(t>=int(cursor) for t in times):
                reject()
            bills=[_bill(r,source,key) for r in rows]
            if overlap is not None:
                boundary, expected = overlap
                actual={r["id"]:canonical(r) for r in bills if r["ts"]==boundary}
                if actual!=expected:
                    reject()  # timestamp cursor cannot prove truncated tie
                bills=[r for r in bills if r["ts"]!=boundary]
                if not bills and len(rows)==LIMIT:
                    reject()
            for bill in bills:
                if bill["id"] in seen or (source=="trading" and not lo<=bill["ts"]<=hi+1):
                    reject()
                seen.add(bill["id"])
                if lo<bill["ts"]<=hi:
                    out.append(bill)
            if len(rows)<LIMIT or (times and times[-1]<=lo):
                if source=="trading":
                    # Descending integer billId was verified across every page.
                    # Preserve only interval-local ascending rank, never raw IDs.
                    out.reverse()
                    for seq, bill in enumerate(out, 1):
                        bill["seq"] = seq
                return out
            if source=="trading":
                cursor=str(ids[-1])
            else:
                boundary=times[-1]
                if overlap is not None and boundary>=overlap[0]:
                    reject()
                overlap=(boundary,{r["id"]:canonical(r) for r in bills if r["ts"]==boundary})
                cursor=str(boundary+1)
        reject()

    def capture(self, *, key, previous_ms=None):
        if type(key) is not bytes or len(key)!=32:
            reject()
        if not self._capture_lock.acquire(blocking=False):
            reject()
        self._deadline=time.monotonic()+MAX_CAPTURE_MS/1000
        self._verified=False
        try:
            start=ms(self._clock())
            config=one(self._get(CONFIG))
            if config.get("perm")!="read_only":
                reject()
            uid=digits(config.get("uid"))
            scope_tag=tag(key,self._config.host+":"+uid+":"+self.origin)
            self._verified=True
            p=project(self._get(VALUATION,{"ccy":"USD"}),self._get(BALANCE),self._get(FUNDING),self._get(POSITIONS))
            observed=ms(p["valuation_ms"])
            sampled=ms(self._clock())
            validate_capture_times(start,sampled,sampled,p)
            complete=False
            bills=[]
            if previous_ms is not None:
                lo=ms(previous_ms)
                if current_valuation(start,sampled,p) and lo<observed and observed-lo<=2*q.HOUR*1000:
                    try:
                        bills=self._pages("funding",lo,observed,key)+self._pages("trading",lo,observed,key)
                        bills.sort(key=bill_order)
                        validate_bills(bills,lo,observed)
                        complete=True
                    except ValueError:
                        bills=[]
            received=ms(self._clock())
            validate_capture_times(start,sampled,received,p)
            return {"origin":self.origin,"scope":SCOPE,"scope_tag":scope_tag,"started_ms":start,
                    "sampled_ms":sampled,"received_ms":received,"snapshot":p,"pagination_complete":complete,"bills":bills}
        except (ValueError,TypeError,KeyError,ArithmeticError):
            raise ValueError(_ERROR) from None
        finally:
            self._verified=False
            self._capture_lock.release()
