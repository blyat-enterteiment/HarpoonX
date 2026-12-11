"""Authenticated PAPER polling adapter for the existing funded gateway.
No trading endpoint. Unmodeled cash activities are retained and block posting.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, Callable, Mapping
from threading import Lock
from uuid import UUID

from alpaca_reader import PaperReader
from funded_ledger import ASSETS, CAP, encode, number
from gateway import Gateway
from paper_submit import recover_submissions, submission_lock
from ops11_audit import verify_guards
from operational_acceptance import digest, open_orders, require, stamp, validate_fills

D = Decimal
ROOT = Path('/var/data')


def open_bound(env: Mapping[str, str], root: Path = ROOT) -> tuple[Gateway, dict[str, Any]]:
    require(root.is_dir() and root.resolve()==root and os.path.ismount(root),'mount_unavailable')
    source=root/'key6030-broker-genesis.sqlite'
    target=root/'key6030-funded-gateway.sqlite'
    require(source.is_file() and target.is_file() and not source.is_symlink() and not target.is_symlink(),'bound_gateway_missing')
    with closing(sqlite3.connect(source.as_uri()+'?mode=ro',uri=True)) as db:
        raw,sha=db.execute('SELECT raw,sha FROM genesis WHERE id=1').fetchone()
    g=json.loads(raw)
    require(digest(g)==sha and g['role']=='broker_genesis_evidence_only','genesis_integrity')
    key=hmac.new(env['APCA_API_SECRET_KEY'].encode(),b'HarpoonX funded gateway v1',hashlib.sha256).digest()
    mac=hmac.new(key,encode(['genesis-v1',g['account_fingerprint'],sha]).encode(),hashlib.sha256).hexdigest()
    with closing(sqlite3.connect(target.as_uri()+'?mode=ro',uri=True)) as db:
        require(db.execute('SELECT sha,mac FROM gateway_genesis WHERE id=1').fetchone()==(sha,mac),'gateway_binding')
        verify_guards(db)
    book=Gateway(target,g['account_fingerprint'],key)
    require(number(g['strategy_budget'])==D('20000') and number(g['excluded_cash_offset'])>=0 and number(g['broker_cash'])-number(g['excluded_cash_offset'])==D('20000'),'capital_binding')
    return book,g


def read_state(reader: PaperReader) -> tuple[Decimal, dict[str, Decimal], dict[str, Decimal], list[str]]:
    a=reader._account(); rows=reader._get('/v2/positions'); orders=open_orders(reader); b=reader._account()
    require(all(a[k]==b[k] for k in ('cash','equity','portfolio_value','status','account_blocked','trading_blocked','trade_suspended_by_user')),'unstable_account')
    require(b['status']=='ACTIVE' and all(b[k] is False for k in ('account_blocked','trading_blocked','trade_suspended_by_user')),'account_blocked')
    cash,equity=map(number,(b['cash'],b['equity']))
    pos: dict[str,Decimal]={}; marks: dict[str,Decimal]={}; gross=D(0)
    for row in rows:
        s=row['symbol']; q=number(row['qty']); value=number(row['market_value'])
        require(s not in pos and s in ASSETS and q>0 and value>0,'invalid_inventory')
        require(s!='HCMT' or q==q.to_integral_value(),'fractional_HCMT')
        pos[s]=q; marks[s]=value/q; gross+=value
    require(abs(cash+gross-equity)<=D('.01') and abs(number(b['portfolio_value'])-equity)<=D('.01'),'broker_accounting')
    return cash,pos,marks,orders


def reconcile(reader: PaperReader, book: Gateway, g: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    with submission_lock(book), localcontext() as ctx:
        ctx.prec=50
        return _reconcile(reader,book,g,now)


def _reconcile(reader: PaperReader, book: Gateway, g: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    require(now.tzinfo is not None,'naive_clock')
    require(digest(['paper-account',reader.account])==g['account_fingerprint'],'account_binding')
    unresolved=recover_submissions(reader,book)
    if unresolved:
        return {'status':'submission_unresolved','unresolved_submissions':unresolved,'ledger_reconciled':False,'fees_reconciled':False,'execution_reconciled':False}
    start=g['fill_window_start']; end=now.astimezone(timezone.utc).isoformat().replace('+00:00','Z')
    before=read_state(reader)
    activities=reader.activities(start,end)
    fills=reader.fills(start,end)
    validate_fills(fills,start,end)
    require({r['id']:r for r in fills}=={r['id']:r for r in activities if r['activity_type']=='FILL'},'activity_crosscheck')
    with closing(book._connect()) as db:
        ids=[r[0] for r in db.execute("SELECT id FROM reservations WHERE status='open' ORDER BY id")]
        old_sources={r[0] for r in db.execute("SELECT id FROM gateway_broker_evidence WHERE id LIKE 'activity:%'")}
    require(len(ids)<=100,'reservation_batch_limit')
    terminal=[]
    for oid in ids:
        order=reader.order(str(UUID(oid)))
        if order['status'] in ('canceled','expired'):
            require(stamp(start)<=stamp(order['canceled_at' if order['status']=='canceled' else 'expired_at'])<=stamp(end),'terminal_time')
            keys=('id','symbol','side','type','order_class','qty','filled_qty','limit_price','status','canceled_at','expired_at','replaced_by','replaces')
            terminal.append({k:order.get(k) for k in keys})
    after=read_state(reader)
    require(before[:2]==after[:2] and before[3]==after[3],'snapshot_moved')
    require(reader.activities(start,end)==activities,'activity_snapshot_moved')
    new=0
    for r in activities:
        eid='activity:'+r['id']
        new+=book.remember_broker(eid,r,book._mac('source-v1',[eid,r]))
    require(old_sources<={'activity:'+r['id'] for r in activities},'historical_receipt_missing')
    # No fee is inferred from a fill alone. Only a completely reconciled PAPER
    # cash/inventory history without non-trade cash movements can post fee=0.
    cash=number(g['strategy_budget']); positions: dict[str,Decimal]={}; cumulative: dict[str,Decimal]={}
    for r in fills:
        q=number(r['qty']); p=number(r['price']); oid=r['order_id']; s=r['symbol']
        cumulative[oid]=cumulative.get(oid,D(0))+q
        require(cumulative[oid]==number(r['cum_qty']),'incomplete_order_history')
        signed=q if r['side']=='buy' else -q
        cash-=signed*p; positions[s]=positions.get(s,D(0))+signed
    positions={s:q for s,q in positions.items() if q}
    nontrade=len(activities)-len(fills)
    # FEE is a nontrade cash movement; its order attribution is not guaranteed.
    # Keep every authenticated source, report actual debits, never allocate an
    # unidentified account-level charge to a KEY fill or invent a fee.
    fee_rows=[r for r in activities if r['activity_type']=='FEE']
    observed_fee_debits=D(0)
    fee_amounts_valid=True
    for row in fee_rows:
        try:
            net=number(row['net_amount'])
            require(net<=0,'unexpected_fee_credit')
            observed_fee_debits-=net
        except (ArithmeticError, KeyError, TypeError, ValueError):
            fee_amounts_valid=False
    if nontrade or cash!=after[0]-number(g['excluded_cash_offset']) or positions!=after[1]:
        book.block('unmodeled_activity_or_cash_inventory_mismatch')
        return {'status':'blocked_accounting','new_source_receipts':new,'fill_count':len(fills),'nontrade_count':nontrade,'ledger_reconciled':False,'fees_reconciled':False,'observed_fee_count':len(fee_rows),'observed_fee_debits':str(observed_fee_debits) if fee_amounts_valid else None,'fee_attribution_pending':bool(fee_rows)}
    # Do not attribute unrelated PAPER activity to KEY. Preserve source evidence first.
    with closing(book._connect()) as db:
        known={r[0] for r in db.execute('SELECT id FROM reservations')}
        halted=bool(db.execute('SELECT 1 FROM gateway_halt').fetchone())
    if halted or not {r['order_id'] for r in fills}<=known or not set(after[3])<=known:
        book.block('unmatched_or_halted_gateway')
        return {'status':'blocked_gateway','new_source_receipts':new,'fill_count':len(fills),'ledger_reconciled':False,'fees_reconciled':False}
    for r in fills:
        event={'id':r['id'],'order':r['order_id'],'symbol':r['symbol'],'side':r['side'],'qty':r['qty'],'price':r['price'],'fee':'0','source':'alpaca_paper','fee_basis':'no_booked_fee_observed'}
        book.ingest(event,book._mac('adapter-v1',event),{s:str(v) for s,v in after[2].items()})
    with closing(book._connect()) as db:
        ledger_cash,ledger_pos=book._book._state(db)
        halted=bool(db.execute('SELECT 1 FROM gateway_halt').fetchone())
        reserved={r[0] for r in db.execute("SELECT id FROM reservations WHERE status='open'")}
    if halted or ledger_cash!=cash or ledger_pos!=positions or not set(after[3])<=reserved:
        book.block('ledger_broker_mismatch')
        return {'status':'blocked_gateway','new_source_receipts':new,'fill_count':len(fills),'ledger_reconciled':False,'fees_reconciled':False}
    # Current funded exposure, independent of the broker's excluded cash.
    # Current marks never certify historical exposure at execution time.
    strategy_equity,gross=book._book._value(ledger_cash,ledger_pos,after[2])
    if gross>CAP*strategy_equity:
        book.block('current_strategy_exposure_cap')
        return {'status':'blocked_exposure','new_source_receipts':new,'fill_count':len(fills),'ledger_reconciled':True,'fees_reconciled':False,'exposure_cap_pass':False,'historical_exposure_certified':False}
    # All fills and the aggregate book reconcile before a release.
    cancellations=0
    for order in terminal:
        if order['id'] in after[3]: raise ValueError('terminal_still_open')
        book.confirm_cancel(order,book._mac('cancel-v1',order)); cancellations+=1
    with closing(book._connect()) as db:
        ledger_cash,ledger_pos=book._book._state(db)
        halted=bool(db.execute('SELECT 1 FROM gateway_halt').fetchone())
        reserved={r[0] for r in db.execute("SELECT id FROM reservations WHERE status='open'")}
    matched=ledger_cash==cash and ledger_pos==positions and set(after[3])==reserved
    if not matched: book.block('ledger_broker_mismatch')
    return {'status':'sync_reconciled' if matched and not halted else 'blocked_gateway','new_source_receipts':new,'fill_count':len(fills),'nontrade_count':0,'confirmed_cancellations':cancellations,'ledger_reconciled':matched and not halted,'execution_reconciled':bool(fills) and matched and not halted,'fees_reconciled':False,'no_booked_fee_observed':True,'observed_fee_count':0,'observed_fee_debits':'0','booked_fee_cash_reconciled_at_cutoff':bool(fills) and matched and not halted,'exposure_cap_pass':True,'strategy_exposure':str(gross/strategy_equity),'historical_exposure_certified':False,'account_fingerprint':g['account_fingerprint'],'strategy_cash':str(ledger_cash),'strategy_equity':str(strategy_equity),'positions':len(ledger_pos),'open_orders':len(after[3])}


class SyncGate:
    """Process-local receipt handoff, not a second ledger or order authority."""
    def __init__(self, commit: str, clock: Callable[[], float] = time.monotonic) -> None:
        self.commit=commit
        self.clock=clock
        self.lock=Lock()
        self.latest: tuple[dict[str, Any], float] | None=None

    def publish(self, receipt: dict[str, Any], began: float) -> None:
        with self.lock:
            self.latest=(dict(receipt),began)

    def require_flat(self, account: str) -> dict[str, Any]:
        with self.lock:
            record=self.latest
        require(record is not None,'funded_sync_missing')
        if record is None:
            raise ValueError('funded_sync_missing')
        receipt,began=record
        age=self.clock()-began
        require(0<=age<=90,'funded_sync_stale')
        require(receipt.get('commit')==self.commit,'funded_sync_commit')
        require(receipt.get('account_fingerprint')==digest(['paper-account',str(UUID(account))]),'funded_sync_account')
        require(receipt.get('status')=='sync_reconciled' and receipt.get('ledger_reconciled') is True and receipt.get('exposure_cap_pass') is True and receipt.get('gateway_guards_checked') is True,'funded_sync_blocked')
        require(receipt.get('mode')=='read_only' and receipt.get('submissions_enabled') is False,'funded_sync_mode')
        require(all(type(receipt.get(k)) is int and receipt[k]==0 for k in ('positions','open_orders','fill_count','nontrade_count')),'funded_sync_nonflat')
        require(number(receipt['strategy_cash'])==number(receipt['strategy_equity'])==D('20000') and number(receipt['strategy_exposure'])==0,'funded_sync_capital')
        return {'sha256':digest(receipt),'utc':receipt['utc'],'sequence':receipt['sequence'],'commit':self.commit,'age_ms':round(age*1000),'flat_funded_reconciled':True}

def run_sync(env: Mapping[str,str] | None = None, on_result: Callable[[dict[str, Any], float], None] | None = None) -> None:
    config=os.environ if env is None else env
    sequence=0
    last=None
    while True:
        sequence+=1
        began=time.monotonic()
        try:
            book,g=open_bound(config)
            reader=PaperReader(config['APCA_API_KEY_ID'],config['APCA_API_SECRET_KEY'],config['KEY6030_PAPER_ACCOUNT_ID'])
            result=reconcile(reader,book,g,datetime.now(timezone.utc))
            result['gateway_guards_checked']=True
        except Exception as exc:
            result={'status':'blocked','kind':type(exc).__name__}
        body=json.dumps(result,sort_keys=True)
        if body!=last:
            print('KEY6030_OPS12 '+json.dumps(dict(result,commit=config.get('RENDER_GIT_COMMIT','local'),mode='read_only',submissions_enabled=False),sort_keys=True),flush=True)
            last=body
        heartbeat=dict(result,commit=config.get('RENDER_GIT_COMMIT','local'),mode='read_only',submissions_enabled=False,sequence=sequence,utc=datetime.now(timezone.utc).isoformat(),duration_ms=round((time.monotonic()-began)*1000))
        if on_result is not None:
            on_result(heartbeat,began)
        print('KEY6030_OPS13_HEARTBEAT '+json.dumps(heartbeat,sort_keys=True),flush=True)
        time.sleep(60)
