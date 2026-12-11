"""Isolated PAPER gateway prototype. HMAC authenticates a trusted adapter, not Alpaca itself."""
import hashlib,hmac,json
from uuid import UUID
from contextlib import closing
from decimal import localcontext
from reserved_ledger import ReservedLedger
from funded_ledger import D,CAP,ASSETS,number,encode

ELIGIBLE=frozenset({'KEY6030'})
class Gateway:
    def __init__(self,path,account,key,initial_cash=None):
        if not isinstance(key,bytes) or len(key)<32: raise ValueError('adapter key required')
        self._key=key; self._account=account
        self._book=ReservedLedger(path,account,initial_cash)
        with closing(self._connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS gateway_events (id TEXT PRIMARY KEY, raw TEXT, receipt TEXT, mac TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS gateway_halt (id INTEGER PRIMARY KEY, reason TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS gateway_broker_evidence (id TEXT PRIMARY KEY, raw TEXT NOT NULL, mac TEXT NOT NULL)')
            for table in ('reservations','funded_state','gateway_events','gateway_halt','gateway_broker_evidence'):
                for op in ('INSERT','UPDATE','DELETE'):
                    db.execute(f"CREATE TRIGGER IF NOT EXISTS gate_{table}_{op} BEFORE {op} ON {table} WHEN gateway_authorized()!=1 BEGIN SELECT RAISE(ABORT,'gateway required'); END")
            for op in ('UPDATE','DELETE'):
                db.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_source_{op} BEFORE {op} ON gateway_broker_evidence BEGIN SELECT RAISE(ABORT,'immutable source'); END")
            for table in ('funded_fills','reserved_events'):
                db.execute(f"CREATE TRIGGER IF NOT EXISTS deny_{table} BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT,'legacy route disabled'); END")
            if db.execute('SELECT COUNT(*) FROM funded_fills').fetchone()[0] or db.execute('SELECT COUNT(*) FROM reserved_events').fetchone()[0]:
                raise ValueError('legacy migration required')
            if db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='broker_events'").fetchone(): raise ValueError('legacy broker migration required')
    def _connect(self):
        db=self._book.connect()
        db.create_function('gateway_authorized',0,lambda:1)
        return db
    def _mac(self,domain,obj):
        return hmac.new(self._key,encode([domain,self._account,obj]).encode(),hashlib.sha256).hexdigest()
    def _reserve_locked(self, db, strategy, oid, symbol, side, qty, limit, fee, marks):
        if strategy not in ELIGIBLE: raise ValueError('strategy not eligible')
        qty,limit,fee=map(number,(qty,limit,fee)); marks={s:number(p) for s,p in marks.items()}
        if not oid or symbol not in ASSETS or side not in ('buy','sell') or qty<=0 or limit<=0 or fee<0 or symbol not in marks or (symbol=='HCMT' and qty!=qty.to_integral_value()): raise ValueError('invalid reservation')
        if db.execute('SELECT 1 FROM gateway_halt').fetchone(): raise ValueError('halted')
        raw=encode([symbol,side,str(qty),str(limit),str(fee)])
        old=db.execute('SELECT spec,status FROM reservations WHERE id=?',(oid,)).fetchone()
        if old:
            if old[0]!=raw: raise ValueError('conflicting reservation')
            return old[1]
        db.execute('INSERT INTO reservations VALUES(?,?,?,?,?)',(oid,raw,str(qty),str(fee),'open'))
        cash,positions=self._book._state(db)
        self._book._guard(db,cash,positions,marks)
        return 'open'
    def reserve(self,strategy,oid,symbol,side,qty,limit,fee,marks):
        with localcontext() as ctx,closing(self._connect()) as db,db:
            ctx.prec=50
            db.execute('BEGIN IMMEDIATE')
            return self._reserve_locked(db,strategy,oid,symbol,side,qty,limit,fee,marks)
    def _source(self, db, evidence_id: str):
        row=db.execute('SELECT raw,mac FROM gateway_broker_evidence WHERE id=?',(evidence_id,)).fetchone()
        if row is None:
            return None
        if not hmac.compare_digest(row[1],self._mac('source-stored-v1',[evidence_id,row[0]])):
            raise ValueError('source integrity')
        return json.loads(row[0])
    def _append_source(self, db, evidence_id: str, obj: dict) -> None:
        raw=encode(obj)
        db.execute('INSERT INTO gateway_broker_evidence VALUES(?,?,?)',
                   (evidence_id,raw,self._mac('source-stored-v1',[evidence_id,raw])))
    def claim_submission(self, intent: dict, signature: str, marks: dict) -> bool:
        """Atomically reserve cash and write the irreversible one-attempt claim."""
        if not hmac.compare_digest(self._mac('submit-intent-v1',intent),signature):
            raise ValueError('unauthenticated intent')
        cid=intent['client_order_id']
        expected=self._mac('client-order-v1',[intent['day'],intent['symbol'],intent['side']])
        if cid!='hx-'+expected[:40] or intent['side']!='buy' or intent['type']!='limit' or intent['time_in_force']!='day' or intent['extended_hours'] is not False:
            raise ValueError('invalid first-campaign intent')
        eid='submit-intent:'+cid
        with localcontext() as ctx,closing(self._connect()) as db,db:
            ctx.prec=50
            db.execute('BEGIN IMMEDIATE')
            old=self._source(db,eid)
            if old is not None:
                if old!=intent: raise ValueError('conflicting submission intent')
                return False
            if db.execute('SELECT 1 FROM reservations WHERE id=?',(cid,)).fetchone():
                raise ValueError('orphan reservation')
            self._reserve_locked(db,'KEY6030',cid,intent['symbol'],intent['side'],intent['qty'],
                                 intent['limit_price'],intent['fee_budget'],marks)
            self._append_source(db,eid,intent)
            return True
    def bind_submission(self, order: dict, signature: str) -> str:
        """Attach an authenticated broker UUID to the original reserved capital."""
        if not hmac.compare_digest(self._mac('submit-bind-v1',order),signature):
            raise ValueError('unauthenticated order binding')
        cid=order['client_order_id']
        oid=str(UUID(order['id']))
        with closing(self._connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            intent=self._source(db,'submit-intent:'+cid)
            if intent is None:
                raise ValueError('unknown submission intent')
            if any(order.get(k)!=intent[k] for k in ('symbol','side','type','time_in_force','extended_hours')):
                raise ValueError('order binding mismatch')
            if number(order['qty'])!=number(intent['qty']) or number(order['limit_price'])!=number(intent['limit_price']):
                raise ValueError('order binding amounts')
            if order.get('replaced_by') or order.get('replaces') or order.get('order_class') not in (None,'','simple'):
                raise ValueError('unsupported order binding')
            binding={'client_order_id':cid,'order_id':oid,'intent_mac':self._mac('submit-intent-v1',intent)}
            eid='submit-bound:'+cid
            prior=self._source(db,eid)
            if prior is not None:
                if prior!=binding or not db.execute('SELECT 1 FROM reservations WHERE id=?',(oid,)).fetchone():
                    raise ValueError('order binding conflict')
                return oid
            if db.execute('SELECT 1 FROM reservations WHERE id=?',(oid,)).fetchone():
                raise ValueError('broker UUID already assigned')
            row=db.execute('SELECT spec,remaining,fees,status FROM reservations WHERE id=?',(cid,)).fetchone()
            if not row or row[3]!='open':
                raise ValueError('missing open intent reservation')
            spec=json.loads(row[0])
            if spec[:2]!=[intent['symbol'],intent['side']] or any(number(a)!=number(b) for a,b in zip(spec[2:],(intent['qty'],intent['limit_price'],intent['fee_budget']))) or number(row[1])!=number(intent['qty']) or number(row[2])!=number(intent['fee_budget']):
                raise ValueError('intent reservation mismatch')
            db.execute('UPDATE reservations SET id=? WHERE id=?',(oid,cid))
            self._append_source(db,eid,binding)
            self._append_source(db,'submit-receipt:'+cid,order)
            return oid
    def submission_intents(self) -> list[tuple[dict, dict | None]]:
        """Verify all durable claims and bindings; never treat absence as a retry permit."""
        with closing(self._connect()) as db:
            result=[]
            for (eid,) in db.execute("SELECT id FROM gateway_broker_evidence WHERE id LIKE 'submit-intent:%' ORDER BY id"):
                intent=self._source(db,eid)
                if intent is None or eid!='submit-intent:'+intent['client_order_id']:
                    raise ValueError('intent identity')
                binding=self._source(db,'submit-bound:'+intent['client_order_id'])
                if binding is not None:
                    observed=self._source(db,'submit-receipt:'+intent['client_order_id'])
                    if observed is None or observed.get('id')!=binding['order_id'] or observed.get('client_order_id')!=intent['client_order_id']:
                        raise ValueError('binding receipt missing')
                    if binding['intent_mac']!=self._mac('submit-intent-v1',intent) or binding['client_order_id']!=intent['client_order_id']:
                        raise ValueError('binding integrity')
                rid=intent['client_order_id'] if binding is None else binding['order_id']
                if not db.execute('SELECT 1 FROM reservations WHERE id=?',(rid,)).fetchone():
                    raise ValueError('missing submission reservation')
                result.append((intent,binding))
            return result
    def ingest(self,event,signature,marks):
        if not hmac.compare_digest(self._mac('adapter-v1',event),signature): raise ValueError('unauthenticated receipt')
        eid,oid,s,side=(event[k] for k in ('id','order','symbol','side'))
        q,p,f=map(number,(event['qty'],event['price'],event['fee']))
        if not eid or not oid or not s or side not in ('buy','sell') or q<=0 or p<=0 or f<0: raise ValueError('invalid receipt')
        raw=encode(event); marks={k:number(v) for k,v in marks.items()}
        with localcontext() as ctx,closing(self._connect()) as db,db:
            ctx.prec=50; db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT raw,receipt,mac FROM gateway_events WHERE id=?',(eid,)).fetchone()
            if old:
                if old[0]!=raw or not hmac.compare_digest(old[2],self._mac('journal-v1',[eid,old[0],old[1]])): raise ValueError('receipt conflict')
                return json.loads(old[1])
            cash,pos=self._book._state(db); flags=[]
            row=db.execute('SELECT spec,remaining,fees,status FROM reservations WHERE id=?',(oid,)).fetchone()
            if row and row[3]=='open' and json.loads(row[0])[:2]==[s,side]:
                remaining,budget=map(number,row[1:3]); limit=number(json.loads(row[0])[3])
                if q>remaining or f>budget or (side=='buy' and p>limit) or (side=='sell' and p<limit): flags.append('reservation_breach')
                rem=max(D(0),remaining-q); budget=max(D(0),budget-f)
                db.execute('UPDATE reservations SET remaining=?,fees=?,status=? WHERE id=?',(str(rem),str(budget),'open' if rem else 'filled',oid))
            else: flags.append('unmatched_fill')
            sign=D(1) if side=='buy' else D(-1); cash-=sign*q*p+f; pos[s]=pos.get(s,D(0))+sign*q; pos={k:v for k,v in pos.items() if v}
            if s not in ASSETS or (s=='HCMT' and q!=q.to_integral_value()): flags.append('asset_breach')
            try:
                equity,gross=self._book._value(cash,pos,marks)
                if gross>CAP*equity: flags.append('exposure_cap')
                self._book._guard(db,cash,pos,marks)
            except ValueError: flags.append('reconciliation_required')
            if flags: db.execute('INSERT OR IGNORE INTO gateway_halt VALUES(1,?)',(encode(flags),))
            receipt={'id':eid,'cash':str(cash),'flags':flags}; serialized=encode(receipt)
            db.execute('UPDATE funded_state SET cash=?,positions=? WHERE id=1',(str(cash),encode({k:str(v) for k,v in pos.items()})))
            db.execute('INSERT INTO gateway_events VALUES(?,?,?,?)',(eid,raw,serialized,self._mac('journal-v1',[eid,raw,serialized])))
            return receipt
    def remember_broker(self, evidence_id: str, raw: dict, signature: str) -> bool:
        """Append authenticated source facts without a second accounting ledger."""
        if not evidence_id or not hmac.compare_digest(self._mac('source-v1',[evidence_id,raw]),signature):
            raise ValueError('unauthenticated source')
        body=encode(raw)
        mac=self._mac('source-stored-v1',[evidence_id,body])
        with closing(self._connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT raw,mac FROM gateway_broker_evidence WHERE id=?',(evidence_id,)).fetchone()
            if old:
                if old!=(body,mac): raise ValueError('source conflict')
                return False
            db.execute('INSERT INTO gateway_broker_evidence VALUES(?,?,?)',(evidence_id,body,mac))
            return True
    def block(self, reason: str) -> None:
        with closing(self._connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT OR IGNORE INTO gateway_halt VALUES(1,?)',(encode([reason]),))
    def confirm_cancel(self, order: dict, signature: str) -> str:
        """Release only a terminal broker order with all fills already accounted for."""
        if not hmac.compare_digest(self._mac('cancel-v1',order),signature): raise ValueError('unauthenticated cancellation')
        oid=str(UUID(order['id']))
        status=order['status']
        if status not in ('canceled','expired') or order.get('replaced_by') or order.get('replaces'):
            raise ValueError('nonterminal or replaced order')
        if order.get('type')!='limit' or order.get('order_class') not in ('','simple',None):
            raise ValueError('unsupported order class')
        if not order.get('canceled_at' if status=='canceled' else 'expired_at'): raise ValueError('missing terminal timestamp')
        qty,filled,limit=map(number,(order['qty'],order['filled_qty'],order['limit_price']))
        if not 0<=filled<qty: raise ValueError('invalid canceled quantity')
        evidence_id='terminal:'+oid
        raw=encode(order); mac=self._mac('source-stored-v1',[evidence_id,raw])
        with closing(self._connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM gateway_halt').fetchone(): raise ValueError('halted')
            row=db.execute('SELECT spec,remaining,status FROM reservations WHERE id=?',(oid,)).fetchone()
            if not row: raise ValueError('unknown reservation')
            spec=json.loads(row[0])
            if spec[:2]!=[order['symbol'],order['side']] or number(spec[2])!=qty or number(spec[3])!=limit:
                raise ValueError('order reservation mismatch')
            prior=db.execute('SELECT raw,mac FROM gateway_broker_evidence WHERE id=?',(evidence_id,)).fetchone()
            if prior:
                if prior!=(raw,mac) or row[2]!='canceled': raise ValueError('terminal receipt conflict')
                return 'canceled'
            if row[2]!='open' or number(row[1])!=qty-filled: raise ValueError('unreconciled remaining quantity')
            total=D(0)
            for eid,body,receipt,stored in db.execute('SELECT id,raw,receipt,mac FROM gateway_events'):
                if not hmac.compare_digest(stored,self._mac('journal-v1',[eid,body,receipt])): raise ValueError('journal integrity')
                event=json.loads(body)
                if event['order']==oid:
                    if event['symbol']!=spec[0] or event['side']!=spec[1] or json.loads(receipt)['flags']:
                        raise ValueError('unreconciled fill')
                    total+=number(event['qty'])
            if total!=filled: raise ValueError('missing partial fills')
            db.execute("UPDATE reservations SET status='canceled',remaining='0',fees='0' WHERE id=?",(oid,))
            db.execute('INSERT INTO gateway_broker_evidence VALUES(?,?,?)',(evidence_id,raw,mac))
            return 'canceled'
    def snapshot(self,marks): return self._book.snapshot(marks)
