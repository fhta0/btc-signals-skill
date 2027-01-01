"""Separate, explicitly provisioned checkpoint custody and read-only recovery drill.

Independent physical protection and freshness remain operator responsibilities.
Vault cannot detect coordinated rollback of all copies or prove independence.
"""
from contextlib import closing, contextmanager
import sqlite3
import time
from . import scheduler as q, account_readonly as a, evidence_journal as j
from .account_validation import _hash
from .shadow_collection import VERSION, consent

DB_NAME=j.CHECKPOINT_DB_NAME
_EXTRA="""CREATE TABLE checkpoint (id INTEGER PRIMARY KEY CHECK(id=1), pin TEXT NOT NULL,
    records INTEGER NOT NULL CHECK(records>=0), tail TEXT NOT NULL) STRICT"""


class CheckpointVault(q.Scheduler):
    _db_name=DB_NAME
    _version=VERSION
    _schema=q._SCHEMA+(_EXTRA,)
    _expected={**q._EXPECTED,"checkpoint":_EXTRA}

    def __init__(self,directory,*,scope_tag,origin,trust,expected_checkpoint,
                 allow_local=False,allow_live=False,create=False,clock=None):
        consent(allow_local,origin,allow_live)
        if origin=="okx" and clock is not None: a.reject()
        self._origin=origin;self._local=allow_local;self._live=allow_live
        self._pin=j.initial_checkpoint(scope_tag=scope_tag,origin=origin,trust=trust)
        self._expected_head=_hash(expected_checkpoint)
        if create and self._expected_head!=self._pin: a.reject()
        super().__init__(directory,create=create,clock=clock if clock is not None else lambda:time.time_ns()//1_000_000)

    def _validate_config(self):
        j._reject_peer_database(self.directory,j.DB_NAME)

    def _paths(self):
        super()._paths()
        j._reject_peer_database(self.directory,j.DB_NAME)

    def _guard(self):
        consent(self._local,self._origin,self._live)

    def _now(self):
        return a.ms(self._clock())

    def _initialize_extra(self,db):
        db.execute("INSERT INTO checkpoint VALUES(1,?,0,?)",(self._pin,self._pin))

    def _validate(self,db,now):
        super()._validate(db,now)
        row=db.execute("SELECT id,pin,records,tail FROM checkpoint LIMIT 2").fetchall()
        if (len(row)!=1 or row[0][:2]!=(1,self._pin) or not 0<=row[0][2]<=j.MAX_EVENTS
                or (row[0][2]==0)!=(row[0][3]==self._pin)
                or db.execute("SELECT 1 FROM jobs LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM events LIMIT 1").fetchone()): a.reject()
        return row[0][2],_hash(row[0][3])

    @contextmanager
    def _read(self):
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
                yield self._validate(db,self._now())
                self._paths()
        except (OSError,sqlite3.Error):
            raise ValueError(a._ERROR) from None

    def _open_existing(self):
        with self._read() as (_,tail):
            if tail!=self._expected_head: a.reject()

    def _separate(self,journal):
        self._guard()
        if (type(journal) is not j.EvidenceJournal or journal._pin!=self._pin or
                self.directory.is_relative_to(journal.directory) or journal.directory.is_relative_to(self.directory)): a.reject()

    def advance(self,journal,*,expected_previous,expected_checkpoint):
        """Compare-and-swap custody after verified descendant; never reset lineage."""
        self._separate(journal);_hash(expected_previous);_hash(expected_checkpoint)
        # Keep journal's read transaction open through durable vault commit.
        with journal._read(include_history=True) as (_,result,events):
            tail,_,_,count,_=result
            if tail!=expected_checkpoint: a.reject()
            chain=[self._pin]+[digest for digest,_ in events]
            with self._tx(include_validation=True) as (db,now,prior):
                n,old=prior
                if old!=expected_previous or n>count or chain[n]!=old: a.reject()
                if n!=count:
                    db.execute("UPDATE checkpoint SET records=?,tail=? WHERE id=1",(count,tail))
                return {"checkpoint":tail,"records":count,"real_nav_authorized":False}

    def inspect(self,*,expected_checkpoint):
        _hash(expected_checkpoint)
        with self._read() as (count,tail):
            if tail!=expected_checkpoint: a.reject()
            return {"checkpoint":tail,"records":count,"real_nav_authorized":False}

    def verify_recovery(self,restored,*,expected_checkpoint):
        """Read-only restored copy drill, never copies or repairs a database."""
        self._separate(restored);_hash(expected_checkpoint)
        with restored._read() as (_,result):
            tail,_,_,count,_=result
            with self._read() as (n,head):
                if tail!=head or head!=expected_checkpoint or n!=count: a.reject()
                return {"status":"checkpoint_matched","records":count,"real_nav_authorized":False}

    def _disabled(self,*args,**kw):
        a.reject()
    tick=claim=complete=run_once=status=_disabled
    _finish=_event=_disabled
