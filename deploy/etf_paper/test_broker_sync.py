"""Deterministic engineering tests; no broker transaction evidence."""
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID
from unittest.mock import Mock

from alpaca_reader import PaperReader
from broker_sync import reconcile
from gateway import Gateway
from operational_acceptance import digest

ACCOUNT=str(UUID(int=23))
OID=str(UUID(int=24))
NOW=datetime(2026,12,10,22,tzinfo=timezone.utc)
G={'account_fingerprint':digest(['paper-account',ACCOUNT]),'strategy_budget':'20000','excluded_cash_offset':'80000','fill_window_start':'2026-12-07T00:00:00Z'}
FILL={'id':'fixture::fill','order_id':OID,'symbol':'TMF','side':'buy','qty':'3','price':'20','cum_qty':'3','leaves_qty':'2','transaction_time':'2026-12-10T15:00:00Z','activity_type':'FILL','type':'partial_fill'}
ORDER={'id':OID,'symbol':'TMF','side':'buy','type':'limit','order_class':'simple','qty':'5','filled_qty':'3','limit_price':'20','status':'canceled','canceled_at':'2026-12-10T15:01:00Z','expired_at':None,'replaced_by':None,'replaces':None}

class ReaderTests(unittest.TestCase):
    def test_get_allowlist_and_order_identity(self):
        op=Mock(); reader=PaperReader('key','secret',ACCOUNT,op)
        for path in ['/v2/orders/../../account','/v2/orders/'+OID+'?x=1','https://other.test','/v2/account/configurations']:
            with self.assertRaises(ValueError): reader._get(path)
        op.open.assert_not_called()
        reader._account=Mock(); reader._get=Mock(return_value=dict(ORDER,id=ACCOUNT))
        with self.assertRaisesRegex(ValueError,'identity'): reader.order(OID)
        reader._get.assert_called_once_with('/v2/orders/'+OID)

    def test_all_activity_pages_and_duplicate(self):
        reader=PaperReader('key','secret',ACCOUNT,Mock()); reader._account=Mock()
        rows=[{'id':str(i),'activity_type':'FEE'} for i in range(100)]
        reader._get=Mock(side_effect=[rows,[{'id':'100','activity_type':'FILL'}]])
        out=reader.activities('2026-12-07','2026-12-10')
        self.assertEqual(len(out),101)
        self.assertEqual(reader._get.call_args.args[0],'/v2/account/activities')
        self.assertEqual(reader._get.call_args.args[1]['page_token'],'99')
        reader._get=Mock(side_effect=[rows,rows])
        with self.assertRaisesRegex(ValueError,'invalid activity'): reader.activities('2026-12-07','2026-12-10')

