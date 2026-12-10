"""Closed-market audit of the funded gateway. No order or accounting mutations."""
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from datetime import datetime, timezone
from ops10_funded import reconcile_flat
from operational_acceptance import require

def audit(env, root=Path('/var/data')):
    receipt=reconcile_flat(env,root)
    path=root/'key6030-funded-gateway.sqlite'
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        require(db.execute('PRAGMA integrity_check').fetchone()==('ok',),'integrity')
        triggers={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        expected={f'gate_{t}_{op}' for t in ('reservations','funded_state','gateway_events','gateway_halt') for op in ('INSERT','UPDATE','DELETE')}
        expected.update('deny_'+t for t in ('funded_fills','reserved_events'))
        expected.update('protect_genesis_'+op for op in ('INSERT','UPDATE','DELETE'))
        require(expected<=triggers,'missing_guard')
        require(db.execute('SELECT COUNT(*) FROM funded_state').fetchone()==(1,),'state_cardinality')
        require(db.execute('SELECT COUNT(*) FROM gateway_genesis').fetchone()==(1,),'genesis_cardinality')
    return dict(receipt, status='closed_market_audit_pass', expected_triggers=len(expected), trigger_presence_verified=True, sqlite_integrity=True, submission_authority=False)

def run_audit(env=None,emit=print):
    env=os.environ if env is None else env
    try:
        result=audit(env)
    except Exception as exc:
        result={'status':'blocked','kind':type(exc).__name__}
    emit('KEY6030_OPS11 '+json.dumps(dict(result,commit=env.get('RENDER_GIT_COMMIT','local'),utc=datetime.now(timezone.utc).isoformat(),submissions_enabled=False),sort_keys=True))
