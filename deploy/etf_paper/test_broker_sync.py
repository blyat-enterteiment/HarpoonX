"""Deterministic engineering tests; no broker transaction evidence."""
import sqlite3
import hashlib
import hmac
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID
from unittest.mock import Mock, patch

from alpaca_reader import PaperReader
from broker_sync import SyncGate, open_bound, reconcile, run_sync
from gateway import Gateway
from operational_acceptance import digest
from ops11_audit import verify_guards
import json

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
        self.assertEqual(r['observed_fee_count'],1)
        self.assertEqual(r['observed_fee_debits'],'1')
        self.assertTrue(r['fee_attribution_pending'])
        self.assertFalse(r['fees_reconciled'])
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

    def test_exposure_drift_blocks_even_without_new_fills(self):
        self.book.reserve('KEY6030',OID,'TMF','buy','800','20','0',{'TMF':'20'})
        fill=dict(FILL,qty='800',cum_qty='800',leaves_qty='0',type='fill')
        order=dict(ORDER,status='filled',qty='800',filled_qty='800',canceled_at=None)
        first=self.reader([fill],cash='84000',positions=[{'symbol':'TMF','qty':'800','market_value':'16000'}],order=order)
        self.assertEqual(reconcile(first,self.book,G,NOW)['strategy_exposure'],'0.8')
        drift=self.reader([fill],cash='84000',positions=[{'symbol':'TMF','qty':'800','market_value':'40000'}],order=order)
        r=reconcile(drift,self.book,G,NOW)
        self.assertEqual(r['status'],'blocked_exposure')
        self.assertFalse(r['exposure_cap_pass'])
        with closing(self.book._connect()) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM gateway_events').fetchone(),(1,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM gateway_halt').fetchone(),(1,))

    def test_fractional_hcmt_snapshot_rejected(self):
        reader=self.reader(cash='99990',positions=[{'symbol':'HCMT','qty':'0.5','market_value':'10'}])
        with self.assertRaisesRegex(ValueError,'fractional_HCMT'):
            reconcile(reader,self.book,G,NOW)

    def test_guard_definitions_and_same_name_tamper(self):
        with closing(self.book._connect()) as db,db:
            db.execute('CREATE TABLE gateway_genesis (id INTEGER PRIMARY KEY, sha TEXT, mac TEXT)')
            for op in ('INSERT','UPDATE','DELETE'):
                db.execute(f"CREATE TRIGGER protect_genesis_{op} BEFORE {op} ON gateway_genesis BEGIN SELECT RAISE(ABORT,'immutable genesis'); END")
            self.assertEqual(verify_guards(db),22)
            db.execute('DROP TRIGGER immutable_source_DELETE')
            db.execute('CREATE TRIGGER immutable_source_DELETE BEFORE DELETE ON gateway_broker_evidence BEGIN SELECT 1; END')
            with self.assertRaisesRegex(ValueError,'guard_definition_mismatch'):
                verify_guards(db)

    def test_bound_sync_rejects_missing_guard_without_repair(self):
        root=Path(self.tmp.name).resolve()
        env={'APCA_API_SECRET_KEY':'fixture'}
        g=dict(G,role='broker_genesis_evidence_only',broker_cash='100000')
        sha=digest(g)
        key=hmac.new(env['APCA_API_SECRET_KEY'].encode(),b'HarpoonX funded gateway v1',hashlib.sha256).digest()
        source=root/'key6030-broker-genesis.sqlite'
        target=root/'key6030-funded-gateway.sqlite'
        with closing(sqlite3.connect(source)) as db,db:
            db.execute('CREATE TABLE genesis (id INTEGER PRIMARY KEY, raw TEXT, sha TEXT)')
            db.execute('INSERT INTO genesis VALUES (1,?,?)',(json.dumps(g),sha))
        gateway=Gateway(target,g['account_fingerprint'],key,'20000')
        with closing(gateway._connect()) as db,db:
            db.execute('CREATE TABLE gateway_genesis (id INTEGER PRIMARY KEY, sha TEXT, mac TEXT)')
            db.execute('INSERT INTO gateway_genesis VALUES (1,?,?)',(sha,gateway._mac('genesis-v1',sha)))
            for op in ('INSERT','UPDATE','DELETE'):
                db.execute(f"CREATE TRIGGER protect_genesis_{op} BEFORE {op} ON gateway_genesis BEGIN SELECT RAISE(ABORT,'immutable genesis'); END")
        with patch('broker_sync.os.path.ismount',return_value=True):
            self.assertEqual(open_bound(env,root)[1],g)
            with closing(gateway._connect()) as db,db:
                db.execute('DROP TRIGGER immutable_source_DELETE')
            with self.assertRaisesRegex(ValueError,'guard_definition_mismatch'):
                open_bound(env,root)
        with closing(sqlite3.connect(target)) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='immutable_source_DELETE'").fetchone())

    def test_heartbeat_on_unchanged_success(self):
        result={'status':'sync_reconciled','ledger_reconciled':True}
        env={'APCA_API_KEY_ID':'fixture','APCA_API_SECRET_KEY':'fixture','KEY6030_PAPER_ACCOUNT_ID':ACCOUNT}
        with patch('broker_sync.open_bound',return_value=(self.book,G)), patch('broker_sync.PaperReader'), patch('broker_sync.reconcile',return_value=result), patch('broker_sync.time.sleep',side_effect=[None,RuntimeError('stop test')]), patch('builtins.print') as out:
            with self.assertRaisesRegex(RuntimeError,'stop test'):
                run_sync(env)
        lines=[c.args[0] for c in out.call_args_list]
        pulses=[json.loads(line.split(' ',1)[1]) for line in lines if line.startswith('KEY6030_OPS13_HEARTBEAT ')]
        self.assertEqual([r['sequence'] for r in pulses],[1,2])
        self.assertTrue(all(r['ledger_reconciled'] and not r['submissions_enabled'] for r in pulses))
        self.assertEqual(sum(line.startswith('KEY6030_OPS12 ') for line in lines),1)

