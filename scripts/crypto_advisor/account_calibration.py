"""Offline/local calibration diagnostics; never modifies reconciliation rules."""
from collections import Counter, defaultdict
from bisect import bisect_left,bisect_right

from .account_readonly import exact,current_valuation,VALUATION_AGE_MS
from .personal_research import _archive,_reject,VERSION

# Diagnostic bins only, not proposed production thresholds.
WINDOWS=(0,10,100,500,2000)
_TRANSFER_FIELDS=("unique_candidate_pairs","ambiguous_funding_legs","ambiguous_trading_legs","unmatched_legs")


def _hist(value, bounds):
    return next((str(b) for b in bounds if value<=b),"above")


def _transfer_counts(bills,window):
    """Unique mutual candidate in a narrow window, no greedy matching.
    No ID, currency, timestamp or amount leaves the function.
    """
    funding=defaultdict(list)
    trading=defaultdict(list)
    for r in bills:
        d=exact(r["delta"])
        if r["source"]=="funding" and ((r["type"]=="130" and d>0) or (r["type"]=="131" and d<0)):
            funding[r["ccy"],d].append(r["ts"])
        elif r["source"]=="trading" and r["type"]=="1" and (
            (r["from_"],r["to"],r["subtype"])==("6","18","11") and d>0 or
            (r["from_"],r["to"],r["subtype"])==("18","6","12") and d<0):
            trading[r["ccy"],-d].append(r["ts"])
    unique=ambiguous_funding=ambiguous_trading=unmatched=0
    for key in funding.keys()|trading.keys():
        fs=sorted(funding[key]); ts=sorted(trading[key])
        for a in fs:
            lo,hi=bisect_left(ts,a-window),bisect_right(ts,a+window)
            if hi==lo:
                unmatched+=1
            elif hi-lo==1 and bisect_right(fs,ts[lo]+window)-bisect_left(fs,ts[lo]-window)==1:
                unique+=1
            else:
                ambiguous_funding+=1
        # Classify each trading leg symmetrically. A mutual degree-one pair
        # was counted once on the funding side; every other non-isolated
        # trading leg is ambiguous. No greedy matching or cross-window state.
        for t in ts:
            lo,hi=bisect_left(fs,t-window),bisect_right(fs,t+window)
            if hi==lo:
                unmatched+=1
            elif hi-lo!=1 or bisect_right(ts,fs[lo]+window)-bisect_left(ts,fs[lo]-window)!=1:
                ambiguous_trading+=1
    return {"unique_candidate_pairs":unique,"ambiguous_funding_legs":ambiguous_funding,
            "ambiguous_trading_legs":ambiguous_trading,"unmatched_legs":unmatched}


def calibration_report(store, *, allow_local_archive=False, limit=24):
    """Summarize at most 24 validated recent captures, no independent ground truth.
    Histograms cannot attest exchange finality, FX, rounding, or transfer identity.
    """
    if type(limit) is not int or not 1<=limit<=24:
        _reject()
    timestamp_bins=Counter(); absolute_bins=Counter(); relative_bins=Counter()
    matching={str(w):Counter(dict.fromkeys(_TRANSFER_FIELDS,0)) for w in WINDOWS}
    eligible=complete=excluded_transfers=0
    with _archive(store,allow_local_archive) as (_,(_,_,rows,_,_)):
        recent=rows[-limit:]
        origin=recent[-1]["capture"]["origin"] if recent else "empty"
        for row in recent:
            c=row["capture"]; p=c["snapshot"]; v=p["valuation"]
            if p["trading_ms"] is not None:
                timestamp_bins[_hist(abs(p["valuation_ms"]-p["trading_ms"]),(0,100,1000,5000))]+=1
            else:
                timestamp_bins["missing"]+=1
            if (current_valuation(c["started_ms"],c["sampled_ms"],p) and p["trading_ms"] is not None
                    and p["trading_ms"]<=c["sampled_ms"] and abs(p["valuation_ms"]-p["trading_ms"])<=VALUATION_AGE_MS):
                eligible+=1
                declared=exact(p["all_accounts_total"]); trade=exact(p["trading_equity"])
                diffs=[(abs(declared-sum(map(exact,v.values()))),abs(declared)),
                       (abs(trade-exact(v["trading"])),abs(trade)),
                       (abs(trade-sum(exact(x["eqUsd"]) for x in p["spot"])),abs(trade))]
                for diff,denom in diffs:
                    absolute_bins[_hist(diff*100,(0,1,10,100,1000))]+=1
                    relative_bins[_hist(diff*10000/denom,(0,1,10,100)) if denom else "undefined"]+=1
            if c["pagination_complete"]:
                complete+=1
                for b in c["bills"]:
                    if b["source"]=="trading" and b["type"]=="1":
                        d=exact(b["delta"])
                        if not ((b["from_"],b["to"],b["subtype"])==("6","18","11") and d>0 or
                                (b["from_"],b["to"],b["subtype"])==("18","6","12") and d<0):
                            excluded_transfers+=1
                for w in WINDOWS:
                    matching[str(w)].update(_transfer_counts(c["bills"],w))
    return {"version":VERSION,"origin":origin,"observations":len(recent),"eligible_equity_observations":eligible,
            "complete_candidate_statements":complete,"excluded_trading_transfer_rows":excluded_transfers,"valuation_skew_ms_bins":dict(timestamp_bins),
            "absolute_error_cents_bins":dict(absolute_bins),"relative_error_bps_bins":dict(relative_bins),
            "transfer_diagnostics_by_window_ms":{w:dict(v) for w,v in matching.items()},
            "independent_truth_verified":False,"certified_tolerance":None,"certified_transfer_window_ms":None,
            "reconciliation_changed":False,"real_nav_authorized":False}
