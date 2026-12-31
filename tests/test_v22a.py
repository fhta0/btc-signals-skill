"""Offline contract, provenance, public transport and privacy regressions."""
from dataclasses import replace, FrozenInstanceError
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sys
from unittest.mock import patch

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from crypto_advisor.contracts import (Kind, Market, Origin, Status, envelope, numeric,
                                      timestamp, utc, epoch_ms)
from crypto_advisor.market_tools import get_market_snapshot, get_derivatives_context, fetch_public_context
from crypto_advisor.evidence import EvidenceLedger, Claim, publication_gate, compare_open_interest
from crypto_advisor.data_quality import compare_prices
from crypto_advisor.model_adapter import ModelPolicy
from crypto_advisor.research_demo import demo_report
from crypto_advisor.cli import main

NOW = datetime(2026, 1, 1, 12, 1, tzinfo=timezone.utc)
BAR = NOW - timedelta(minutes=1)
INST = "BTC-USDT-SWAP"


def ms(dt):
    return str(int(dt.timestamp() * 1000))


def fixtures(inst=INST, market=Market.SWAP, when=BAR):
    def response(**row):
        return {"code": "0", "msg": "UNTRUSTED_INSTRUCTION", "data": [
            {"instId": inst, "instType": market.value, "ts": ms(when), "private_text": "PRIVATE_FIXTURE", **row}]}
    return {Kind.FUNDING: response(fundingRate="-0.0002", fundingTime=ms(when+timedelta(hours=4)),
                                   nextFundingTime=ms(when+timedelta(hours=8))),
            Kind.OPEN_INTEREST: response(oi="42", oiCcy="0", oiUsd="5000"),
            Kind.TICKER: response(last="100", vol24h="21", volCcy24h="0.21")}


def context(responses=None, inst=INST, market=Market.SWAP, cutoff=NOW):
    return get_derivatives_context(fixtures(inst, market) if responses is None else responses, inst, market, cutoff)


def candle_result():
    frames = {f: {"timestamp": timestamp(BAR), "bar_end_utc": timestamp(BAR), "candle_confirmed": True,
                  "indicators": {"current_price": 100, "rsi": 50, "macd": {"histogram": 0}},
                  "direction": "UNTRUSTED_INSTRUCTION"} for f in ("15m", "1h", "4h")}
    return {"instrument": INST, "market_type": "SWAP", "source": "OKX public confirmed candles",
            "as_of_utc": timestamp(BAR), "complete": True, "errors": {}, "frames": frames}


@pytest.mark.parametrize("bad", ["2026-01-01T12:00:00", "2026-01-01T12:00:00+08:00", None, 123])
def test_utc_strict(bad):
    with pytest.raises((ValueError, TypeError)):
        utc(bad)


@pytest.mark.parametrize("bad", ["1700000000", "1e12", None, 1700000000000, "-170000000000"])
def test_milliseconds_strict(bad):
    with pytest.raises(ValueError):
        epoch_ms(bad)


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), "Infinity", "", "1e99999", [], {}, "secret", pytest.param(10**5000, id="oversized_integer")])
def test_nonfinite_and_invalid_numeric_null(value):
    assert numeric(value) is None


def test_valid_and_unknown_data_units():
    funding, oi, ticker = context()
    assert [x.status for x in (funding, oi, ticker)] == [Status.OK]*3
    assert dict(funding.values) == {"funding_rate": "-0.0002", "funding_interval_seconds": "14400"}
    assert oi.to_dict()["units"] == {"oi_contracts": "contracts", "oi_base": "BTC",
                                   "oi_usd": "USD", "oi_change_contracts": "contracts"}
    assert dict(oi.values)["oi_base"] == "0"
    assert dict(oi.values)["oi_change_contracts"] is None
    assert ticker.to_dict()["units"]["volume_24h"] == "contracts"
    assert ticker.to_dict()["units"]["volume_currency_24h"] == "BTC"
    assert "PRIVATE_FIXTURE" not in json.dumps([x.to_dict() for x in (funding, oi, ticker)])
    assert "UNTRUSTED_INSTRUCTION" not in json.dumps([x.to_dict() for x in (funding, oi, ticker)])


