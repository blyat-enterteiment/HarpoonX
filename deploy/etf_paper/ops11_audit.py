"""Closed-market audit of the funded gateway. No order or accounting mutations."""
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from datetime import datetime, timezone
from ops10_funded import reconcile_flat
from operational_acceptance import require

def normalize_sql(sql: str) -> str:
    # SQLite drops IF NOT EXISTS in stored trigger definitions.
    return ' '.join(sql.split()).replace('CREATE TRIGGER IF NOT EXISTS ', 'CREATE TRIGGER ')

def verify_guards(db: sqlite3.Connection) -> int:
    expected: dict[str,str] = {}
    for table in ('reservations','funded_state','gateway_events','gateway_halt','gateway_broker_evidence'):
        for op in ('INSERT','UPDATE','DELETE'):
            name=f'gate_{table}_{op}'
            expected[name]=f"CREATE TRIGGER {name} BEFORE {op} ON {table} WHEN gateway_authorized()!=1 BEGIN SELECT RAISE(ABORT,'gateway required'); END"
    for table in ('funded_fills','reserved_events'):
        name=f'deny_{table}'
        expected[name]=f"CREATE TRIGGER {name} BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT,'legacy route disabled'); END"
    for op in ('INSERT','UPDATE','DELETE'):
        name=f'protect_genesis_{op}'
        expected[name]=f"CREATE TRIGGER {name} BEFORE {op} ON gateway_genesis BEGIN SELECT RAISE(ABORT,'immutable genesis'); END"
    for op in ('UPDATE','DELETE'):
        name=f'immutable_source_{op}'
        expected[name]=f"CREATE TRIGGER {name} BEFORE {op} ON gateway_broker_evidence BEGIN SELECT RAISE(ABORT,'immutable source'); END"
    actual=dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    require(set(actual)==set(expected) and all(normalize_sql(actual[name])==normalize_sql(sql) for name,sql in expected.items()),'guard_definition_mismatch')
    return len(expected)

def audit(env, root=Path('/var/data')):
    require(root.is_dir() and root.resolve()==root and os.path.ismount(root),'mount_unavailable')
    path=root/'key6030-funded-gateway.sqlite'
    require(path.is_file() and not path.is_symlink(),'bound_gateway_missing')
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        verify_guards(db)
    receipt=reconcile_flat(env,root)
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        require(db.execute('PRAGMA integrity_check').fetchone()==('ok',),'integrity')
        guard_count=verify_guards(db)
        require(db.execute('SELECT COUNT(*) FROM funded_state').fetchone()==(1,),'state_cardinality')
        require(db.execute('SELECT COUNT(*) FROM gateway_genesis').fetchone()==(1,),'genesis_cardinality')
    return dict(receipt, status='closed_market_audit_pass', expected_triggers=guard_count, trigger_presence_verified=True, trigger_definitions_verified=True, sqlite_integrity=True, submission_authority=False)

def run_audit(env=None,emit=print):
    env=os.environ if env is None else env
    try:
        result=audit(env)
    except Exception as exc:
        result={'status':'blocked','kind':type(exc).__name__}
    emit('KEY6030_OPS11 '+json.dumps(dict(result,commit=env.get('RENDER_GIT_COMMIT','local'),utc=datetime.now(timezone.utc).isoformat(),submissions_enabled=False),sort_keys=True))
