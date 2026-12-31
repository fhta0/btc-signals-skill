"""Public, exchange-confirmed multi-timeframe signal adapter (no orders)."""
import math
import json
import pandas as pd

from datasource.okx_source import OKXSource, resolve_okx_inst_id
from indicators import get_latest_indicators
from signal_generator import SignalGenerator


def analyze(symbol, market_type):
    source = OKXSource(market_type=market_type, confirmed_only=True)
    instrument = resolve_okx_inst_id(symbol, market_type)
    result = {"instrument": instrument, "market_type": market_type,
              "as_of_utc": pd.Timestamp.now(tz="UTC").isoformat(),
              "frames": {}, "errors": {}, "source": "OKX public confirmed candles"}
    for interval, period, duration in (("15m", "7d", "15min"), ("1h", "14d", "1h"), ("4h", "30d", "4h")):
        try:
            data = source.fetch(symbol, interval, period)
            idx = pd.to_datetime(data.index, utc=True)
            now = pd.Timestamp.now(tz="UTC")
            span = pd.Timedelta(duration)
            data = data.loc[(idx + span <= now)].sort_index()
            if len(data) < 60:
                raise ValueError("Insufficient warm-up candles")
            bar_end = pd.to_datetime(data.index[-1], utc=True) + span
            if now - bar_end > span + pd.Timedelta(minutes=5):
                raise ValueError("Stale confirmed bar")
            # Existing RSI maps all NaN to 100; avoid misleading flat-series signals.
            if data["Close"].tail(15).nunique() <= 1:
                raise ValueError("Flat recent closes")
            indicators = get_latest_indicators(data)
            signal = SignalGenerator().generate(instrument, indicators)
            if not math.isfinite(float(signal["total_score"])):
                raise ValueError("Invalid indicator score")
            signal.update(indicators=indicators, timestamp=bar_end.isoformat(), bar_end_utc=bar_end.isoformat(),
                          score_note="Legacy equal-weight heuristic, not a probability or trade instruction",
                          candle_confirmed=True)
            json.dumps(signal, allow_nan=False)
            result["frames"][interval] = signal
        except (ValueError, TypeError, KeyError, IndexError, OSError):
            result["errors"][interval] = "Market data unavailable, stale, or invalid"
    result["complete"] = not result["errors"]
    return result
