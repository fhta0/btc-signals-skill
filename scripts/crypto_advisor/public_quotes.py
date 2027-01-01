"""V2.5d-1 public direct USD trades; no account-derived requests or credentials."""
from fractions import Fraction
import json
import os
import time
from decimal import Decimal
from contextlib import closing

import httpx

from .account_readonly import ms, number, exact, reject
from .account_validation import COINS, _quotes, _shape
from .scheduler import _unique_pairs

GATE = "OKX_ADVISOR_V25D1_PUBLIC_QUOTES"
SOURCES = ("kraken_spot", "gemini_spot")
MAX_BODY = 64 * 1024
MAX_SECONDS = 10


MAX_TRADES = 50
_KRAKEN_KEYS = {"USDT": ("USDTUSD", "USDTZUSD"), "USDC": ("USDCUSD", "USDCZUSD")}
USER_AGENT = "crypto-investment-advisor/2.5d1"


def _parse(source, coin, payload):
    """Normalize an entire bounded source window to oldest-first order."""
    if source == "kraken_spot":
        if type(payload) is not dict or payload.get("error") != []:
            reject()
        result = payload.get("result")
        if (type(result) is not dict or len(result) != 2
                or type(result.get("last")) is not str or not result["last"]):
            reject()
        symbol, = set(result)-{"last"}
        if symbol not in _KRAKEN_KEYS[coin]:
            reject()
        rows = result[symbol]
    elif source == "gemini_spot":
        rows = payload
    else:
        reject()
    if type(rows) is not list or not 1 <= len(rows) <= MAX_TRADES:
        reject()
    # Gemini returns newest first; Kraken returns oldest first. Retain the
    # venue order on timestamp ties, including ceil-to-millisecond ties.
    ordered = rows if source == "kraken_spot" else reversed(rows)
    out, seen = [], set()
    previous = None
    for row in ordered:
        if source == "kraken_spot":
            if type(row) is not list or len(row) != 7 or type(row[2]) not in (int, Decimal):
                reject()
            if not 10**9 <= row[2] < 10**12:
                reject()
            if type(row[2]) is Decimal and row[2].as_tuple().exponent < -12:
                reject()
            ticks = Fraction(row[2])*1000
            observed = ms(-(-ticks.numerator // ticks.denominator))
            price, volume, trade_id = row[0], row[1], row[6]
        else:
            if type(row) is not dict or (row.get("broken") is not None and row["broken"] is not False):
                reject()
            observed = ms(row.get("timestampms"))
            ticks = Fraction(observed)
            price, volume, trade_id = row.get("price"), row.get("amount"), row.get("tid")
        price = number(price, signed=False)
        if (not 0 < exact(price) <= 10 or exact(number(volume, signed=False)) <= 0
                or type(trade_id) is not int or trade_id <= 0 or trade_id in seen
                or (previous is not None and ticks < previous)):
            reject()
        seen.add(trade_id)
        previous = ticks
        out.append((price, observed))
    return out


def collect_quotes(*, allow_public=False, transport=None, clock=None):
    """Fixed four GETs, explicit dual gate for real transport, no fallback parity.

    Returns a private-to-caller batch. Mock data is never labeled public.
    Retains bounded, oldest-first windows for as-of selection in quote_report.
    Failed source slots are omitted and remain unknown.
    """
    if transport is not None:
        if type(transport) is not httpx.MockTransport or allow_public is not False:
            reject()
        origin = "fixture"
    else:
        if allow_public is not True or os.environ.get(GATE) != "1" or clock is not None:
            reject()
        origin = "public_trade"
        transport = httpx.HTTPTransport(trust_env=False, retries=0)
    now = clock or (lambda: time.time_ns() // 1_000_000)
    rows = []
    started = ms(now())
    with closing(transport):
        for coin in COINS:
            for source in SOURCES:
                if origin == "public_trade" and os.environ.get(GATE) != "1":
                    reject()
                if source == "kraken_spot":
                    url = "https://api.kraken.com/0/public/Trades?pair=" + coin + "USD&count=" + str(MAX_TRADES)
                else:
                    url = "https://api.gemini.com/v1/trades/" + coin.lower() + "usd?limit_trades=" + str(MAX_TRADES) + "&include_breaks=false"
                try:
                    before = ms(now())
                    deadline = time.monotonic() + MAX_SECONDS
                    request = httpx.Request("GET", url, headers={"Accept":"application/json", "Accept-Encoding":"identity","User-Agent":USER_AGENT},
                                            extensions={"timeout":{k:MAX_SECONDS for k in ("connect","read","write","pool")}})
                    data = bytearray()
                    with closing(transport.handle_request(request)) as response:
                        if response.status_code != 200 or response.headers.get("Content-Encoding","identity").lower() != "identity":
                            reject()
                        for part in response.iter_bytes(chunk_size=8192):
                            if len(data)+len(part)>MAX_BODY or time.monotonic()>=deadline:
                                reject()
                            data.extend(part)
                    received = ms(now())
                    if time.monotonic()>=deadline or not started<=before<=received:
                        reject()
                    obj = json.loads(data, parse_float=Decimal, object_pairs_hook=_unique_pairs)
                    window = _parse(source, coin, obj)
                    if any(observed>received for _,observed in window):
                        reject()
                    rows.extend(dict(origin=origin,source=source,pair=coin+"-USD",price=price,
                                     observed_ms=observed,received_ms=received) for price,observed in window)
                except Exception:
                    # No raw exchange messages, response bodies or traceback.
                    continue
    cutoff = ms(now())
    if cutoff<started or any(r["received_ms"]>cutoff for r in rows):
        reject()
    return {"origin":origin,"cutoff_ms":cutoff,"quotes":rows}


def quote_report(batch, *, valuation_ms):
    if type(batch) is not dict or set(batch)!={"origin","cutoff_ms","quotes"} or batch["origin"] not in ("fixture","public_trade"):
        reject()
    valuation, cutoff = ms(valuation_ms), ms(batch["cutoff_ms"])
    if valuation > cutoff or type(batch["quotes"]) is not list or len(batch["quotes"]) > 4*MAX_TRADES:
        reject()
    slots, selected = {}, {}
    for row in batch["quotes"]:
        _shape(row,"origin source pair price observed_ms received_ms")
        if (row["origin"] != batch["origin"] or type(row["origin"]) is not str
                or type(row["source"]) is not str or row["source"] not in SOURCES
                or type(row["pair"]) is not str or row["pair"] not in tuple(c+"-USD" for c in COINS)):
            reject()
        observed, received = ms(row["observed_ms"]), ms(row["received_ms"])
        price = exact(number(row["price"], signed=False))
        if not 0 < price <= 10 or not observed <= received <= cutoff:
            reject()
        key = (row["pair"], row["source"])
        count, last, receipt = slots.get(key, (0, 0, received))
        if count >= MAX_TRADES or observed < last or received != receipt:
            reject()
        slots[key] = (count+1, observed, received)
        # A valid post-valuation observation cannot be evidence at valuation.
        # Validate the whole window first; only selection excludes future rows.
        if observed <= valuation:
            selected[key] = row
    result = _quotes(list(selected.values()), valuation, cutoff, origin=batch["origin"], sources=SOURCES)
    return {"origin":batch["origin"],"stablecoins":{c:s for c,(s,_) in result.items()},
            "independent_custody_verified":False,"real_nav_authorized":False}
