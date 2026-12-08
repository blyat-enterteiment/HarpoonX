import py_compile
import unittest
from service import ROOT,state

class HostTest(unittest.TestCase):
    def test_model(self):
        self.assertEqual((state["engine"],state["limit"],state["mode"]),("KEY6030",.90,"preview"))
        for filename in ["engine.py","paper.py"]:
            py_compile.compile(str(ROOT/"quant"/"key6030"/filename),doraise=True)

import json
from unittest.mock import patch
from uuid import UUID
import account_bootstrap as boot

class AccountBootstrapTests(unittest.TestCase):
    def fixture(self):
        return {"id":str(UUID(int=17)),"currency":"USD","status":"ACTIVE",
                "cash":"1000000","equity":"1000000","portfolio_value":"1000000",
                "buying_power":"4000000","long_market_value":"0","short_market_value":"0",
                "account_blocked":False,"trading_blocked":False,"trade_suspended_by_user":False}
    def reader(self, acct):
        return lambda path,params=None: acct if path == "/v2/account" else []
    def test_startup_receipt_is_redacted_and_readonly(self):
        a=self.fixture()
        out=[]
        with patch.object(boot,"paper_reader",return_value=self.reader(a)):
            status=boot.startup_receipt({"APCA_API_KEY_ID":"key-fixture","APCA_API_SECRET_KEY":"secret-fixture"},emit=out.append)
        self.assertEqual(status,"reconciled")
        x=json.loads(out[0].partition(" ")[2])
        self.assertFalse(x["submissions_enabled"])
        self.assertEqual(x["binding"],"not_configured")
        self.assertEqual(x["account_fingerprint"],boot.digest("harpoonx-paper-id-v1",[a["id"]]))
        for value in (a["id"],a["cash"],"secret-fixture","key-fixture"):
            self.assertNotIn(value,out[0])
    def test_suspend_and_identity_mismatch_fail_checks(self):
        a=self.fixture()
        a["trade_suspended_by_user"]=True
        x=boot.inspect_account(self.reader(a),str(UUID(int=18)))
        self.assertFalse(x["active_unblocked"])
        self.assertEqual(x["binding"],"mismatch")
        self.assertEqual(x["status"],"checks_not_clear")
    def test_unstable_snapshot_blocked(self):
        a=self.fixture()
        accounts=iter((a,dict(a,cash="1")))
        with self.assertRaisesRegex(ValueError,"Unstable"):
            boot.inspect_account(lambda path,params=None: next(accounts) if path=="/v2/account" else [])
    def test_pagination_and_overlap(self):
        rows=[{"id":str(UUID(int=i+1))} for i in range(501)]
        calls=[]
        def get(path,params):
            calls.append(dict(params))
            return rows[:500] if len(calls)==1 else rows[-1:]
        self.assertEqual(boot.orders_count(get),501)
        self.assertEqual(calls[1]["before_order_id"],rows[499]["id"])
        with self.assertRaisesRegex(ValueError,"Repeated"):
            boot.orders_count(lambda *_: rows[:500])
    def test_reader_cannot_call_write_paths(self):
        with patch.object(boot,"build_opener") as opener:
            reader=boot.paper_reader("key","secret")
            with self.assertRaisesRegex(ValueError,"Unsupported"):
                reader("//other.test")
            opener.return_value.open.assert_not_called()
    def test_no_public_bootstrap_details_in_host_state(self):
        self.assertEqual(set(state),{"engine","limit","readiness","mode"})

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import closing
import paper_preview as pp

