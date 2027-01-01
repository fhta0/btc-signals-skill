"""Private append-only evidence and revocation journal with external head pin.

Local monotonicity is transactional. Restoring a whole older database is
detectable only with the independently retained latest head checkpoint.
No networking, signing, credentials, email, agent or NAV authorization.
"""
from contextlib import closing, contextmanager
from copy import deepcopy
import json
import sqlite3
import time

from . import scheduler as q, readiness as r, account_readonly as a
from .account_validation import _shape, _hash
from .account_ledger import _digest
from .contracts import canonical
from .evidence_validation import consent, verify_package, VERSION, MAX_PACKAGE

DB_NAME="certification-evidence.sqlite3"
CHECKPOINT_DB_NAME="shadow-checkpoint.sqlite3"
MAX_EVENTS=128
MAX_BYTES=8_000_000
_EXTRA=(
    """CREATE TABLE evidence_meta (id INTEGER PRIMARY KEY CHECK(id=1), pin TEXT NOT NULL,
        records INTEGER NOT NULL CHECK(records>=0), tail TEXT NOT NULL CHECK(length(tail)=64)) STRICT""",
    """CREATE TABLE evidence_events (seq INTEGER PRIMARY KEY CHECK(seq>0), payload TEXT NOT NULL,
        digest TEXT NOT NULL CHECK(length(digest)=64)) STRICT""",
)


def _reject_peer_database(directory, name):
    """Refuse any peer entry, including dangling links and SQLite sidecars."""
    for suffix in ("","-journal","-wal","-shm"):
        try:
            (directory / (name+suffix)).lstat()
        except FileNotFoundError:
            continue
        a.reject()


def _pin(scope_tag,origin,trust):
    _hash(scope_tag)
    if origin not in ("fixture","okx") or type(trust) is not dict or set(trust)!=set(r.LABELS):
        a.reject()
    for key in trust.values(): _hash(key)
    if len(set(trust.values()))!=len(r.LABELS): a.reject()
    return _digest({"version":VERSION,"scope_tag":scope_tag,"origin":origin,"trust":trust})


def initial_checkpoint(*,scope_tag,origin,trust):
    """Genesis token (retain independently). Not an export or authorization."""
    return _pin(scope_tag,origin,trust)


