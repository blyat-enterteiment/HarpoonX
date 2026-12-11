"""Protected, explicitly authorized first PAPER basket. Never invoked by the host."""
from __future__ import annotations

import fcntl
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlencode
from urllib.request import Request

import paper_preview as preview
from account_bootstrap import digest as account_digest
from alpaca_reader import PaperReader
from funded_ledger import ASSETS, CAP, D, number
from gateway import Gateway
from operational_acceptance import digest, require

APPROVAL = 'APPROVE_INITIAL_PAPER_BASKET'
ROOT = Path('/var/data')


@contextmanager
def submission_lock(book: Gateway):
    """Serialize cooperative submit and reconciliation processes on the same volume."""
    path = Path(str(book._book.path) + '.submission.lock')
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        require(stat.S_ISREG(os.fstat(fd).st_mode), 'unsafe_submission_lock')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def recover_submissions(reader: PaperReader, book: Gateway) -> int:
    """GET only. A 404 never authorizes another POST or a reservation release."""
    require(digest(['paper-account', reader.account]) == book._account, 'account_binding')
    unresolved = 0
    for intent, binding in book.submission_intents():
        if binding is not None:
            continue
        order = reader.order_by_client_id(intent['client_order_id'])
        if order is None:
            unresolved += 1
        else:
            book.bind_submission(order, book._mac('submit-bind-v1', order))
    return unresolved


def _post_once(reader: PaperReader, intent: Mapping[str, Any]) -> None:
    # Exact fixed PAPER endpoint, limit/day only; no redirects in PaperReader.
    require(intent['symbol'] in ASSETS and intent['side']=='buy' and intent['type']=='limit'
            and intent['time_in_force']=='day' and intent['extended_hours'] is False
            and number(intent['qty'])>0 and number(intent['limit_price'])>0,
            'invalid_transport_order')
    body = {k: intent[k] for k in ('symbol', 'qty', 'side', 'type', 'time_in_force',
                                    'limit_price', 'extended_hours', 'client_order_id')}
    req = Request('https://paper-api.alpaca.markets/v2/orders',
                  data=json.dumps(body).encode(), method='POST',
                  headers={**reader._headers, 'Content-Type': 'application/json'})
    with reader._opener.open(req, timeout=12) as response:
        # Never use the POST body as the authoritative broker identity.
        response.read(1)


def _lookup_after_attempt(reader: PaperReader, book: Gateway, cid: str) -> dict[str, Any]:
    try:
        order = reader.order_by_client_id(cid)
        if order is not None:
            oid = book.bind_submission(order, book._mac('submit-bind-v1', order))
            return {'status': 'broker_order_bound', 'order_id': oid, 'client_order_id': cid}
    except Exception as exc:
        # Keep the committed reservation even for malformed/ambiguous responses.
        return {'status': 'submission_unresolved', 'client_order_id': cid,
                'lookup_error_kind': type(exc).__name__, 'retry_post': False}
    return {'status': 'submission_unresolved', 'client_order_id': cid, 'retry_post': False}


def _claim_and_send(reader: PaperReader, book: Gateway, intent: dict[str, Any],
                    marks: dict[str, str], deadline: float) -> dict[str, Any]:
    require(digest(['paper-account', reader.account]) == book._account, 'account_binding')
    cid = intent['client_order_id']
    if not book.claim_submission(intent, book._mac('submit-intent-v1', intent), marks):
        return _lookup_after_attempt(reader, book, cid)
    # A claim is durable before any I/O; no retries even on an ambiguous timeout.
    attempt_status = 'not_sent_quote_expired'
    if time.monotonic() < deadline:
        try:
            _post_once(reader, intent)
            attempt_status = 'post_response_received'
        except Exception:
            attempt_status = 'post_outcome_ambiguous'
    result = _lookup_after_attempt(reader, book, cid)
    result['attempt_status'] = attempt_status
    return result


def _approved_preview(env: Mapping[str, str], root: Path, day: str) -> tuple[dict, str]:
    sha = env.get('KEY6030_APPROVED_PREVIEW_SHA', '')
    require(bool(re.fullmatch(r'[a-f0-9]{64}', sha)), 'explicit_preview_approval_missing')
    path = root / 'key6030-preview.sqlite'
    require(path.is_file() and not path.is_symlink(), 'preview_missing')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        require(preview.accepted_attempt(db, day), 'opening_not_accepted')
        row = db.execute('SELECT val,sha FROM opening_attempts WHERE day=? AND accepted=1',
                         (day,)).fetchone()
        anchor = db.execute("SELECT val FROM meta WHERE k='anchor'").fetchone()
    if row is None or row[1] != sha or preview.digest(row[0]) != sha:
        raise ValueError('preview_approval_mismatch')
    if anchor is None:
        raise ValueError('preview_anchor_missing')
    anchor_data = json.loads(anchor[0])
    account = env['KEY6030_PAPER_ACCOUNT_ID']
    require(anchor_data['account'] == account_digest('harpoonx-paper-id-v1', [account])
            and anchor_data['role'] == 'preview_only', 'preview_account_mismatch')
    require(preview.digest(anchor[0]) == env.get('KEY6030_PREVIEW_ANCHOR'), 'preview_anchor_mismatch')
    obj = json.loads(row[0])
    require(obj.get('operational_opening_pass') is True and obj.get('quotes_validated') is True
            and obj.get('display_capacity_pass') is True and obj.get('execution_authorized') is False
            and obj.get('submissions_enabled') is False and obj.get('observed_fills') is False
            and obj['funded_sync']['flat_funded_reconciled'] is True
            and obj['funded_sync']['commit'] == env.get('RENDER_GIT_COMMIT')
            and obj['day'] == day and obj['quote_feed'] == 'iex'
            and number(obj['capital']) == D(20000) and number(obj['exposure_bound']) <= CAP,
            'approved_preview_invalid')
    return obj, sha