def test_spot_is_not_swap_and_no_fake_zero():
    funding, oi, ticker = context(inst="BTC-USDT", market=Market.SPOT)
    for item in (funding, oi):
        assert item.status == Status.UNAVAILABLE
        assert all(v is None for _, v in item.values)
        assert "not_applicable" in item.limitations
    assert ticker.to_dict()["units"]["volume_24h"] == "BTC"
    assert ticker.to_dict()["units"]["volume_currency_24h"] == "USDT"


@pytest.mark.parametrize("inst,market", [("BTC-USDT", Market.SWAP), ("BTC-USDT-SWAP", Market.SPOT),
                                      ("https://bad", Market.SWAP), ("BTC-USD-SWAP", Market.SWAP),
                                      ("BTC-USDT-271231", Market.SWAP), ("BTC-USDT-SWAP", "FUTURES")])
def test_instrument_rejected_before_network(inst, market):
    with patch("httpx.Client", side_effect=AssertionError("No network")):
        with pytest.raises(ValueError):
            fetch_public_context(inst, market)


@pytest.mark.parametrize("mutation", ["future", "stale", "wrong_instrument", "wrong_type", "missing_ts",
                                      "duplicate", "bad_code", "invalid_value", "absent"])
def test_bad_oi(mutation):
    responses = fixtures()
    row = responses[Kind.OPEN_INTEREST]["data"][0]
    if mutation == "future":
        row["ts"] = ms(NOW + timedelta(seconds=1))
    elif mutation == "stale":
        row["ts"] = ms(NOW - timedelta(seconds=301))
    elif mutation == "wrong_instrument":
        row["instId"] = "ETH-USDT-SWAP"
    elif mutation == "wrong_type":
        row["instType"] = "FUTURES"
    elif mutation == "missing_ts":
        del row["ts"]
    elif mutation == "duplicate":
        responses[Kind.OPEN_INTEREST]["data"].append(row)
    elif mutation == "bad_code":
        responses[Kind.OPEN_INTEREST]["code"] = "500"
    elif mutation == "invalid_value":
        row["oi"] = "-1"
    else:
        del responses[Kind.OPEN_INTEREST]
    _, oi, _ = context(responses)
    expected = Status.STALE if mutation == "stale" else Status.PARTIAL if mutation == "invalid_value" else Status.UNAVAILABLE
    assert oi.status == expected
    if expected == Status.UNAVAILABLE:
        assert all(v is None for _, v in oi.values)
    if mutation == "invalid_value":
        assert dict(oi.values)["oi_contracts"] is None


@pytest.mark.parametrize("bad", ["missing", "reverse", "equal", "past"])
def test_funding_interval_never_assumes_eight_hours(bad):
    res = fixtures()
    row = res[Kind.FUNDING]["data"][0]
    if bad == "missing":
        del row["nextFundingTime"]
    elif bad == "reverse":
        row["nextFundingTime"] = ms(BAR)
    elif bad == "equal":
        row["nextFundingTime"] = row["fundingTime"]
    else:
        row["fundingTime"], row["nextFundingTime"] = ms(BAR-timedelta(hours=5)), ms(BAR-timedelta(hours=1))
    funding = context(res)[0]
    assert funding.status == Status.PARTIAL
    assert dict(funding.values)["funding_interval_seconds"] is None


def test_candle_adapter_projection():
    rows = get_market_snapshot(candle_result(), INST, Market.SWAP, NOW)
    assert len(rows) == 3 and all(x.status == Status.OK for x in rows)
    assert dict(rows[0].values) == {"close": "100", "rsi": "50", "macd_histogram": "0"}
    assert rows[0].as_of_utc == timestamp(BAR)
    assert "UNTRUSTED_INSTRUCTION" not in json.dumps([x.to_dict() for x in rows])


@pytest.mark.parametrize("mutation", ["unconfirmed", "future", "unaligned", "stale", "timestamp_mismatch",
                                      "incomplete", "bad_rsi", "wrong_market", "bad_source"])
