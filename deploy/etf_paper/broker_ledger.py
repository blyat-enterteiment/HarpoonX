"""Offline broker receipt ingestion. Caller authentication is NOT implemented.
Separate journal records facts even when they violate the simulated mandate.
"""
from reserved_ledger import ReservedLedger
from funded_ledger import D, CAP, ASSETS, number, encode
from contextlib import closing
from decimal import localcontext
import hashlib,json

class BrokerLedger(ReservedLedger):
    def __init__(self,path,account,initial_cash=None):
        super().__init__(path,account,initial_cash)
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS broker_events (id TEXT PRIMARY KEY, raw TEXT NOT NULL, receipt TEXT NOT NULL, sha TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS broker_halt (id INTEGER PRIMARY KEY CHECK(id=1), reason TEXT NOT NULL)')
    def reserve(self,*args,**kwargs):
        raise ValueError('offline broker ingestion only; submission disabled')
    def execute(self,*args,**kwargs):
        raise ValueError('simulated execution disabled')
    def cancel(self,*args,**kwargs):
        raise ValueError('broker cancellation reconciliation not implemented')
    def ingest(self,event,order,symbol,side,qty,price,fee,marks):
        qty,price,fee=map(number,(qty,price,fee)); marks={s:number(p) for s,p in marks.items()}
        if not event or not order or not symbol or side not in ('buy','sell') or qty<=0 or price<=0 or fee<0: raise ValueError('malformed receipt')
        raw=encode([order,symbol,side,str(qty),str(price),str(fee)])
        with localcontext() as ctx, closing(self.connect()) as db, db:
            ctx.prec=50; db.execute('BEGIN IMMEDIATE')
            prior=db.execute('SELECT raw,receipt,sha FROM broker_events WHERE id=?',(event,)).fetchone()
            if prior:
                if prior[0]!=raw or prior[2]!=self._hash(event,prior[0],prior[1]): raise ValueError('receipt conflict or corruption')
                return json.loads(prior[1])
            cash,positions=self._state(db); sign=D(1) if side=='buy' else D(-1)
            cash-=sign*qty*price+fee; positions[symbol]=positions.get(symbol,D(0))+sign*qty
            positions={s:q for s,q in positions.items() if q}
            flags=[]
            if symbol not in ASSETS: flags.append('unexpected_asset')
            if cash<0: flags.append('negative_cash')
            if any(q<0 for q in positions.values()): flags.append('short_inventory')
            if symbol=='HCMT' and qty!=qty.to_integral_value(): flags.append('fractional_hcmt')
            # Reservation lifecycle remains separate; never silently release it.
            flags.append('broker_reservation_reconciliation_required')
            equity=None
            if set(positions)<=set(marks) and all(p>0 for p in marks.values()):
                equity=cash+sum((q*marks[s] for s,q in positions.items()),D(0))
                gross=sum((abs(q)*marks[s] for s,q in positions.items()),D(0))
                if equity<=0 or gross>CAP*equity: flags.append('exposure_cap')
            else: flags.append('missing_marks')
            receipt={'event':event,'cash':str(cash),'equity':None if equity is None else str(equity),'flags':flags}
            serialized=encode(receipt)
            db.execute('UPDATE funded_state SET cash=?,positions=? WHERE id=1',(str(cash),encode({s:str(q) for s,q in positions.items()})))
            db.execute('INSERT INTO broker_events VALUES(?,?,?,?)',(event,raw,serialized,self._hash(event,raw,serialized)))
            db.execute('INSERT OR IGNORE INTO broker_halt VALUES(1,?)',(encode(flags),))
            return receipt
    def _hash(self,event,raw,receipt):
        return hashlib.sha256(encode([self.account,event,raw,receipt]).encode()).hexdigest()
    def reconcile(self,cash,positions):
        with closing(self.connect()) as db:
            actual,held=self._state(db)
            return actual==number(cash) and held=={s:number(q) for s,q in positions.items() if number(q)!=0}