if __name__=='__main__': unittest.main()



class OperationalGateTests(unittest.TestCase):
    def setUp(self):
        self.now=100.0
        self.gate=SyncGate('commit-test',lambda:self.now)
        self.good={'commit':'commit-test','account_fingerprint':digest(['paper-account',ACCOUNT]),
                   'status':'sync_reconciled','ledger_reconciled':True,'exposure_cap_pass':True,
                   'gateway_guards_checked':True,'mode':'read_only','submissions_enabled':False,
                   'positions':0,'open_orders':0,'fill_count':0,'nontrade_count':0,
                   'strategy_cash':'20000','strategy_equity':'20000','strategy_exposure':'0',
                   'utc':'2026-12-10T22:00:00Z','sequence':1}

    def test_missing_and_stale_funded_receipt(self):
        with self.assertRaisesRegex(ValueError,'funded_sync_missing'):
            self.gate.require_flat(ACCOUNT)
        self.gate.publish(self.good,10)
        self.assertEqual(self.gate.require_flat(ACCOUNT)['age_ms'],90000)
        self.now=100.001
        with self.assertRaisesRegex(ValueError,'funded_sync_stale'):
            self.gate.require_flat(ACCOUNT)

    def test_identity_commit_and_account_state_block(self):
        for field,value in [('commit','other'),('account_fingerprint','other'),
                            ('status','blocked_gateway'),('ledger_reconciled',False),
                            ('exposure_cap_pass',False),('gateway_guards_checked',False),
                            ('submissions_enabled',True),('positions',1),('open_orders',1),
                            ('fill_count',1),('nontrade_count',1),('strategy_cash','19999'),
                            ('strategy_exposure','0.001')]:
            with self.subTest(field=field):
                self.gate.publish(dict(self.good,**{field:value}),95)
                with self.assertRaises(ValueError):
                    self.gate.require_flat(ACCOUNT)

    def test_receipt_bound_and_new_failure_revokes(self):
        self.gate.publish(self.good,95)
        proof=self.gate.require_flat(ACCOUNT)
        self.assertEqual(proof['sha256'],digest(self.good))
        self.assertTrue(proof['flat_funded_reconciled'])
        self.gate.publish({'status':'blocked','commit':'commit-test'},99)
        with self.assertRaises(ValueError):
            self.gate.require_flat(ACCOUNT)
