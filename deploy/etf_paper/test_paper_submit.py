"""OPS-17 deterministic engineering tests. No network, no broker operations."""
import sqlite3
import time
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import UUID

from alpaca_reader import PaperReader
from gateway import Gateway
from operational_acceptance import digest
from paper_submit import (_claim_and_send, recover_submissions, submission_lock,
                          submit_initial_leg)

ACCOUNT = str(UUID(int=71))
FINGERPRINT = digest(['paper-account', ACCOUNT])
OID = str(UUID(int=72))


class ProtectedSubmitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'gateway.sqlite'
        self.book = Gateway(self.path, FINGERPRINT, b'x' * 32, '20000')
        self.reader = Mock(spec=PaperReader)
        self.reader.account = ACCOUNT
        self.reader.order_by_client_id.return_value = None

    def intent(self, qty='10', symbol='TMF'):
        day = '2026-12-11'
        return {'day': day, 'preview_sha': 'a' * 64, 'symbol': symbol, 'side': 'buy',
                'type': 'limit', 'time_in_force': 'day', 'extended_hours': False,
                'qty': qty, 'limit_price': '20', 'fee_budget': '1',
                'client_order_id': 'hx-' + self.book._mac(
                    'client-order-v1', [day, symbol, 'buy'])[:40]}

    def order(self, intent, **changes):
        result = {k: intent[k] for k in ('client_order_id', 'symbol', 'qty', 'side',
                                        'type', 'time_in_force', 'extended_hours', 'limit_price')}
        result.update(id=OID, status='new', order_class='simple', filled_qty='0')
        result.update(changes)
        return result

    def claim(self, intent):
        return self.book.claim_submission(intent, self.book._mac('submit-intent-v1', intent),
                                          {intent['symbol']: '20'})

    def test_atomic_claim_and_capacity_rejection(self):
        huge = self.intent(qty='1000')
        with self.assertRaises(ValueError):
            self.claim(huge)
        self.assertEqual(self.book.submission_intents(), [])
        with closing(self.book._connect()) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM reservations').fetchone(), (0,))
        item = self.intent()
        self.assertTrue(self.claim(item))
        self.assertFalse(self.claim(item))
        with self.assertRaisesRegex(ValueError, 'conflicting submission intent'):
            self.claim(dict(item, qty='11'))
        with closing(self.book._connect()) as db:
            self.assertEqual(db.execute('SELECT id,status FROM reservations').fetchone(),
                             (item['client_order_id'], 'open'))

    def test_ambiguous_timeout_never_reposts_and_recovers_after_restart(self):
        item = self.intent()
        with patch('paper_submit._post_once', side_effect=TimeoutError('fixture')) as post:
            result = _claim_and_send(self.reader, self.book, item, {'TMF': '20'},
                                     time.monotonic()+10)
            self.assertEqual(result['status'], 'submission_unresolved')
            self.assertFalse(result['retry_post'])
            reopened = Gateway(self.path, FINGERPRINT, b'x'*32)
            self.assertEqual(recover_submissions(self.reader, reopened), 1)
            result = _claim_and_send(self.reader, reopened, item, {'TMF': '20'},
                                     time.monotonic()+10)
            self.assertEqual(result['status'], 'submission_unresolved')
            post.assert_called_once()
            self.reader.order_by_client_id.return_value = self.order(item)
            self.assertEqual(recover_submissions(self.reader, reopened), 0)
            result = _claim_and_send(self.reader, reopened, item, {'TMF': '20'},
                                     time.monotonic()+10)
            self.assertEqual(result['order_id'], OID)
            post.assert_called_once()
        with closing(reopened._connect()) as db:
            self.assertEqual(db.execute('SELECT id,remaining FROM reservations').fetchone(),
                             (OID, '10'))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM gateway_broker_evidence WHERE id LIKE 'submit-receipt:%'").fetchone(), (1,))

    def test_unauthenticated_and_conflicting_binding_rejected(self):
        item = self.intent()
        self.claim(item)
        order = self.order(item)
        with self.assertRaisesRegex(ValueError, 'unauthenticated'):
            self.book.bind_submission(order, 'invalid')
        wrong = dict(order, qty='11')
        with self.assertRaisesRegex(ValueError, 'binding amounts'):
            self.book.bind_submission(wrong, self.book._mac('submit-bind-v1', wrong))
        self.assertEqual(self.book.submission_intents()[0][1], None)
        self.assertEqual(self.book.bind_submission(order, self.book._mac('submit-bind-v1', order)), OID)
        conflict = dict(order, id=str(UUID(int=73)))
        with self.assertRaisesRegex(ValueError, 'binding conflict'):
            self.book.bind_submission(conflict, self.book._mac('submit-bind-v1', conflict))

    def test_expired_quote_claim_never_posts(self):
        item = self.intent()
        with patch('paper_submit._post_once') as post:
            result = _claim_and_send(self.reader, self.book, item, {'TMF': '20'},
                                     time.monotonic()-1)
        self.assertEqual(result['status'], 'submission_unresolved')
        post.assert_not_called()
        self.assertEqual(len(self.book.submission_intents()), 1)

    def test_disabled_entry_cannot_open_book_or_transport(self):
        with patch('broker_sync.open_bound') as bound, patch('paper_submit.PaperReader') as reader:
            with self.assertRaisesRegex(ValueError, 'submission_disabled'):
                submit_initial_leg('TMF', {})
        bound.assert_not_called()
        reader.assert_not_called()

    def test_cross_process_lock_exclusion(self):
        with submission_lock(self.book):
            with self.assertRaises(BlockingIOError):
                with submission_lock(self.book):
                    self.fail('unexpected concurrent writer')
        with submission_lock(self.book):
            self.assertTrue(self.path.is_file())

    def test_broker_id_binding_enables_existing_fill_path(self):
        item = self.intent()
        self.claim(item)
        order = self.order(item)
        self.reader.order_by_client_id.return_value = order
        self.assertEqual(recover_submissions(self.reader, self.book), 0)
        event = {'id':'fill-fixture','order':OID,'symbol':'TMF','side':'buy','qty':'3',
                 'price':'20','fee':'0'}
        receipt = self.book.ingest(event, self.book._mac('adapter-v1', event), {'TMF':'20'})
        self.assertEqual(receipt['flags'], [])
        self.assertEqual(self.book.snapshot({'TMF':'20'})['cash'], 19940)
        self.assertEqual(self.book.ingest(event,self.book._mac('adapter-v1',event),{'TMF':'20'}),receipt)

    def test_mismatched_account_cannot_recover(self):
        self.claim(self.intent())
        self.reader.account = str(UUID(int=99))
        with self.assertRaisesRegex(ValueError, 'account_binding'):
            recover_submissions(self.reader, self.book)
        self.reader.order_by_client_id.assert_not_called()

    def test_untrusted_local_evidence_cannot_be_modified(self):
        self.claim(self.intent())
        with closing(sqlite3.connect(self.path)) as db:
            db.create_function('gateway_authorized',0,lambda:0)
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("DELETE FROM gateway_broker_evidence")
