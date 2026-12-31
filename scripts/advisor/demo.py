"""Shared synthetic fixtures; no network or credentials."""
from . import account

def demo_snapshot():
    return {
        "complete": True, "errors": {}, "simulated_example": True,
        "valuation": account.summary([{"totalBal":"10500","details":{"funding":"2000","trading":"8000","earn":"500"}}]),
        "spot": account.spot([{"details":[{"ccy":"BTC","spotBal":"0.1","eqUsd":"5500"}]}]),
        "funding": account.funding([{"ccy":"USDT","bal":"2000","availBal":"2000"}]),
        "derivatives": account.pnl([{"instType":"SWAP","instId":"BTC-USDT-SWAP","pos":"1","ccy":"USDT","upl":"-75","notionalUsd":"1500"}]),
    }

