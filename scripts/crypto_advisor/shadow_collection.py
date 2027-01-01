"""V2.5d-3 bounded read-only capture; never writes raw account responses."""
import os
from . import account_readonly as a, readiness as r
from .account_validation import _shape, _hash
from .account_ledger import _digest
from .contracts import canonical

VERSION="2.5d3.0"
GATE="OKX_ADVISOR_V25D3_SHADOW"
LIVE_GATE="OKX_ADVISOR_V25D3_LIVE"
HOUR=3_600_000
WINDOW=300_000


def consent(allow_local,origin,allow_live=False):
    if allow_local is not True or os.environ.get(GATE)!="1": a.reject()
    if origin=="okx":
        if allow_live is not True or os.environ.get(LIVE_GATE)!="1": a.reject()
    elif origin!="fixture" or allow_live is not False: a.reject()


def _mode(raw,origin,host,key,received):
    if "enableSpotBorrow" in raw and type(raw["enableSpotBorrow"]) is not bool: a.reject()
    uid=a.digits(raw.get("uid")); main=a.digits(raw.get("mainUid"))
    mode=dict(version=r.VERSION,origin=origin,scope_tag=a.tag(key,host+":"+uid+":"+origin),
              account_mode=raw.get("acctLv"),position_mode=raw.get("posMode"),auto_borrow=raw.get("autoLoan"),
              spot_borrow=raw.get("enableSpotBorrow"),account_role="master" if uid==main else "subaccount",
              read_only=raw.get("perm")=="read_only",received_ms=received)
    r._mode(mode,received)
    return mode,a.tag(key,host+":"+main+":"+origin)


def _receipt(key,source,params,rows):
    # HMAC raw row and cursor commitments, no raw IDs, raw response or credentials.
    return dict(source=source,count=len(rows),request_hash=a.tag(key,"request:"+source+":"+canonical(params)),
                response_hash=a.tag(key,"response:"+source+":"+canonical(rows)))


def collect_readonly(*,key,previous_ms,allow_local=False,allow_live=False,
                     transport=None,config=None,clock=None):
    """Use existing fixed GET adapter; one explicit account authorization per call.

    No real credentials accepted as parameters. Fixture-only injected transport,
    config and clock; live adapter obtains existing local environment config.
    Raw responses only in RAM; returns normalized bills and page commitments.
    """
    origin="fixture" if transport is not None else "okx"
    consent(allow_local,origin,allow_live)
    if type(key) is not bytes or len(key)!=32: a.reject()
    lo=a.ms(previous_ms)
    pages=[]; modes=[]

    class Capture(a.OKXReadOnly):
        def _get(self,endpoint,params=None):
            consent(allow_local,origin,allow_live)
            rows=super()._get(endpoint,params)
            if endpoint==a.CONFIG:
                modes.append(_mode(a.one(rows),origin,self._config.host,key,a.ms(self._clock())))
            elif endpoint in (a.FUNDING_BILLS,a.TRADING_BILLS):
                pages.append(_receipt(key,"funding" if endpoint==a.FUNDING_BILLS else "trading",params,rows))
            return rows

    try:
        with Capture(allow_private=allow_live,transport=transport,config=config,clock=clock) as client:
            result=client.capture(key=key,previous_ms=lo)
        if len(modes)!=1 or not result["pagination_complete"]: a.reject()
        mode,master=modes[0]
        bundle=dict(version=VERSION,origin=origin,scope_tag=result["scope_tag"],master_scope_tag=master,
                    from_ms=lo,mode=mode,capture=result,pages=pages)
        validate_capture(bundle)
        return bundle
    except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError,RecursionError,OSError):
        raise ValueError(a._ERROR) from None


