"""V2.4 bounded OKX public GET ingestion; no account credentials or model code."""
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
import json
import time

from .contracts import (Kind, Market, Origin, FRAME_SECONDS, SOURCES, envelope,
                        epoch_ms, instrument, timestamp, utc)
from .market_tools import get_derivatives_context
from .shadow import price

BARS = {Kind.CANDLE_15M: "15m", Kind.CANDLE_1H: "1H", Kind.CANDLE_4H: "4H"}
_MAX_BODY = 256_000
_WINDOW = timedelta(minutes=5)
_INDICATOR_QUANTUM = Decimal("1e-30")


def _candles(response, kind, received):
    """Validate confirmed rows, reject duplicates, future confirmations and invalid OHLC."""
    if type(response) is not dict or response.get("code") != "0":
        raise ValueError("Unavailable public candles")
    rows = response.get("data")
    if type(rows) is not list or not 1 <= len(rows) <= 100:
        raise ValueError("Invalid candle count")
    span = timedelta(seconds=FRAME_SECONDS[kind])
    seen, bars = set(), {}
    for row in rows:
        if type(row) is not list or len(row) != 9 or row[8] not in ("0", "1"):
            raise ValueError("Invalid candle row")
        opened = epoch_ms(row[0])
        if int(opened.timestamp()) % FRAME_SECONDS[kind] or opened.microsecond or opened in seen:
            raise ValueError("Unaligned or duplicate candle")
        seen.add(opened)
        if row[8] == "0":
            continue
        if opened + span > received:
            raise ValueError("Future confirmed candle")
        o, h, l, c = (price(v) for v in row[1:5])
        if not Decimal(l) <= min(Decimal(o), Decimal(c)) <= max(Decimal(o), Decimal(c)) <= Decimal(h):
            raise ValueError("Invalid OHLC range")
        bars[opened] = (o, c)
    return bars


def _indicators(bars, kind):
    """Fixed Decimal baseline indicators, no legacy scores or probability claims."""
    times = sorted(bars)
    span = timedelta(seconds=FRAME_SECONDS[kind])
    if len(times) < 60 or any(b-a != span for a,b in zip(times,times[1:])):
        raise ValueError("Missing warm-up candles")
    with localcontext() as ctx:
        ctx.prec = 40
        ctx.rounding = ROUND_HALF_EVEN
        close = [Decimal(bars[t][1]) for t in times]
        changes = [b-a for a,b in zip(close[-15:],close[-14:])]
        up = sum(max(x, Decimal(0)) for x in changes)
        down = sum(max(-x, Decimal(0)) for x in changes)
        if not up and not down:
            raise ValueError("Flat recent closes")
        rsi = 100*up/(up+down)
        fast = slow = close[0]
        sig = Decimal(0)
        for c in close[1:]:
            fast += (c-fast)*Decimal(2)/13
            slow += (c-slow)*Decimal(2)/27
            macd = fast-slow
            sig += (macd-sig)*Decimal(2)/10
        histogram = macd-sig
        # Fixed decimal scale respects the numeric contract even when the
        # 40-digit EMA residue is tiny. Compute first, then round once with
        # sufficient headroom for prices up to 1e12; ties are half-even.
        ctx.prec = 64
        def fixed(value):
            rounded=value.quantize(_INDICATOR_QUANTUM)
            return format(rounded if rounded else Decimal(0),"f")
        return times[-1]+span, {"close":str(close[-1]), "rsi":fixed(rsi),
                                "macd_histogram":fixed(histogram)}


class PublicReader:
    """Exact host and paths; mock transport is used exclusively by fixture journal."""
    def __init__(self, inst, market, *, clock, transport=None):
        instrument(inst, market)
        self.inst, self.market, self.clock, self.transport = inst, market, clock, transport

    def read(self, kind):
        import httpx
        if kind not in SOURCES or (self.market == Market.SPOT and kind in (Kind.FUNDING, Kind.OPEN_INTEREST)):
            raise ValueError("Unsupported public query")
        params = {"instId":self.inst}
        if kind in BARS:
            params.update(bar=BARS[kind], limit="100")
        elif kind == Kind.OPEN_INTEREST:
            params["instType"] = self.market.value
        started = utc(self.clock())
        deadline = time.monotonic()+12
        data = None
        try:
            with httpx.Client(base_url="https://www.okx.com", transport=self.transport,
                              timeout=8, follow_redirects=False, trust_env=False,
                              headers={"Accept-Encoding":"identity"}) as client:
                with client.stream("GET", SOURCES[kind], params=params) as reply:
                    reply.raise_for_status()
                    if reply.headers.get("Content-Encoding","identity").strip().lower() != "identity":
                        raise ValueError("Unsupported encoding")
                    raw = bytearray()
                    for chunk in reply.iter_bytes(chunk_size=8192):
                        if time.monotonic() >= deadline or len(raw)+len(chunk) > _MAX_BODY:
                            raise ValueError("Public response limit")
                        raw.extend(chunk)
                    if time.monotonic() >= deadline:
                        raise ValueError("Public response deadline")
                    data = json.loads(raw)
        except (httpx.HTTPError, OSError, ValueError, RecursionError):
            data = None  # No raw bodies, URLs, headers or exception strings.
        received = utc(self.clock())
        if received < started:
            raise ValueError("Clock rollback")
        return data, started, received

    def snapshot(self, origin):
        entries, responses, times = {}, {}, {}
        for kind in Kind:
            if self.market == Market.SPOT and kind in (Kind.FUNDING,Kind.OPEN_INTEREST):
                continue
            raw, start, end = self.read(kind)
            responses[kind] = raw
            times[kind.value] = {"started_utc":timestamp(start),"received_utc":timestamp(end)}
            if kind in BARS:
                try:
                    entries[kind] = _indicators(_candles(raw,kind,end),kind)
                except (ValueError, TypeError, OverflowError):
                    entries[kind] = (None,{})
        cutoff = utc(self.clock())
        output = []
        for kind in BARS:
            observed, values = entries[kind]
            output.append(envelope(kind,self.inst,self.market,origin,cutoff,observed,values,
                                   {"heuristic_not_probability"} if observed else {"upstream_unavailable"}))
        # Reject observation timestamps after the individual response, not merely final cutoff.
        for kind in (Kind.FUNDING,Kind.OPEN_INTEREST,Kind.TICKER):
            if kind in responses:
                try:
                    observed = epoch_ms(responses[kind]["data"][0]["ts"])
                    if observed > utc(times[kind.value]["received_utc"]):
                        raise ValueError("Future observation")
                except (ValueError, TypeError, KeyError, IndexError, OverflowError):
                    responses[kind] = None
        output.extend(get_derivatives_context(responses,self.inst,self.market,cutoff,origin=origin))
        return cutoff, output, times

    def confirmed_bar(self, opened):
        raw, start, received = self.read(Kind.CANDLE_1H)
        bars = _candles(raw,Kind.CANDLE_1H,received)
        if opened not in bars:
            raise ValueError("Exact confirmed outcome unavailable")
        return bars[opened], start, received