def test_candle_bad_quality(mutation):
    result = candle_result()
    frame = result["frames"]["15m"]
    if mutation == "unconfirmed":
        frame["candle_confirmed"] = False
    elif mutation == "future":
        frame["timestamp"] = frame["bar_end_utc"] = timestamp(BAR + timedelta(minutes=15))
    elif mutation == "unaligned":
        frame["timestamp"] = frame["bar_end_utc"] = timestamp(BAR-timedelta(seconds=1))
    elif mutation == "stale":
        frame["timestamp"] = frame["bar_end_utc"] = timestamp(BAR-timedelta(hours=1))
    elif mutation == "timestamp_mismatch":
        frame["timestamp"] = timestamp(BAR-timedelta(minutes=15))
    elif mutation == "incomplete":
        result["complete"] = False
    elif mutation == "bad_rsi":
        frame["indicators"]["rsi"] = 101
    elif mutation == "wrong_market":
        result["market_type"] = "SPOT"
    else:
        result["source"] = "unverified"
    item = get_market_snapshot(result, INST, Market.SWAP, NOW)[0]
    expected = Status.STALE if mutation == "stale" else Status.PARTIAL if mutation in ("incomplete", "bad_rsi") else Status.UNAVAILABLE
    assert item.status == expected


@pytest.mark.parametrize("market,inst", [(Market.SPOT, "BTC-USDT"), (Market.SWAP, INST)])
def test_fixed_public_get_transport(market, inst):
    calls = []
    res = fixtures(inst, market)
    paths = {"/api/v5/public/funding-rate": Kind.FUNDING,
             "/api/v5/public/open-interest": Kind.OPEN_INTEREST, "/api/v5/market/ticker": Kind.TICKER}

    def handler(req):
        assert req.method == "GET" and req.url.host == "www.okx.com" and req.url.scheme == "https"
        assert "authorization" not in req.headers and not any("access-key" in k for k in req.headers)
        assert req.url.params["instId"] == inst
        assert set(req.url.params) == ({"instId", "instType"} if req.url.path.endswith("open-interest") else {"instId"})
        calls.append(req.url.path)
        return httpx.Response(200, json=res[paths[req.url.path]])

    items = fetch_public_context(inst, market, cutoff=NOW, transport=httpx.MockTransport(handler))
    assert len(calls) == (1 if market == Market.SPOT else 3)
    assert all(x.origin == Origin.FIXTURE for x in items)
    assert items[-1].status == Status.OK


@pytest.mark.parametrize("response", ["redirect", "bad_json", "oversized", "timeout"])
def test_network_errors_redacted_and_no_retries(response):
    calls = []
    def handler(req):
        calls.append(req.url.host)
        if response == "redirect":
            return httpx.Response(302, headers={"Location": "https://invalid.example/PRIVATE_FIXTURE"})
        if response == "bad_json":
            return httpx.Response(200, content=b"PRIVATE_FIXTURE")
        if response == "oversized":
            return httpx.Response(200, content=b"x"*65537)
        raise httpx.ReadTimeout("PRIVATE_FIXTURE", request=req)
    items = fetch_public_context(INST, Market.SWAP, cutoff=NOW, transport=httpx.MockTransport(handler))
    assert calls == ["www.okx.com"]*3
    assert all(x.status == Status.UNAVAILABLE for x in items)
    assert "PRIVATE_FIXTURE" not in json.dumps([x.to_dict() for x in items])


def ledger(items=None, name="run1"):
    return EvidenceLedger.seal(name, NOW, Origin.FIXTURE, context() if items is None else items)


def claim_for(e):
    d = e.envelope.to_dict()
    return Claim(e.evidence_id, "last", d["payload"]["last"], d["units"]["last"],
                 d["as_of_utc"], e.envelope.instrument, e.envelope.market_type)


def test_ledger_is_immutable_and_copies_on_export():
    book = ledger()
    before = book.entries[-1].envelope.content_hash
    book.public_view()[-1]["payload"]["last"] = "999"
    assert book.entries[-1].envelope.content_hash == before
    with pytest.raises(FrozenInstanceError):
        book.entries[-1].envelope.status = Status.STALE
    assert ledger().entries[-1].evidence_id == book.entries[-1].evidence_id
    assert ledger(name="run2").entries[-1].evidence_id != book.entries[-1].evidence_id


@pytest.mark.parametrize("change", [{"value": "999"}, {"unit": "USD/BTC"}, {"field": "unknown"},
                                      {"as_of_utc": timestamp(NOW)}, {"instrument": "ETH-USDT-SWAP"},
                                      {"market_type": Market.SPOT}, {"evidence_id": "invented"}])
def test_claim_rejects_mismatch(change):
    book = ledger()
    good = claim_for(book.entries[-1])
    assert book.verify_claim(good)
    assert not book.verify_claim(replace(good, **change))
    assert publication_gate(book, (replace(good, **change),)) == "wait_for_data"
    assert not ledger(name="other").verify_claim(good)