def _fresh_quotes(reader: PaperReader, symbols: list[str]) -> dict:
    req = Request('https://data.alpaca.markets/v2/stocks/quotes/latest?' +
                  urlencode({'symbols': ','.join(symbols), 'feed': 'iex'}),
                  method='GET', headers=reader._headers)
    with reader._opener.open(req, timeout=12) as response:
        quotes = json.load(response)['quotes']
    require(set(quotes) == set(symbols), 'incomplete_basket')
    return quotes


def submit_initial_leg(symbol: str, env: Mapping[str, str], root: Path = ROOT) -> dict[str, Any]:
    """Manual entry only. One order per leg/session; never auto-enabled in Render."""
    require(env.get('KEY6030_PAPER_SUBMIT_AUTH') == APPROVAL, 'submission_disabled')
    # Import here to avoid a dependency cycle with the GET-only recovery path.
    from broker_sync import _reconcile, open_bound

    book, genesis = open_bound(env, root)
    reader = PaperReader(env['APCA_API_KEY_ID'], env['APCA_API_SECRET_KEY'],
                         env['KEY6030_PAPER_ACCOUNT_ID'])
    with submission_lock(book), localcontext() as ctx:
        ctx.prec = 50
        now = preview.window(reader._get('/v2/clock'))
        day = str(now.date())
        require(preview.quote_feed(now.date()) == 'iex', 'basic_policy_expired')
        obj, sha = _approved_preview(env, root, day)
        legs = {x['symbol']: x for x in obj['legs']}
        require(len(obj['legs']) == len(legs) == 5
                and obj['core'] in ('TMF', 'TMV')
                and set(legs) == {obj['core'], 'TQQQ', 'SPXL', 'HIBL', 'HCMT'}
                and symbol in legs, 'unexpected_key_basket')
        result = _reconcile(reader, book, genesis, datetime.now(timezone.utc))
        require(result['status'] == 'sync_reconciled' and result['ledger_reconciled'] is True
                and result['exposure_cap_pass'] is True and result['open_orders'] == 0,
                'funded_sync_blocked')
        prior = book.submission_intents()
        completed: dict[str, Decimal] = {}
        for intent, binding in prior:
            if intent['day'] != day or intent['preview_sha'] != sha or binding is None:
                raise ValueError('prior_campaign_unresolved')
            row = reader.order(binding['order_id'])
            require(row['status'] == 'filled' and number(row['filled_qty']) == number(intent['qty']),
                    'prior_leg_not_fully_filled')
            completed[intent['symbol']] = number(intent['qty'])
        require(set(completed) <= set(legs), 'unexpected_prior_legs')
        with closing(book._connect()) as db:
            cash, positions = book._book._state(db)
            require(positions == completed, 'prior_inventory_mismatch')
        if symbol in completed:
            return {'status': 'already_filled', 'retry_post': False}
        # Revalidate every leg immediately before the claim; no altered weights.
        assets = {s: reader._get('/v2/assets/' + s) for s in legs}
        quotes = _fresh_quotes(reader, list(legs))
        clock_began = time.monotonic()
        latest = preview.window(reader._get('/v2/clock'))
        require(str(latest.date()) == day, 'different_session')
        preview.validate_basic_quotes(quotes)
        dollars = {s: str(number(x['qty']) * number(x['limit'])) for s, x in legs.items()}
        preview.plan(dollars, quotes, assets, latest)
        marks: dict[str, str] = {}
        remaining_cost = D(0)
        remaining_value = D(0)
        max_age = 0.0
        for s, x in legs.items():
            qty, limit = number(x['qty']), number(x['limit'])
            ask = D(str(quotes[s]['ap']))
            shown = D(str(quotes[s]['as']))
            age = (latest - datetime.fromisoformat(quotes[s]['t'])).total_seconds()
            max_age = max(max_age, age)
            require(qty > 0 and limit > 0 and qty == qty.quantize(D('.000000001'))
                    and limit == limit.quantize(D('.01') if limit >= 1 else D('.0001')),
                    'invalid_approved_order')
            require(assets[s]['fractionable'] is True or qty == qty.to_integral_value(),
                    'unsupported_fractional_order')
            mark = max(ask, limit) * (1 + preview.MARK_BUFFER)
            marks[s] = str(mark)
            if s not in completed:
                require(ask <= limit and shown >= qty, 'fresh_limit_or_depth_failed')
                remaining_cost += qty * limit * (1 + preview.FEE)
                remaining_value += qty * mark
        remaining_cash = cash - remaining_cost
        gross = sum((q * number(marks[s]) for s, q in positions.items()), D(0)) + remaining_value
        require(remaining_cash > 0 and gross <= CAP * (remaining_cash + gross), 'basket_exposure_cap')
        leg = legs[symbol]
        intent = {'day': day, 'preview_sha': sha, 'symbol': symbol, 'side': 'buy',
                  'type': 'limit', 'time_in_force': 'day', 'extended_hours': False,
                  'qty': leg['qty'], 'limit_price': leg['limit'],
                  'fee_budget': str(number(leg['qty']) * number(leg['limit']) * preview.FEE),
                  'client_order_id': 'hx-' + book._mac('client-order-v1', [day, symbol, 'buy'])[:40]}
        deadline = clock_began + 2 - max_age
        require(time.monotonic() < deadline, 'fresh_quotes_expired')
        return _claim_and_send(reader, book, intent, marks, deadline)