class DurablePreviewTests(unittest.TestCase):
    def setUp(self):
        import os
        env=patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('KEY6030_PREVIEW_ANCHOR',None)
    day='2026-12-07'
    def fixture(self):
        symbols=['TMV','TQQQ','SPXL','HIBL','HCMT']
        vals=dict(zip(symbols,['11956.80']+['1494.60']*4))
        quotes={s:dict(t='2026-12-07T09:30:00-05:00',ap='37.41',bp='37.23',c=['R'],**{'as':100}) for s in symbols}
        assets={s:dict(symbol=s,status='active',tradable=True,fractionable=s!='HCMT') for s in symbols}
        now=datetime.fromisoformat('2026-12-07T09:30:01-05:00')
        return vals,quotes,assets,now
    def test_five_leg_hcmt_and_cap(self):
        r=pp.plan(*self.fixture())
        self.assertEqual(len(r['legs']),5)
        self.assertEqual(r['legs'][-1]['qty'],'39')
        self.assertLessEqual(pp.D(r['exposure_bound']),pp.CAP)
        self.assertIn('TMV',r['capacity_shortfalls'])
        self.assertFalse(r['submissions_enabled'])
    def test_stale_and_partial_basket_fail_closed(self):
        vals,q,a,now=self.fixture()
        q['HCMT']['t']='2026-12-06T21:06:26-05:00'
        with self.assertRaisesRegex(pp.Block,'stale'):
            pp.plan(vals,q,a,now)
        del q['HCMT']
        with self.assertRaisesRegex(pp.Block,'incomplete'):
            pp.plan(vals,q,a,now)
    def test_mount_anchor_and_restart(self):
        with TemporaryDirectory() as t:
            p=Path(t)
            with self.assertRaisesRegex(pp.Block,'mount'):
                pp.open_journal(p)
            with closing(pp.open_journal(p,lambda _:True)) as db:
                key,new=pp.anchor(db,'paper-acct-fixture')
                self.assertTrue(new)
                record=pp.plan(*self.fixture())
                record['capacity_shortfalls']=[]
                row,fresh=pp.save(db,self.day,record)
                self.assertTrue(fresh)
            with patch.dict('os.environ',{'KEY6030_PREVIEW_ANCHOR':key}):
                with closing(pp.open_journal(p,lambda _:True)) as db:
                    self.assertEqual(pp.anchor(db,'paper-acct-fixture'),(key,False))
                    self.assertEqual(pp.save(db,self.day,{'other':'today'}),(row,False))
                    with self.assertRaisesRegex(pp.Block,'mismatch'):
                        pp.anchor(db,'other')
                (p/'key6030-preview.sqlite').unlink()
                with self.assertRaisesRegex(pp.Block,'missing'):
                    pp.open_journal(p,lambda _:True)
    def test_outside_window_no_market_data_or_broker_mutation(self):
        from unittest.mock import Mock
        quant=Mock()
        quant.api.return_value={'timestamp':'2026-12-07T09:35:00-05:00','is_open':True}
        with self.assertRaisesRegex(pp.Block,'outside'):
            pp.cycle(quant,None)
        quant.api.assert_called_once_with('/v2/clock')
    def test_integrated_preview_persists_no_order_calls(self):
        from unittest.mock import Mock
        vals,qs,caps,_=self.fixture()
        q=Mock()
        accesses=[]
        def get(path, params=None, *, data=False):
            accesses.append(path)
            if path=='/v2/clock': return {'timestamp':'2026-12-07T09:30:01-05:00','is_open':True}
            if path.startswith('/v2/assets/'): return caps[path.split('/')[-1]]
            if data and path=='/v2/stocks/quotes/latest': return {'quotes':qs}
            raise AssertionError(path)
        q.api.side_effect=get
        q.today_signal.return_value=((None,'TMV',True),datetime.fromisoformat('2026-12-04').date())
        q.make_plan.return_value=[dict(symbol=k,notional=v) for k,v in vals.items()]
        with TemporaryDirectory() as t, closing(pp.open_journal(Path(t),lambda _:True)) as db, \
             patch.object(pp,'inspect_account',return_value=dict(binding='match',status='reconciled',account_fingerprint='test')), \
             patch.object(pp,'paper_reader',return_value=lambda *_: None):
            lines=[]
            self.assertEqual(pp.cycle(q,db,{'APCA_API_KEY_ID':'x','APCA_API_SECRET_KEY':'y'},lines.append),'preview_insufficient_display')
            self.assertEqual(db.execute('SELECT count(*) FROM opening').fetchone(),(0,))
            self.assertEqual(pp.cycle(q,db,{'APCA_API_KEY_ID':'x','APCA_API_SECRET_KEY':'y'},lines.append),'preview_insufficient_display')
            self.assertEqual(db.execute('SELECT count(*) FROM opening_attempt').fetchone(),(1,))
            qs['TMV']['as']=1000
            self.assertEqual(pp.cycle(q,db,{'APCA_API_KEY_ID':'x','APCA_API_SECRET_KEY':'y'},lines.append),'preview_recorded')
            self.assertEqual(pp.cycle(q,db,{}),'preview_already_recorded')
            self.assertEqual(len(lines),2)
            self.assertTrue(lines[0].startswith('KEY6030_OPENING_ATTEMPT'))
            self.assertTrue(lines[1].startswith('KEY6030_OPENING_PREVIEW'))
            receipt=json.loads(lines[1].split(' ',1)[1]); expected=receipt.pop('sha')
            with closing(pp.open_journal(Path(t),lambda _:True)) as recovered:
                self.assertEqual(recovered.execute('SELECT val,sha FROM opening WHERE day=?',(self.day,)).fetchone(),(pp.payload(receipt),expected))
                self.assertEqual(pp.digest(pp.payload(receipt)),expected)
            q.cycle.assert_not_called()
            self.assertNotIn('/v2/orders',accesses)


