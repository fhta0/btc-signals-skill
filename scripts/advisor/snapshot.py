"""Build a read-only funding + unified trading snapshot."""
from datetime import datetime, timezone
from . import account
from .client import OKXError


def collect(client):
    result = {"collected_utc": datetime.now(timezone.utc).isoformat(), "errors": {}}
    with client.capture():
        for name, fn in (
            ("valuation", lambda: account.summary(client.valuation())),
            ("spot", lambda: account.spot(client.balances())),
            ("funding", lambda: account.funding(client.funding())),
            ("derivatives", lambda: account.pnl(client.positions())),
        ):
            try:
                result[name] = fn()
            except OKXError as exc:
                result["errors"][name] = str(exc)
    result["complete"] = (not result["errors"] and result.get("derivatives",{}).get("complete") is True
                          and result.get("valuation",{}).get("requested_scope_total") is not None)
    return result
