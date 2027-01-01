"""V2.5d-1 public direct USD trades; no account-derived requests or credentials."""
from fractions import Fraction
import json
import os
import time
from decimal import Decimal
from contextlib import closing

import httpx

from .account_readonly import ms, number, exact, reject
from .account_validation import COINS, _quotes
from .scheduler import _unique_pairs

GATE = "OKX_ADVISOR_V25D1_PUBLIC_QUOTES"
SOURCES = ("kraken_spot", "gemini_spot")
MAX_BODY = 64 * 1024
MAX_SECONDS = 10


def _parse(source, coin, payload):
    symbol = coin + "USD"
    if source == "kraken_spot":
        if type(payload) is not dict or payload.get("error") != []:
            reject()
        result = payload.get("result")
        if type(result) is not dict or set(result) != {symbol, "last"}:
            reject()
        rows = result[symbol]
        if type(rows) is not list or len(rows) != 1:
            reject()
        row = rows[0]
        if type(row) is not list or len(row) != 7 or type(row[2]) not in (int, Decimal):
            reject()
        if not 10**9 <= row[2] < 10**12:
            reject()
        if type(row[2]) is Decimal and row[2].as_tuple().exponent < -12:
            reject()
        seconds = Fraction(row[2])
        # Round UP to avoid treating a submillisecond future trade as known.
        ticks = seconds * 1000
        observed = ms(-(-ticks.numerator // ticks.denominator))
        price = number(row[0], signed=False)
    else:
        if type(payload) is not list or len(payload) != 1 or type(payload[0]) is not dict:
            reject()
        row = payload[0]
        observed = ms(row.get("timestampms"))
        price = number(row.get("price"), signed=False)
    if not 0 < exact(price) <= 10:
        reject()
    return price, observed


def collect_quotes(*, allow_public=False, transport=None, clock=None):
    """Fixed four GETs, explicit dual gate for real transport, no fallback parity.

    Returns a private-to-caller batch. Mock data is never labeled public.
    Failed source slots are omitted and remain unknown in quote_report.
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
                    url = "https://api.kraken.com/0/public/Trades?pair=" + coin + "USD&count=1"
                else:
                    url = "https://api.gemini.com/v1/trades/" + coin.lower() + "usd?limit_trades=1&include_breaks=false"
                try:
                    before = ms(now())
                    deadline = time.monotonic() + MAX_SECONDS
                    request = httpx.Request("GET", url, headers={"Accept":"application/json", "Accept-Encoding":"identity"},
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
                    price, observed = _parse(source, coin, obj)
                    if observed>received:
                        reject()
                    rows.append(dict(origin=origin,source=source,pair=coin+"-USD",price=price,
                                     observed_ms=observed,received_ms=received))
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
    result = _quotes(batch["quotes"], valuation_ms, batch["cutoff_ms"], origin=batch["origin"], sources=SOURCES)
    return {"origin":batch["origin"],"stablecoins":{c:s for c,(s,_) in result.items()},
            "independent_custody_verified":False,"real_nav_authorized":False}