class DiagnosticTests(unittest.TestCase):
    def test_safe_stage_failure(self):
        def fail():
            raise RuntimeError("Alpaca 403 /v2/stocks/TMF/bars")
        with self.assertRaises(pp.StageFailure) as cm:
            pp.checked("SIGNAL", fail)
        self.assertEqual((cm.exception.stage, cm.exception.kind, cm.exception.http_status),
                         ("SIGNAL", "RuntimeError", 403))
    def test_secret_not_in_error(self):
        def fail():
            raise RuntimeError("secret-fixture")
        with self.assertRaises(pp.StageFailure) as cm:
            pp.checked("ACCOUNT", fail)
        self.assertNotIn("secret-fixture", str(cm.exception))
        self.assertIsNone(cm.exception.http_status)
    def test_block_unchanged(self):
        def fail():
            raise pp.Block("outside_regular_opening")
        with self.assertRaisesRegex(pp.Block, "outside_regular_opening"):
            pp.checked("CLOCK", fail)


class DataPreflightTests(unittest.TestCase):
    def test_independent_checks_no_order_mutation(self):
        from unittest.mock import Mock
        q = Mock()
        def api(path, params=None, *, data=False):
            if path == '/v2/clock':
                return {'timestamp':'2026-12-07T18:00:00-05:00'}
            if path == '/v2/calendar':
                return [{'date':'2026-12-07'}]
            if path.startswith('/v2/assets/'):
                s = path.split('/')[-1]
                return {'symbol':s,'status':'active','tradable':True,'fractionable':s!='HCMT'}
            if path == '/v2/stocks/quotes/latest' and data:
                return {'quotes':{s:{'t':'fixture'} for s in params['symbols'].split(',')}}
            raise AssertionError(path)
        q.api.side_effect = api
        q.today_signal.side_effect = RuntimeError('Alpaca 403 /v2/stocks/TMF/bars')
        lines = []
        r = pp.data_preflight(q, lines.append)
        self.assertEqual(r['checks']['SIGNAL']['http'],403)
        self.assertEqual(r['checks']['ASSET_HCMT']['status'],'ok')
        self.assertEqual(r['checks']['SIP_QUOTES']['status'],'ok')
        self.assertFalse(r['all_pass'])
        self.assertFalse(r['opening_validated'])
        self.assertFalse(r['submissions_enabled'])
        self.assertEqual(len(lines),1)
        self.assertNotIn('/v2/stocks/TMF/bars',lines[0])
        q.cycle.assert_not_called()
        q.make_plan.assert_not_called()

class QualifiedOpeningTests(unittest.TestCase):
    fixture=DurablePreviewTests.fixture
    day=DurablePreviewTests.day
    def test_regular_on_both_sides(self):
        vals,q,a,now=self.fixture()
        for bad in (None,'R',['R','N'],['N','R'],['R','R','R'],[]):
            q['HCMT']['c']=bad
            with self.subTest(bad=bad), self.assertRaisesRegex(pp.Block,'ineligible'):
                pp.plan(vals,q,a,now)
        q['HCMT']['c']=['R','R']
        self.assertEqual(pp.plan(vals,q,a,now)['legs'][-1]['qty'],'39')

    def test_legacy_failed_opening_preserved_on_promotion(self):
        with TemporaryDirectory() as t, closing(pp.open_journal(Path(t),lambda _:True)) as db:
            x=pp.plan(*self.fixture()); raw=pp.payload(x); sha=pp.digest(raw)
            with db: db.execute('INSERT INTO opening VALUES(?,?,?)',(self.day,raw,sha))
            x['capacity_shortfalls']=[]
            qualified,_=pp.save(db,self.day,x)
            self.assertNotEqual(sha,qualified)
            self.assertEqual(db.execute('SELECT val,sha FROM opening_attempt').fetchone(),(raw,sha))
            self.assertEqual(db.execute('SELECT sha FROM opening').fetchone(),(qualified,))
            self.assertEqual(pp.save(db,self.day,x),(qualified,False))
