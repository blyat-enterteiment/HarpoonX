"""Isolated funded replay ledger. No broker submission authority."""
import sqlite3
from decimal import Decimal, localcontext
from contextlib import closing
import json
import hashlib

D = Decimal
CAP = D("0.90")
ASSETS = frozenset(("TMF","TMV","TQQQ","SPXL","HIBL","HCMT"))

def number(value):
    if isinstance(value, (float, bool)):
        raise ValueError("exact decimal required")
    x = D(value)
    if not x.is_finite():
        raise ValueError("nonfinite")
    return x

def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))

class FundedLedger:
    """Single writer for simulated fills; SQLite transaction is the authority."""
    def __init__(self, path, account, initial_cash=None):
        self.path = path
        self.account = account
        if not account or str(path) == ":memory:":
            raise ValueError("persistent account required")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS funded_state (id INTEGER PRIMARY KEY CHECK(id=1), account TEXT NOT NULL, cash TEXT NOT NULL, positions TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS funded_fills (event TEXT PRIMARY KEY, payload TEXT NOT NULL, receipt TEXT NOT NULL, receipt_sha TEXT NOT NULL)")
            if "receipt_sha" not in {r[1] for r in db.execute("PRAGMA table_info(funded_fills)")}:
                raise ValueError("legacy ledger requires verified migration")
            row = db.execute("SELECT account FROM funded_state").fetchone()
            if row is None:
                if initial_cash is None or number(initial_cash) <= 0:
                    raise ValueError("funded genesis required")
                db.execute("INSERT INTO funded_state VALUES(1,?,?,?)",(account,str(number(initial_cash)),"{}"))
            elif row[0] != account:
                raise ValueError("account mismatch")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.create_function("gateway_authorized",0,lambda:0)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        return db

    def _state(self, db):
        account,cash,positions = db.execute("SELECT account,cash,positions FROM funded_state WHERE id=1").fetchone()
        if account != self.account:
            raise ValueError("account mismatch")
        return number(cash), {s:number(q) for s,q in json.loads(positions).items()}

    @staticmethod
    def _value(cash, positions, marks):
        if set(positions)-set(marks) or set(marks)-ASSETS:
            raise ValueError("missing or unexpected mark")
        if cash < 0 or any(q < 0 for q in positions.values()) or any(p <= 0 for p in marks.values()):
            raise ValueError("invalid state")
        gross = sum((q*marks[s] for s,q in positions.items()),D(0))
        equity = cash+gross
        if equity <= 0:
            raise ValueError("nonpositive equity")
        return equity,gross

    def snapshot(self, marks):
        marks = {s:number(p) for s,p in marks.items()}
        with localcontext() as ctx, closing(self.connect()) as db:
            ctx.prec = 50
            cash,positions = self._state(db)
            equity,gross = self._value(cash,positions,marks)
            return {"cash":cash,"positions":positions,"equity":equity,"gross":gross}

    def apply_fill(self, event, symbol, side, qty, price, fee, marks):
        if not event or symbol not in ASSETS or side not in ("buy","sell"):
            raise ValueError("invalid fill")
        qty,price,fee = map(number,(qty,price,fee))
        marks = {s:number(p) for s,p in marks.items()}
        if qty<=0 or price<=0 or fee<0 or symbol not in marks or (symbol=="HCMT" and qty!=qty.to_integral_value()):
            raise ValueError("invalid fill amounts")
        raw=encode([symbol,side,str(qty),str(price),str(fee),{s:str(p) for s,p in marks.items()}])
        with localcontext() as ctx, closing(self.connect()) as db, db:
            ctx.prec=50
            db.execute("BEGIN IMMEDIATE")
            prior=db.execute("SELECT payload,receipt,receipt_sha FROM funded_fills WHERE event=?",(event,)).fetchone()
            if prior:
                if prior[0]!=raw: raise ValueError("conflicting event")
                expected = hashlib.sha256(encode([self.account,event,prior[0],prior[1]]).encode()).hexdigest()
                if expected != prior[2]:
                    raise ValueError("receipt integrity failure")
                receipt = json.loads(prior[1])
                if receipt.get("event") != event or receipt.get("sha256") != hashlib.sha256(raw.encode()).hexdigest():
                    raise ValueError("receipt identity failure")
                return receipt
            cash,positions=self._state(db)
            before,old_gross=self._value(cash,positions,marks)
            sign=D(1) if side=="buy" else D(-1)
            cash-=sign*qty*price+fee
            positions[symbol]=positions.get(symbol,D(0))+sign*qty
            equity,gross=self._value(cash,positions,marks)
            if gross>CAP*equity and not (side=="sell" and gross*before<old_gross*equity):
                raise ValueError("exposure cap")
            positions={s:q for s,q in positions.items() if q}
            receipt={"event":event,"equity":str(equity),"cash":str(cash),"gross":str(gross),"sha256":hashlib.sha256(raw.encode()).hexdigest()}
            db.execute("UPDATE funded_state SET cash=?,positions=? WHERE id=1",(str(cash),encode({s:str(q) for s,q in positions.items()})))
            serialized = encode(receipt)
            receipt_sha = hashlib.sha256(encode([self.account,event,raw,serialized]).encode()).hexdigest()
            db.execute("INSERT INTO funded_fills VALUES(?,?,?,?)",(event,raw,serialized,receipt_sha))
            return receipt

def funded_plan(ledger, marks, core, renew, planner):
    """Use the unchanged KEY planner with marked, funded equity."""
    state=ledger.snapshot(marks)
    positions={s:{"qty":str(q),"market_value":str(q*number(marks[s]))} for s,q in state["positions"].items()}
    return planner(positions,state["equity"],core,renew)