def test_stale_and_partial_cannot_be_used():
    items = list(context())
    for when, values in [(NOW-timedelta(minutes=6), {"last":"100", "volume_24h":"1", "volume_currency_24h":"1"}),
                         (BAR, {"last":"100"})]:
        items[-1] = envelope(Kind.TICKER, INST, Market.SWAP, Origin.FIXTURE, NOW, when, values)
        book = ledger(items)
        assert not book.verify_claim(claim_for(book.entries[-1]))
        assert publication_gate(book, (claim_for(book.entries[-1]),)) == "wait_for_data"


def test_invalid_ledger_and_forged_status():
    items = context()
    with pytest.raises(ValueError):
        ledger(items + (items[0],))
    with pytest.raises(ValueError):
        ledger((replace(items[-1], origin=Origin.PUBLIC),))
    future = timestamp(NOW+timedelta(seconds=1))
    with pytest.raises(ValueError):
        replace(items[-1], as_of_utc=future)
    with pytest.raises(ValueError):
        replace(items[-1], values=(("last", "NaN"), ("volume_24h", "1"), ("volume_currency_24h", "1")))
    with pytest.raises(ValueError):
        replace(items[-1], values=(("last", None), ("volume_24h", "1"), ("volume_currency_24h", "1")))


def test_oi_changes_and_conflicts():
    prior_at = NOW-timedelta(hours=1)
    prior_res = fixtures(when=prior_at)
    prior_res[Kind.OPEN_INTEREST]["data"][0]["oi"] = "40"
    prior = EvidenceLedger.seal("prior", prior_at, Origin.FIXTURE,
                                context(prior_res, cutoff=prior_at)).entries[1]
    current = ledger().entries[1]
    change = compare_open_interest(prior, current)
    assert change["status"] == "ok" and change["change_contracts"] == "2"
    assert change["window_seconds"] == 3540
    assert compare_open_interest(current, prior)["change_contracts"] is None
    left = context()[-1]
    data = fixtures()
    data[Kind.TICKER]["data"][0]["last"] = "101"
    right = context(data)[-1]
    assert compare_prices(left, right)["status"] == "conflict"
    assert compare_prices(right, left)["status"] == "conflict"
    spot = context(inst="BTC-USDT", market=Market.SPOT)[-1]
    assert compare_prices(left, spot)["kind"] == "spot_swap_basis"
    wrong = context(inst="ETH-USDT", market=Market.SPOT)[-1]
    assert compare_prices(left, wrong)["status"] == "unavailable"


def test_no_external_models_or_private_data():
    with pytest.raises(ValueError):
        ModelPolicy(Decimal("1"))
    with pytest.raises(ValueError):
        ModelPolicy(allow_external_portfolio_summary=True)
    with pytest.raises(ValueError):
        ModelPolicy().run_fixture(EvidenceLedger.seal("public", NOW, Origin.PUBLIC, ()))
    report = demo_report()
    assert report["risk_increase_authorized"] is False
    assert report["model_cost_usd"] == "0" and report["external_model_calls"] == 0
    assert report["decision_status"] == "research_only"
    assert all(x["origin"] == "fixture" for x in report["evidence"])
    with patch("httpx.Client", side_effect=AssertionError("no network")), \
         patch("urllib.request.urlopen", side_effect=AssertionError("no network")), redirect_stdout(io.StringIO()) as out:
        assert main(["--research-demo"]) == 0
    assert json.loads(out.getvalue()) == report


def test_publication_gate_conflict_and_bad_claim_type():
    res = fixtures()
    res[Kind.TICKER]["data"][0]["last"] = "101"
    book = ledger(context() + (context(res)[-1],))
    claim = claim_for(book.entries[-1])
    assert book.verify_claim(claim)
    assert publication_gate(book, (claim,)) == "wait_for_data"
    assert not book.verify_claim(replace(claim, field=[]))
    with pytest.raises(ValueError):
        ledger([context()[-1]]*65)


def test_single_snapshot_cannot_inject_oi_change():
    item = context()[1]
    vals = dict(item.values)
    vals["oi_change_contracts"] = "123"
    with pytest.raises(ValueError):
        replace(item, values=tuple(sorted(vals.items())))
    projected = envelope(Kind.OPEN_INTEREST, INST, Market.SWAP, Origin.FIXTURE, NOW, BAR, vals)
    assert dict(projected.values)["oi_change_contracts"] is None
