"""Persist authenticated flat-account genesis; diagnose feed without trading."""
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from alpaca_reader import NoRedirect, PaperReader
from operational_acceptance import inspect, digest, require, open_orders, ASSETS

ROOT = Path('/var/data')
BUDGET = D('20000')


def persist_genesis(root, obj):
    require(root.is_dir() and root.resolve() == root and os.path.ismount(root), 'mount_unavailable')
    path = root / 'key6030-broker-genesis.sqlite'
    require(not path.is_symlink(), 'unsafe_genesis_link')
    raw = json.dumps(obj, sort_keys=True, separators=(',', ':'))
    sha = digest(obj)
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA synchronous=FULL')
        require(db.execute('PRAGMA quick_check').fetchone() == ('ok',), 'genesis_integrity')
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS genesis (id INTEGER PRIMARY KEY CHECK(id=1), raw TEXT NOT NULL, sha TEXT NOT NULL)')
        prior = db.execute('SELECT raw,sha FROM genesis WHERE id=1').fetchone()
        created = prior is None
        if created:
            db.execute('INSERT INTO genesis VALUES(1,?,?)', (raw, sha))
        else:
            require(digest(json.loads(prior[0])) == prior[1], 'genesis_corrupt')
            require(prior == (raw, sha), 'genesis_conflict')
    with closing(sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True)) as db:
        require(db.execute('SELECT raw,sha FROM genesis WHERE id=1').fetchone() == (raw, sha), 'genesis_readback_failed')
    return sha, created


def genesis(env, root=ROOT):
    reader = PaperReader(env['APCA_API_KEY_ID'], env['APCA_API_SECRET_KEY'], env['KEY6030_PAPER_ACCOUNT_ID'])
    receipt = inspect(reader, datetime.now(timezone.utc))
    require(receipt['all_read_checks_pass'] and receipt['positions'] == 0 and receipt['open_orders'] == 0 and receipt['fill_count'] == 0, 'not_clear_flat_genesis')
    snap = reader.snapshot()
    require(not snap['positions'] and snap['cash'] == snap['equity'] and snap['cash'] >= BUDGET, 'not_funded_flat')
    require(digest([reader.account, str(snap['cash']), str(snap['equity']), [], []]) == receipt['snapshot_sha256'], 'genesis_snapshot_mismatch')
    require(not open_orders(reader), 'pending_order_at_genesis')
    # Evidence only: the existing account offset convention is preserved.
    obj = {'account_fingerprint': receipt['account_fingerprint'], 'snapshot_sha256': receipt['snapshot_sha256'], 'broker_cash': str(snap['cash']), 'broker_equity': str(snap['equity']), 'strategy_budget': str(BUDGET), 'excluded_cash_offset': str(snap['cash'] - BUDGET), 'positions': 0, 'open_orders': 0, 'fill_count': 0, 'fill_window_start': receipt['fill_window_start'], 'role': 'broker_genesis_evidence_only'}
    sha, created = persist_genesis(root, obj)
    return {'status': 'genesis_readback_verified', 'created': created, 'genesis_sha256': sha, 'strategy_budget': str(BUDGET), 'offset_nonnegative': True, 'snapshot_sha256': receipt['snapshot_sha256'], 'positions': 0, 'open_orders': 0, 'fill_count': 0, 'ledger_reconciled': False, 'execution_reconciled': False}


def probe_feed(env, feed):
    req = Request('https://data.alpaca.markets/v2/stocks/quotes/latest?' + urlencode({'symbols': ','.join(sorted(ASSETS)), 'feed': feed}), method='GET', headers={'APCA-API-KEY-ID': env['APCA_API_KEY_ID'], 'APCA-API-SECRET-KEY': env['APCA_API_SECRET_KEY'], 'Accept': 'application/json'})
    try:
        with build_opener(NoRedirect()).open(req, timeout=12) as res:
            quotes = json.load(res)['quotes']
        return {'status': 'ok', 'symbols': len(set(quotes) & ASSETS), 'bilateral': sum(1 for s in ASSETS if s in quotes and 0 < D(str(quotes[s]['bp'])) < D(str(quotes[s]['ap']))), 'opening_validated': False}
    except HTTPError as exc:
        # Only a fixed classification is logged, never an untrusted response body.
        try:
            body = json.loads(exc.read(4096))
            message = body.get('message', '')
            code = body.get('code')
            code = code if type(code) is int else None
            reason = 'recent_sip_subscription_required' if feed == 'sip' and exc.code == 403 and isinstance(message, str) and 'subscription does not permit querying recent SIP data' in message else 'unclassified_http_error'
        except Exception:
            code, reason = None, 'unclassified_http_error'
        return {'status': 'failed', 'http': exc.code, 'provider_code': code, 'reason': reason}


def run_evidence(env=None, emit=print):
    env = os.environ if env is None else env
    common = {'utc': datetime.now(timezone.utc).isoformat(), 'commit': env.get('RENDER_GIT_COMMIT', 'local'), 'mode': 'read_only', 'submissions_enabled': False}
    try:
        g = genesis(env)
    except HTTPError as exc:
        g = {'status': 'http_error', 'http': exc.code}
    except Exception as exc:
        g = {'status': 'blocked', 'kind': type(exc).__name__}
    emit('KEY6030_OPS08_GENESIS ' + json.dumps({**common, **g}, sort_keys=True))
    results = {}
    for feed in ('sip', 'iex', 'delayed_sip'):
        try:
            results[feed] = probe_feed(env, feed)
        except Exception as exc:
            results[feed] = {'status': 'failed', 'kind': type(exc).__name__}
    emit('KEY6030_OPS08_FEEDS ' + json.dumps({**common, 'checks': results, 'opening_validated': False}, sort_keys=True))
