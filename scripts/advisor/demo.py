"""Shared synthetic fixtures; no network or credentials."""
from . import account
from .risk import review


def demo_snapshot():
    return {
        "complete": True, "errors": {}, "simulated_example": True,
        "valuation": account.summary([{"totalBal":"10500","details":{"funding":"2000","trading":"8000","earn":"500"}}]),
        "spot": account.spot([{"details":[{"ccy":"BTC","spotBal":"0.1","eqUsd":"5500"}]}]),
        "funding": account.funding([{"ccy":"USDT","bal":"2000","availBal":"2000"}]),
        "derivatives": account.pnl([{"instType":"SWAP","instId":"BTC-USDT-SWAP","pos":"1","ccy":"USDT","upl":"-75","notionalUsd":"1500"}]),
    }


def demo_report():
    snap = demo_snapshot()
    return {"mode": "synthetic_example", "account": snap,
            "risk": review(snap, "0.92", "1"),
            "note": "Illustration only, no investment recommendation."}
