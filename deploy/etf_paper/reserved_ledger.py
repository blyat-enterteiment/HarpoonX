"""Reservation-enforced simulated execution; no broker connectivity."""
from funded_ledger import FundedLedger, number, D, CAP, ASSETS, encode
from contextlib import closing
from decimal import Decimal, localcontext
import json
import hashlib

class ReservedLedger(FundedLedger):
    def __init__(self, path, account, initial_cash=None):
        super().__init__(path, account, initial_cash)
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS reservations (id TEXT PRIMARY KEY, spec TEXT NOT NULL, remaining TEXT NOT NULL, fees TEXT NOT NULL, status TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS reserved_events (id TEXT PRIMARY KEY, spec TEXT NOT NULL, receipt TEXT NOT NULL, sha TEXT NOT NULL)')
    def apply_fill(self, *args, **kwargs):
        raise ValueError('reservation required; use execute')
    def _pending(self, db, exclude=None):
        cash=D(0)
        inventory: dict[str, Decimal] = {}
        buys: dict[str, Decimal] = {}
        fees=D(0)
        for oid,raw,remaining,budget in db.execute("SELECT id,spec,remaining,fees FROM reservations WHERE status='open'"):
            if oid==exclude: continue
            s,side,_,limit,_=json.loads(raw); q=number(remaining); f=number(budget)
            cash+=f; fees+=f
            if side=='buy':
                cash+=q*number(limit); buys[s]=buys.get(s,D(0))+q
            else: inventory[s]=inventory.get(s,D(0))+q
        return cash,inventory,buys,fees
    def _guard(self, db, cash, positions, marks):
        reserved,inventory,buys,fees=self._pending(db)
        if cash<reserved or any(positions.get(s,D(0))<q for s,q in inventory.items()): raise ValueError('reserved resources exceeded')
        equity,gross=self._value(cash,positions,marks)
        if set(buys)-set(marks): raise ValueError('missing pending mark')
        # Conservative: no credit for pending sales; account for adverse buy limit versus mark.
        loss=fees
        for raw,remaining in db.execute("SELECT spec,remaining FROM reservations WHERE status='open'"):
            s,side,_,limit,_=json.loads(raw)
            if side=='buy': loss+=number(remaining)*max(D(0),number(limit)-marks[s])
        if buys and (equity<=loss or gross+sum((q*marks[s] for s,q in buys.items()),D(0))>CAP*(equity-loss)): raise ValueError('reserved exposure cap')
    def reserve(self, oid, symbol, side, qty, limit, fee_budget, marks):
        qty,limit,fee_budget=map(number,(qty,limit,fee_budget)); marks={s:number(p) for s,p in marks.items()}
        if not oid or symbol not in ASSETS or side not in ('buy','sell') or qty<=0 or limit<=0 or fee_budget<0 or symbol not in marks or (symbol=='HCMT' and qty!=qty.to_integral_value()): raise ValueError('invalid reservation')
        raw=encode([symbol,side,str(qty),str(limit),str(fee_budget)])
        with localcontext() as ctx, closing(self.connect()) as db, db:
            ctx.prec=50; db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT spec,status FROM reservations WHERE id=?',(oid,)).fetchone()
            if old:
                if old[0]!=raw: raise ValueError('conflicting reservation')
                return old[1]
            db.execute('INSERT INTO reservations VALUES(?,?,?,?,?)',(oid,raw,str(qty),str(fee_budget),'open'))
            cash,positions=self._state(db)
            self._guard(db,cash,positions,marks)
            return 'open'
    def cancel(self, oid):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT status FROM reservations WHERE id=?',(oid,)).fetchone()
            if not row: raise ValueError('unknown reservation')
            if row[0]=='open': db.execute("UPDATE reservations SET status='canceled' WHERE id=?",(oid,)); return 'canceled'
            return row[0]
    def execute(self, oid,event,qty,price,fee,marks):
        qty,price,fee=map(number,(qty,price,fee)); marks={s:number(p) for s,p in marks.items()}
        if not event or qty<=0 or price<=0 or fee<0: raise ValueError('invalid execution')
        raw=encode([oid,str(qty),str(price),str(fee),{s:str(p) for s,p in marks.items()}])
        with localcontext() as ctx, closing(self.connect()) as db, db:
            ctx.prec=50; db.execute('BEGIN IMMEDIATE')
            prior=db.execute('SELECT spec,receipt,sha FROM reserved_events WHERE id=?',(event,)).fetchone()
            if prior:
                if prior[0]!=raw: raise ValueError('conflicting execution')
                if prior[2]!=hashlib.sha256(encode([self.account,event,prior[0],prior[1]]).encode()).hexdigest(): raise ValueError("receipt integrity failure")
                return json.loads(prior[1])
            row=db.execute('SELECT spec,remaining,fees,status FROM reservations WHERE id=?',(oid,)).fetchone()
            if not row or row[3]!='open': raise ValueError('inactive reservation')
            s,side,_,limit,_=json.loads(row[0]); remaining,budget=map(number,row[1:3]); limit=number(limit)
            if qty>remaining or fee>budget or (side=='buy' and price>limit) or (side=='sell' and price<limit) or (s=='HCMT' and qty!=qty.to_integral_value()): raise ValueError('outside reservation')
            cash,positions=self._state(db); before,oldgross=self._value(cash,positions,marks)
            sign=D(1) if side=='buy' else D(-1); cash-=sign*qty*price+fee; positions[s]=positions.get(s,D(0))+sign*qty
            equity,gross=self._value(cash,positions,marks)
            if gross>CAP*equity and not (side=='sell' and gross*before<oldgross*equity): raise ValueError('exposure cap')
            remaining-=qty; budget-=fee; status='filled' if not remaining else 'open'
            db.execute('UPDATE reservations SET remaining=?,fees=?,status=? WHERE id=?',(str(remaining),str(budget),status,oid))
            self._guard(db,cash,positions,marks)
            db.execute('UPDATE funded_state SET cash=?,positions=? WHERE id=1',(str(cash),encode({s:str(q) for s,q in positions.items() if q})))
            receipt={'event':event,'order':oid,'status':status,'cash':str(cash),'equity':str(equity),'remaining':str(remaining)}
            serialized=encode(receipt)
            sha=hashlib.sha256(encode([self.account,event,raw,serialized]).encode()).hexdigest()
            db.execute('INSERT INTO reserved_events VALUES(?,?,?,?)',(event,raw,serialized,sha))
            return receipt
