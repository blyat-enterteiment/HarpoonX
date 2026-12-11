"""Read-only broker-backed funded gateway bootstrap; no order submission."""
import hashlib
import hmac
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from alpaca_reader import PaperReader
from operational_acceptance import inspect, digest, require
from gateway import Gateway

ROOT = Path('/var/data')

def reconcile_flat(env, root=ROOT):
    require(root.is_dir() and root.resolve()==root and os.path.ismount(root), 'mount_unavailable')
    source=root/'key6030-broker-genesis.sqlite'
    target=root/'key6030-funded-gateway.sqlite'
    require(source.is_file() and not source.is_symlink() and not target.is_symlink(), 'unsafe_ledger_path')
    with closing(sqlite3.connect(source.as_uri()+'?mode=ro',uri=True)) as db:
        require(db.execute('PRAGMA quick_check').fetchone()==('ok',), 'genesis_integrity')
        raw,sha=db.execute('SELECT raw,sha FROM genesis WHERE id=1').fetchone()
    g=json.loads(raw)
    require(digest(g)==sha and g['role']=='broker_genesis_evidence_only', 'genesis_hash')
    reader=PaperReader(env['APCA_API_KEY_ID'],env['APCA_API_SECRET_KEY'],env['KEY6030_PAPER_ACCOUNT_ID'])
    r=inspect(reader,datetime.now(timezone.utc))
    require(r['all_read_checks_pass'] and r['positions']==r['open_orders']==r['fill_count']==0, 'broker_not_flat')
    require(r['account_fingerprint']==g['account_fingerprint'] and r['snapshot_sha256']==g['snapshot_sha256'], 'genesis_changed')
    budget=Decimal(g['strategy_budget'])
    require(budget==Decimal('20000') and Decimal(g['excluded_cash_offset'])>=0, 'budget_mismatch')
    require(Decimal(g['broker_cash'])-Decimal(g['excluded_cash_offset'])==budget, 'offset_mismatch')
    key=hmac.new(env['APCA_API_SECRET_KEY'].encode(),b'HarpoonX funded gateway v1',hashlib.sha256).digest()
    existed=target.exists()
    book=Gateway(target,g['account_fingerprint'],key,None if existed else str(budget))
    with closing(book._connect()) as db,db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS gateway_genesis (id INTEGER PRIMARY KEY CHECK(id=1), sha TEXT NOT NULL, mac TEXT NOT NULL)')
        mac=book._mac('genesis-v1',sha)
        row=db.execute('SELECT sha,mac FROM gateway_genesis WHERE id=1').fetchone()
        if row is None:
            require(not existed,'unbound_existing_gateway')
            db.execute('INSERT INTO gateway_genesis VALUES(1,?,?)',(sha,mac))
        else:
            require(row==(sha,mac),'gateway_genesis_mismatch')
        for op in ('INSERT','UPDATE','DELETE'):
            db.execute(f"CREATE TRIGGER IF NOT EXISTS protect_genesis_{op} BEFORE {op} ON gateway_genesis BEGIN SELECT RAISE(ABORT,'immutable genesis'); END")
        for query in ('SELECT COUNT(*) FROM gateway_events','SELECT COUNT(*) FROM reservations',
                      'SELECT COUNT(*) FROM gateway_halt','SELECT COUNT(*) FROM funded_fills',
                      'SELECT COUNT(*) FROM reserved_events'):
            require(db.execute(query).fetchone()[0]==0,'nonempty_gateway')
        cash,pos=book._book._state(db)
        require(cash==budget and not pos,'gateway_balance_mismatch')
    with closing(sqlite3.connect(target.as_uri()+'?mode=ro',uri=True)) as db:
        require(db.execute('PRAGMA quick_check').fetchone()==('ok',),'gateway_integrity')
        require(db.execute('SELECT sha,mac FROM gateway_genesis').fetchone()==(sha,mac),'gateway_readback')
        account,cash,pos=db.execute('SELECT account,cash,positions FROM funded_state WHERE id=1').fetchone()
        require(account==g['account_fingerprint'] and Decimal(cash)==budget and json.loads(pos)=={},'gateway_readback_balance')
    return {'status':'flat_gateway_reconciled','created':not existed,'genesis_sha256':sha,'strategy_cash':str(budget),'positions':0,'open_orders':0,'fill_count':0,'flat_ledger_reconciled':True,'execution_reconciled':False,'fees_reconciled':False}

def run_funded_receipt(env=None,emit=print):
    env=os.environ if env is None else env
    try:
        result=reconcile_flat(env)
    except Exception as exc:
        result={'status':'blocked','kind':type(exc).__name__}
    emit('KEY6030_OPS10 '+json.dumps(dict(result,commit=env.get('RENDER_GIT_COMMIT','local'),mode='read_only',submissions_enabled=False,utc=datetime.now(timezone.utc).isoformat()),sort_keys=True))