class EvidenceJournal(q.Scheduler):
    """Explicitly provisioned single-scope, single-trust-set private store.

    Checkpoint is required at open and every operation. Each successful append
    returns a new checkpoint for independent custody; no implicit recovery
    from a stale checkpoint or an older DB. Use a separate journal for key
    rotation (never treat a new journal as continuation of old revocations).
    """
    _db_name=DB_NAME
    _version=VERSION
    _schema=q._SCHEMA+_EXTRA
    _expected={**q._EXPECTED,"evidence_meta":_EXTRA[0],"evidence_events":_EXTRA[1]}

    def __init__(self,directory,*,scope_tag,origin,trust,expected_checkpoint,allow_local=False,
                 allow_live=False,create=False,clock=None):
        consent(allow_local,origin,allow_live)
        if origin=="okx" and clock is not None: a.reject()
        self._scope=scope_tag; self._origin=origin; self._trust=deepcopy(trust)
        self._pin=_pin(scope_tag,origin,self._trust)
        self._open_checkpoint=_hash(expected_checkpoint)
        if create and self._open_checkpoint!=self._pin: a.reject()
        self._allow_local=allow_local; self._allow_live=allow_live
        # This journal has a distinct versioned millisecond storage contract.
        # Scheduler's queue methods remain disabled; only its file/transaction
        # machinery is reused. Never truncate timestamp precision to seconds.
        super().__init__(directory,create=create,clock=clock if clock is not None else lambda:time.time_ns()//1_000_000)

    def _validate_config(self):
        # Scheduler calls this before creating or opening its database.
        _reject_peer_database(self.directory,CHECKPOINT_DB_NAME)

    def _paths(self):
        super()._paths()
        _reject_peer_database(self.directory,CHECKPOINT_DB_NAME)

    def _now(self):
        return a.ms(self._clock())

    def _guard(self):
        consent(self._allow_local,self._origin,self._allow_live)

    def _initialize_extra(self,db):
        db.execute("INSERT INTO evidence_meta VALUES(1,?,0,?)",(self._pin,self._pin))

    def _revocation(self,envelope,now_ms):
        v=r._signed(envelope,"revocations",self._trust)
        _shape(v,"version role origin scope_tag available_ms certificate_key sequence expires_ms revoked_serials")
        if (v["version"]!=r.VERSION or v["scope_tag"]!=self._scope or v["origin"]!=self._origin
                or v["certificate_key"]!=self._trust["certificate"]
                or type(v["sequence"]) is not int or not 0<=v["sequence"]<=2**63-1
                or not a.ms(v["available_ms"])<=now_ms<a.ms(v["expires_ms"])<=v["available_ms"]+r.MAX_REVOCATION_AGE):
            a.reject()
        rows=v["revoked_serials"]
        if type(rows) is not list or len(rows)>4096 or len({_hash(x) for x in rows})!=len(rows):
            a.reject()
        return v

    def _advance(self,event,now,latest,records):
        _shape(event,"kind at value")
        if type(event["at"]) is not int or not 0<=event["at"]<=now: a.reject()
        at=a.ms(event["at"]); value=event["value"]
        if event["kind"]=="revocation":
            v=self._revocation(value,at)
            if latest is not None:
                old=latest["body"]
                if (v["sequence"]<=old["sequence"] or v["available_ms"]<old["available_ms"]
                        or not set(old["revoked_serials"])<=set(v["revoked_serials"])):
                    a.reject()
            return value,records
        if event["kind"]!="candidate" or latest is None or value["revocations"]!=latest:
            a.reject()
        if value["mode"]["scope_tag"]!=self._scope or value["mode"]["origin"]!=self._origin: a.reject()
        # Reject duplicate certificate serials and replayed packages; append-only.
        serial=value["certificate"]["body"]["serial"]
        if serial in records: a.reject()
        verify_package(value,trust=self._trust,now_ms=at)
        records[serial]=value
        return latest,records

    def _validate(self,db,now):
        super()._validate(db,now)
        if db.execute("SELECT 1 FROM jobs LIMIT 1").fetchone() or db.execute("SELECT 1 FROM events LIMIT 1").fetchone(): a.reject()
        count,size=db.execute("SELECT count(*),coalesce(sum(length(payload)),0) FROM evidence_events").fetchone()
        meta=db.execute("SELECT id,pin,records,tail FROM evidence_meta LIMIT 2").fetchall()
        if count>MAX_EVENTS or size>MAX_BYTES or len(meta)!=1 or meta[0][:3]!=(1,self._pin,count): a.reject()
        tail=self._pin; latest=None; records={}; previous=0
        try:
            for index,(seq,raw,digest) in enumerate(db.execute("SELECT seq,payload,digest FROM evidence_events ORDER BY seq"),1):
                if seq!=index or len(raw)>MAX_PACKAGE+128: a.reject()
                event=json.loads(raw,object_pairs_hook=q._unique_pairs)
                if canonical(event)!=raw or _digest([tail,seq,raw])!=digest or event["at"]<previous: a.reject()
                latest,records=self._advance(event,now,latest,records)
                previous=event["at"];tail=digest
        except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError,RecursionError):
            raise ValueError(a._ERROR) from None
        if meta[0][3]!=tail: a.reject()
        return tail,latest,records,count,size

    @contextmanager
    def _read(self, *, include_history=False):
        self._guard()
        try:
            self._paths()
            with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA query_only=ON")
                db.execute("PRAGMA foreign_keys=ON")
                if db.execute("PRAGMA journal_mode").fetchone()!=("delete",): a.reject()
                db.execute("BEGIN")
                self._paths()
                now=self._now()
                result=self._validate(db,now)
                if include_history:
                    events=[(digest,json.loads(raw,object_pairs_hook=q._unique_pairs)) for digest,raw in
                            db.execute("SELECT digest,payload FROM evidence_events ORDER BY seq")]
                    yield now,result,events
                else:
                    yield now,result
                self._paths()
        except (OSError,sqlite3.Error):
            raise ValueError(a._ERROR) from None

    def _open_existing(self):
        with self._read() as (_,result):
            if result[0]!=self._open_checkpoint: a.reject()

    def _append(self,kind,value,expected_checkpoint):
        self._guard()
        _hash(expected_checkpoint)
        try:
            # Freeze input before validation, canonicalization and write.
            raw_value=canonical(value)
            if len(raw_value)>MAX_PACKAGE: a.reject()
            value=json.loads(raw_value,object_pairs_hook=q._unique_pairs)
            with self._tx(include_validation=True) as (db,now,result):
                tail,latest,records,count,size=result
                if tail!=expected_checkpoint: a.reject()
                if kind=="revocation" and latest==value:
                    self._revocation(value,a.ms(now))
                    return {"checkpoint":tail,"status":"unchanged","real_nav_authorized":False}
                if count>=MAX_EVENTS: a.reject()
                event={"kind":kind,"at":now,"value":value}
                raw=canonical(event)
                if len(raw)>MAX_PACKAGE+128 or size+len(raw)>MAX_BYTES: a.reject()
                self._advance(event,now,latest,records)
                digest=_digest([tail,count+1,raw])
                db.execute("INSERT INTO evidence_events VALUES(?,?,?)",(count+1,raw,digest))
                db.execute("UPDATE evidence_meta SET records=records+1,tail=? WHERE id=1",(digest,))
                return {"checkpoint":digest,"status":"recorded","real_nav_authorized":False}
        except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError,RecursionError):
            raise ValueError(a._ERROR) from None

    def record_revocations(self,envelope,*,expected_checkpoint):
        """Persist fresh signed revocations independently of candidate validity."""
        return self._append("revocation",envelope,expected_checkpoint)

    def record_candidate(self,package,*,expected_checkpoint):
        return self._append("candidate",package,expected_checkpoint)

    def audit(self,*,expected_checkpoint):
        """Read-only replay, minimal counters; never return stored evidence."""
        _hash(expected_checkpoint)
        with self._read() as (now,(tail,latest,records,count,_)):
            if tail!=expected_checkpoint: a.reject()
            current=False;active=0
            if latest is not None:
                try:
                    v=self._revocation(latest,a.ms(now))
                    current=True
                    for serial,p in records.items():
                        if serial in v["revoked_serials"]: continue
                        args={k:p[k] for k in ("mode","inventory","reconciliation","truth","certificate","quote_batch","cutoff_ms")}
                        if r.evaluate_readiness(**args,revocations=latest,trust=self._trust,now_ms=now)["status"] in ("fixture_candidate","signed_candidate_only"):
                            active+=1
                except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError,RecursionError):
                    current=False;active=0
            return {"version":VERSION,"records":count,"candidates":len(records),"current_candidates":active,
                    "revocations_current":current,"real_nav_authorized":False,"decision_status":"wait_for_data",
                    "reconciliation_changed":False}

    def _disabled(self,*args,**kwargs):
        a.reject()
    tick=claim=complete=run_once=status=_disabled
    _finish=_event=_disabled