class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'book.sqlite'
        self.book=Gateway(self.path,G['account_fingerprint'],b'x'*32,'20000')
    def reader(self, fills=(), nontrade=(), cash='100000', positions=(), order=ORDER):
        reader=Mock(spec=PaperReader); reader.account=ACCOUNT
        val=sum(float(x['market_value']) for x in positions)
        reader._account.return_value={'cash':cash,'equity':str(int(cash)+int(val)),'portfolio_value':str(int(cash)+int(val)),'status':'ACTIVE','account_blocked':False,'trading_blocked':False,'trade_suspended_by_user':False}
        reader._get.side_effect=lambda path,params=None: list(positions) if path=='/v2/positions' else []
        reader.activities.return_value=list(fills)+list(nontrade)
        reader.fills.return_value=list(fills)
        reader.order.return_value=order
        return reader
    def reservation(self):
        self.book.reserve('KEY6030',OID,'TMF','buy','5','20','0',{'TMF':'20'})
    def test_flat_sync(self):
        r=reconcile(self.reader(),self.book,G,NOW)
        self.assertEqual(r['status'],'sync_reconciled'); self.assertFalse(r['execution_reconciled']); self.assertFalse(r['fees_reconciled'])
    def test_partial_fill_cancel_and_restart(self):
        self.reservation()
        reader=self.reader([FILL],cash='99940',positions=[{'symbol':'TMF','qty':'3','market_value':'60'}])
        r=reconcile(reader,self.book,G,NOW)
        self.assertEqual((r['status'],r['confirmed_cancellations'],r['new_source_receipts']),('sync_reconciled',1,1))
        again=Gateway(self.path,G['account_fingerprint'],b'x'*32)
        r=reconcile(reader,again,G,NOW)
        self.assertEqual((r['status'],r['new_source_receipts'],r['confirmed_cancellations']),('sync_reconciled',0,0))
        self.assertEqual(again.snapshot({'TMF':'20'})['cash'],19940)
        with closing(again._connect()) as db:
            self.assertEqual(db.execute('SELECT status,remaining,fees FROM reservations').fetchone(),('canceled','0','0'))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM gateway_events').fetchone(),(1,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM gateway_broker_evidence').fetchone(),(2,))
    def test_nontrade_preserved_and_blocked(self):
        self.reservation()
        reader=self.reader([FILL],[{'id':'fixture::fee','activity_type':'FEE','net_amount':'-1'}],cash='99939',positions=[{'symbol':'TMF','qty':'3','market_value':'60'}])
        r=reconcile(reader,self.book,G,NOW)
        self.assertEqual(r['status'],'blocked_accounting')
        with closing(self.book._connect()) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM gateway_broker_evidence').fetchone(),(2,))
            self.assertEqual(db.execute('SELECT status FROM reservations').fetchone(),('open',))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM gateway_events').fetchone(),(0,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM gateway_halt').fetchone(),(1,))
    def test_wrong_cash_blocks_no_post(self):
        r=reconcile(self.reader(cash='99999'),self.book,G,NOW)
        self.assertEqual(r['status'],'blocked_accounting')
    def test_bad_signature_and_missing_partial(self):
        self.reservation()
        with self.assertRaisesRegex(ValueError,'unauthenticated'): self.book.confirm_cancel(ORDER,'bad')
        with self.assertRaisesRegex(ValueError,'unreconciled'): self.book.confirm_cancel(ORDER,self.book._mac('cancel-v1',ORDER))
        bad=dict(ORDER,status='pending_cancel',filled_qty='0')
        with self.assertRaisesRegex(ValueError,'nonterminal'): self.book.confirm_cancel(bad,self.book._mac('cancel-v1',bad))
    def test_no_fill_terminal_and_idempotence(self):
        self.reservation(); order=dict(ORDER,filled_qty='0')
        r=reconcile(self.reader(order=order),self.book,G,NOW)
        self.assertEqual(r['confirmed_cancellations'],1)
        self.assertEqual(self.book.confirm_cancel(order,self.book._mac('cancel-v1',order)),'canceled')
    def test_legacy_source_write_rejected(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.create_function('gateway_authorized',0,lambda:0)
            with self.assertRaises(sqlite3.DatabaseError): db.execute("INSERT INTO gateway_broker_evidence VALUES('x','{}','x')")
    def test_unrelated_fill_retained_without_posting(self):
        reader=self.reader([FILL],cash='99940',positions=[{'symbol':'TMF','qty':'3','market_value':'60'}])
        r=reconcile(reader,self.book,G,NOW)
        self.assertEqual(r['status'],'blocked_gateway')
        with closing(self.book._connect()) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM gateway_broker_evidence').fetchone(),(1,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM gateway_events').fetchone(),(0,))
    def test_halt_prevents_cancel(self):
        self.reservation(); self.book.block('fixture')
        order=dict(ORDER,filled_qty='0')
        with self.assertRaisesRegex(ValueError,'halted'):
            self.book.confirm_cancel(order,self.book._mac('cancel-v1',order))
    def test_source_conflict(self):
        r=dict(FILL); eid='activity:'+r['id']; self.book.remember_broker(eid,r,self.book._mac('source-v1',[eid,r]))
        r['price']='21'
        with self.assertRaisesRegex(ValueError,'conflict'): self.book.remember_broker(eid,r,self.book._mac('source-v1',[eid,r]))

if __name__=='__main__': unittest.main()
