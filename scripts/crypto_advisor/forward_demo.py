"""Synthetic prospective protocol demonstration; no real account or external calls."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from .contracts import timestamp
from .forward import ForwardPlan, ForwardJournal


def fixture_reader(clock, request):
    """Synthetic exchange responses only. Exact paths and query validated by tests."""
    import httpx
    now=clock[0]
    params=request.url.params
    inst=params["instId"]
    ts=lambda dt:str(int(dt.timestamp())*1000)
    if request.url.path=="/api/v5/market/candles":
        seconds={"15m":900,"1H":3600,"4H":14400}[params["bar"]]
        bound=int(now.timestamp())//seconds*seconds
        rows=[]
        for i in range(1,101):
            t=datetime.fromtimestamp(bound-i*seconds,timezone.utc)
            p=str(201-i)
            rows.append([ts(t),p,str(202-i),p,str(202-i),"1","1","1","1"])
        return httpx.Response(200,json={"code":"0","data":rows})
    row={"instId":inst,"instType":"SPOT" if not inst.endswith("SWAP") else "SWAP",
         "ts":ts(now),"last":"200","vol24h":"100","volCcy24h":"100"}
    if request.url.path=="/api/v5/public/open-interest":
        row.update(oi="100",oiCcy="1",oiUsd="200")
    elif request.url.path=="/api/v5/public/funding-rate":
        row.update(fundingRate="0.0001",fundingTime=ts(now+timedelta(hours=1)),
                   nextFundingTime=ts(now+timedelta(hours=2)))
    return httpx.Response(200,json={"code":"0","data":[row]})


def forward_demo():
    import httpx
    from .contracts import utc
    start=datetime(2026,1,1,12,tzinfo=timezone.utc)
    clock=[start]
    p=ForwardPlan("BTC-USDT","SPOT",timestamp(start),timestamp(start+timedelta(hours=2)),"10","5")
    with TemporaryDirectory() as tmp:
        h=ForwardJournal(Path(tmp)/"fixture.sqlite3",p,create=True,fixture_clock=lambda:clock[0],
                         fixture_transport=httpx.MockTransport(lambda r:fixture_reader(clock,r)))
        h.run_hour()
        for slot in p.bar_slots():
            clock[0]=utc(slot)+timedelta(hours=1)
            h.collect_outcome(slot)
        r=h.report()
        # Public CLI only emits compact synthetic diagnostics, no full trace.
        return {k:v for k,v in r.items() if k not in ("performance","tail_digest")} | {
            "mode":"synthetic_forward_protocol","hypothetical_performance_available":r["performance"] is not None}