def validate_capture(bundle):
    """Check exact receipt shape, causal capture and normalized bill continuity inputs."""
    _shape(bundle,"version origin scope_tag master_scope_tag from_ms mode capture pages")
    if bundle["version"]!=VERSION or bundle["origin"] not in ("fixture","okx"): a.reject()
    scope=_hash(bundle["scope_tag"]);master=_hash(bundle["master_scope_tag"]);lo=a.ms(bundle["from_ms"])
    c=bundle["capture"];mode=bundle["mode"]
    _shape(c,"origin scope scope_tag started_ms sampled_ms received_ms snapshot pagination_complete bills")
    if (c["scope"]!=a.SCOPE or c["scope_tag"]!=scope or c["origin"]!=bundle["origin"]
            or c["pagination_complete"] is not True or mode["scope_tag"]!=scope or mode["origin"]!=bundle["origin"]
            or (mode["account_role"]=="master")!=(scope==master)): a.reject()
    p=a.validate_projection(c["snapshot"]);hi=a.ms(p["valuation_ms"])
    a.validate_capture_times(c["started_ms"],c["sampled_ms"],c["received_ms"],p)
    if not a.current_valuation(c["started_ms"],c["sampled_ms"],p): a.reject()
    r._mode(mode,c["sampled_ms"])
    if not c["started_ms"]<=mode["received_ms"]<=c["sampled_ms"] or not 0<hi-lo<=2*HOUR: a.reject()
    a.validate_bills(c["bills"],lo,hi)
    pages=bundle["pages"]
    if type(pages) is not list or not 2<=len(pages)<=2*a.MAX_PAGES: a.reject()
    last="funding"; groups={"funding":[],"trading":[]}; requests=set()
    for page in pages:
        _shape(page,"source count request_hash response_hash")
        source=page["source"];count=page["count"];ident=_hash(page["request_hash"]);_hash(page["response_hash"])
        if source not in groups or type(count) is not int or not 0<=count<=a.LIMIT or ident in requests: a.reject()
        if last=="trading" and source!="trading": a.reject()
        requests.add(ident);groups[source].append(count);last=source
    for source,counts in groups.items():
        # Earlier pages must be full. Last page may be full if older boundary
        # proved by the original cursor replay. Reference coverage is additional.
        if not 1<=len(counts)<=a.MAX_PAGES or any(n!=a.LIMIT for n in counts[:-1]): a.reject()
        if sum(counts)<sum(b["source"]==source for b in c["bills"]): a.reject()
    return c


def replay_raw_pages(*,key,scope_tag,from_ms,valuation_ms,source,pages,origin="fixture",allow_local=False,allow_live=False):
    """Replay independent raw export transcript against exact original cursor logic.

    Caller supplies ordered {params, rows} pages for one fixed bill endpoint.
    No network or raw response retention. Returns only normalized bills and
    keyed page commitments. Truncation/extra pages/cursor mismatch fail closed.
    """
    consent(allow_local,origin,allow_live)
    if type(key) is not bytes or len(key)!=32 or source not in ("funding","trading"): a.reject()
    scope=_hash(scope_tag);lo=a.ms(from_ms);hi=a.ms(valuation_ms)
    if not 0<hi-lo<=2*HOUR or type(pages) is not list or not 1<=len(pages)<=a.MAX_PAGES: a.reject()
    receipts=[];idx=0
    class Replay:
        def _get(self,endpoint,params):
            nonlocal idx
            if idx>=len(pages): a.reject()
            page=pages[idx];idx+=1
            _shape(page,"params rows")
            if page["params"]!=params or type(page["rows"]) is not list or len(page["rows"])>a.LIMIT: a.reject()
            if len(canonical(page["rows"]))>a.MAX_BODY: a.reject()
            receipts.append(_receipt(key,source,params,page["rows"]))
            return page["rows"]
    try:
        bills=a.OKXReadOnly._pages(Replay(),source,lo,hi,key)
        if idx!=len(pages): a.reject()
        bills.sort(key=a.bill_order);a.validate_bills(bills,lo,hi)
        return dict(version=VERSION,origin=origin,scope_tag=scope,source=source,from_ms=lo,valuation_ms=hi,
                    bills=bills,pages=receipts,coverage_hash=_digest([source,scope,lo,hi,bills]),real_nav_authorized=False)
    except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError,RecursionError):
        raise ValueError(a._ERROR) from None


def validate_replay(proof,*,source,scope,origin,lo,hi):
    """Validate independently signed replay result without exposing raw IDs."""
    _shape(proof,"version origin scope_tag source from_ms valuation_ms bills pages coverage_hash real_nav_authorized")
    if (proof["version"]!=VERSION or proof["origin"]!=origin or proof["scope_tag"]!=scope
            or proof["source"]!=source or a.ms(proof["from_ms"])!=lo or a.ms(proof["valuation_ms"])!=hi
            or proof["real_nav_authorized"] is not False): a.reject()
    bills=proof["bills"];pages=proof["pages"]
    a.validate_bills(bills,lo,hi)
    if any(b["source"]!=source for b in bills) or proof["coverage_hash"]!=_digest([source,scope,lo,hi,bills]): a.reject()
    if type(pages) is not list or not 1<=len(pages)<=a.MAX_PAGES: a.reject()
    seen=set();total=0
    for idx,page in enumerate(pages):
        _shape(page,"source count request_hash response_hash")
        n=page["count"];ident=_hash(page["request_hash"]);_hash(page["response_hash"])
        if (page["source"]!=source or type(n) is not int or not 0<=n<=a.LIMIT
                or (idx<len(pages)-1 and n!=a.LIMIT) or ident in seen): a.reject()
        seen.add(ident);total+=n
    if total<len(bills): a.reject()
    return bills
