"""Isolated PAPER gateway prototype. HMAC authenticates a trusted adapter, not Alpaca itself."""
import hashlib,hmac,json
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
            for table in ('reservations','funded_state','gateway_events','gateway_halt'):
                for op in ('INSERT','UPDATE','DELETE'):
                    db.execute(f"CREATE TRIGGER IF NOT EXISTS gate_{table}_{op} BEFORE {op} ON {table} WHEN gateway_authorized()!=1 BEGIN SELECT RAISE(ABORT,'gateway required'); END")
            for table in ('funded_fills','reserved_events'):
                db.execute(f"CREATE TRIGGER IF NOT EXISTS deny_{table} BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT,'legacy route disabled'); END")
                if db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]: raise ValueError('legacy migration required')
            if db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='broker_events'").fetchone(): raise ValueError('legacy broker migration required')
    def _connect(self):
        db=self._book.connect()
        db.create_function('gateway_authorized',0,lambda:1)
        return db
    def _mac(self,domain,obj):
        return hmac.new(self._key,encode([domain,self._account,obj]).encode(),hashlib.sha256).hexdigest()
    def reserve(self,strategy,oid,symbol,side,qty,limit,fee,marks):
        if strategy not in ELIGIBLE: raise ValueError('strategy not eligible')
        # Serialize halt check and reservation in the same transaction.
        qty,limit,fee=map(number,(qty,limit,fee)); marks={s:number(p) for s,p in marks.items()}
        if not oid or symbol not in ASSETS or side not in ('buy','sell') or qty<=0 or limit<=0 or fee<0 or symbol not in marks or (symbol=='HCMT' and qty!=qty.to_integral_value()): raise ValueError('invalid reservation')
        raw=encode([symbol,side,str(qty),str(limit),str(fee)])
        with localcontext() as ctx,closing(self._connect()) as db,db:
            ctx.prec=50; db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM gateway_halt').fetchone(): raise ValueError('halted')
            old=db.execute('SELECT spec,status FROM reservations WHERE id=?',(oid,)).fetchone()
            if old:
                if old[0]!=raw: raise ValueError('conflicting reservation')
                return old[1]
            db.execute('INSERT INTO reservations VALUES(?,?,?,?,?)',(oid,raw,str(qty),str(fee),'open'))
            self._book._guard(db,*self._book._state(db),marks)
            return 'open'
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
    def snapshot(self,marks): return self._book.snapshot(marks)
