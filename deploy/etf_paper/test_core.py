import json
from unittest.mock import patch
from uuid import UUID
import account_bootstrap as boot
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import closing
import paper_preview as pp
import py_compile
import unittest
from service import ROOT,state

class HostTest(unittest.TestCase):
    def test_model(self):
        self.assertEqual((state["engine"],state["limit"],state["mode"]),("KEY6030",.90,"preview"))
        for filename in ["engine.py","paper.py"]:
            py_compile.compile(str(ROOT/"quant"/"key6030"/filename),doraise=True)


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
    def test_quote_timezone_and_two_sided_condition(self):
        vals,quotes,assets,now=self.fixture()
        quotes['HCMT']['t']='2026-12-07T09:30:00'
        with self.assertRaisesRegex(pp.Block,'naive_quote'):
            pp.plan(vals,quotes,assets,now)
        quotes['HCMT']['t']='2026-12-07T09:30:00-05:00'
        quotes['HCMT']['c']=['R','X']
        with self.assertRaisesRegex(pp.Block,'stale_or_ineligible_quote'):
            pp.plan(vals,quotes,assets,now)
        quotes['HCMT']['c']=['R','R']
        self.assertEqual(pp.plan(vals,quotes,assets,now)['legs'][-1]['displayed_units'],'shares')
        with self.assertRaisesRegex(pp.Block,'naive_clock'):
            pp.window({'timestamp':'2026-12-07T09:30:00','is_open':True})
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
    def test_opening_attempt_readback_legacy_and_tamper(self):
        with TemporaryDirectory() as t:
            path=Path(t)
            with closing(pp.open_journal(path,lambda _:True)) as db:
                pp.anchor(db,'paper-acct-fixture')
                legacy=pp.plan(*self.fixture())
                legacy_sha,_=pp.save(db,self.day,legacy)
                self.assertFalse(pp.accepted_attempt(db,self.day))
                obj=dict(legacy,day=self.day,quotes_validated=True,
                         display_capacity_pass=False,execution_authorized=False)
                sha,fresh,accepted=pp.save_attempt(db,self.day,obj)
                self.assertTrue(fresh)
                self.assertFalse(accepted)
            with closing(pp.open_journal(path,lambda _:True)) as db:
                self.assertFalse(pp.accepted_attempt(db,self.day))
                self.assertEqual(db.execute('SELECT sha FROM opening WHERE day=?',(self.day,)).fetchone(),(legacy_sha,))
                with db:
                    db.execute('UPDATE opening_attempts SET accepted=1 WHERE sha=?',(sha,))
                with self.assertRaisesRegex(pp.Block,'opening_attempt_flag_mismatch'):
                    pp.accepted_attempt(db,self.day)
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
            env={'APCA_API_KEY_ID':'x','APCA_API_SECRET_KEY':'y'}
            self.assertEqual(pp.cycle(q,db,env,lines.append),'preview_insufficient_display')
            self.assertEqual(pp.cycle(q,db,env,lines.append),'preview_insufficient_display')
            self.assertEqual(len(lines),1)
            self.assertFalse(pp.accepted_attempt(db,self.day))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM opening_attempts').fetchone(),(1,))
            self.assertTrue(lines[0].startswith('KEY6030_OPENING_PREVIEW'))
            self.assertFalse(json.loads(lines[0].partition(' ')[2])['display_capacity_pass'])
            # A new observation with enough displayed shares may qualify, without
            # overwriting the insufficient observation or enabling submission.
            qs['TMV']['as']=1000
            self.assertEqual(pp.cycle(q,db,env,lines.append),'preview_recorded')
            self.assertEqual(pp.cycle(q,db,{}),'preview_already_recorded')
            self.assertEqual(len(lines),2)
            self.assertTrue(pp.accepted_attempt(db,self.day))
            self.assertTrue(json.loads(lines[1].partition(' ')[2])['display_capacity_pass'])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM opening_attempts').fetchone(),(2,))
            self.assertEqual(db.execute('SELECT SUM(accepted) FROM opening_attempts').fetchone(),(1,))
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


class BasicPolicyTests(unittest.TestCase):
    def test_exact_calendar_expiry(self):
        from datetime import date
        for day,feed in [('2026-12-09','sip'),('2026-12-10','iex'),('2026-12-31','iex'),('2027-01-01','sip')]:
            self.assertEqual(pp.quote_feed(date.fromisoformat(day)),feed)

    def test_bilateral_spread_and_sizes(self):
        q={'bp':'100','ap':'100.5','bs':10,'as':10}
        pp.validate_basic_quotes({'TMF':q})
        for changes in ({'ap':'0'},{'bs':0},{'as':0},{'bs':'1.5'},{'as':'0.5'},{'bp':'101'},{'ap':'102'}):
            with self.assertRaises(pp.Block):
                pp.validate_basic_quotes({'TMF':dict(q,**changes)})

    def test_basic_preflight_connectivity_not_opening(self):
        from unittest.mock import Mock
        q=Mock()
        def get(path,params=None,*,data=False):
            if path=='/v2/clock': return {'timestamp':'2026-12-11T18:00:00-05:00'}
            if path=='/v2/calendar': return [{'date':'2026-12-11'}]
            if path.startswith('/v2/assets/'):
                s=path.split('/')[-1]; return {'symbol':s,'status':'active','tradable':True,'fractionable':s!='HCMT'}
            if path=='/v2/stocks/quotes/latest' and data:
                self.assertEqual(params['feed'],'iex')
                return {'quotes':{s:{'t':'fixture'} for s in params['symbols'].split(',')}}
            raise AssertionError(path)
        q.api.side_effect=get
        out=pp.data_preflight(q,lambda _:None)
        self.assertTrue(out['all_pass'])
        self.assertEqual(out['quote_feed'],'iex')
        self.assertFalse(out['opening_validated'])
        self.assertFalse(out['submissions_enabled'])
        q.cycle.assert_not_called()

    def test_basic_cycle_records_source_without_orders(self):
        from unittest.mock import Mock
        fixture=DurablePreviewTests().fixture()
        vals,quotes,caps,_=fixture
        quotes={s:dict(x,t='2026-12-11T09:30:00-05:00',bs=100) for s,x in quotes.items()}
        q=Mock()
        def get(path,params=None,*,data=False):
            if path=='/v2/clock': return {'timestamp':'2026-12-11T09:30:01-05:00','is_open':True}
            if path.startswith('/v2/assets/'): return caps[path.split('/')[-1]]
            if path=='/v2/stocks/quotes/latest' and data:
                self.assertEqual(params['feed'],'iex'); return {'quotes':quotes}
            raise AssertionError(path)
        q.api.side_effect=get
        q.today_signal.return_value=((None,'TMV',True),datetime.fromisoformat('2026-12-10').date())
        q.make_plan.return_value=[dict(symbol=k,notional=v) for k,v in vals.items()]
        with patch.dict('os.environ',{},clear=True), TemporaryDirectory() as t, closing(pp.open_journal(Path(t),lambda _:True)) as db, patch.object(pp,'inspect_account',return_value=dict(binding='match',status='reconciled',account_fingerprint='test')), patch.object(pp,'paper_reader',return_value=lambda *_:None):
            out=[]
            self.assertEqual(pp.cycle(q,db,{'APCA_API_KEY_ID':'x','APCA_API_SECRET_KEY':'y'},out.append),'preview_insufficient_display')
            record=json.loads(out[0].partition(' ')[2])
            self.assertEqual(record['quote_scope'],'IEX_only_not_NBBO')
            self.assertFalse(record['execution_authorized'])
            self.assertFalse(record['submissions_enabled'])
            self.assertLessEqual(pp.D(record['exposure_bound']),pp.CAP)
            q.cycle.assert_not_called()




class OperationalOpeningTests(unittest.TestCase):
    setUp=DurablePreviewTests.setUp
    fixture=DurablePreviewTests.fixture
    def test_funded_opening_receipt_and_exact_basket(self):
        from unittest.mock import Mock
        vals,quotes,caps,_=self.fixture()
        for row in quotes.values():
            row.update(t='2026-12-11T09:30:00-05:00',bs=1000)
            row['as']=1000
        q=Mock()
        def get(path,params=None,*,data=False):
            if path=='/v2/clock':
                return {'timestamp':'2026-12-11T09:30:01-05:00','is_open':True}
            if path.startswith('/v2/assets/'):
                return caps[path.split('/')[-1]]
            if path=='/v2/stocks/quotes/latest':
                return {'quotes':quotes}
            raise AssertionError(path)
        q.api.side_effect=get
        q.today_signal.return_value=((None,'TMV',True),datetime.fromisoformat('2026-12-10').date())
        orders=[dict(symbol=k,notional=v) for k,v in vals.items()]
        q.make_plan.return_value=orders
        gate=Mock(return_value={'sha256':'a'*64,'flat_funded_reconciled':True})
        env={'APCA_API_KEY_ID':'x','APCA_API_SECRET_KEY':'y','KEY6030_PAPER_ACCOUNT_ID':'fixture'}
        with TemporaryDirectory() as t, closing(pp.open_journal(Path(t),lambda _:True)) as db, patch.object(pp,'inspect_account',return_value=dict(binding='match',status='reconciled',account_fingerprint='test')), patch.object(pp,'paper_reader',return_value=lambda *_:None):
            out=[]
            gate.side_effect=[ValueError('funded_sync_stale')]
            with self.assertRaises(pp.StageFailure):
                pp.cycle(q,db,env,out.append,funded_gate=gate)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM opening_attempts').fetchone(),(0,))
            gate.side_effect=None
            q.make_plan.return_value=orders+[orders[0]]
            with self.assertRaisesRegex(pp.Block,'unexpected_key_basket'):
                pp.cycle(q,db,env,out.append,funded_gate=gate)
            q.make_plan.return_value=orders
            gate.side_effect=[gate.return_value,ValueError('funded_sync_stale')]
            with self.assertRaises(pp.StageFailure):
                pp.cycle(q,db,env,out.append,funded_gate=gate)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM opening_attempts').fetchone(),(0,))
            gate.side_effect=None
            self.assertEqual(pp.cycle(q,db,env,out.append,funded_gate=gate),'preview_recorded')
            self.assertEqual(len(out),2)
            record=json.loads(out[0].partition(' ')[2])
            final=json.loads(out[1].partition(' ')[2])
            self.assertTrue(record['operational_opening_pass'])
            self.assertEqual(set(record['quote_snapshot']),set(vals))
            self.assertEqual(final['funded_sync_sha256'],'a'*64)
            self.assertEqual(final['status'],'opening_preview_validated')
            self.assertFalse(final['execution_authorized'])
            self.assertFalse(final['submissions_enabled'])
            q.cycle.assert_not_called()

class RuntimeDependencyTests(unittest.TestCase):
    def test_lock_matches_runtime_versions(self):
        import service
        lines=service.RUNTIME_LOCK.read_text().splitlines()
        declared={}
        for line in lines:
            if not line or line.startswith("#"):
                continue
            package, hash_arg=line.split()
            name, version=package.split("==")
            self.assertRegex(hash_arg,r"^--hash=sha256:[a-f0-9]{64}$")
            declared[name]=version
        self.assertEqual(declared,service.RUNTIME_VERSIONS)

    def test_dependency_installer_never_inherits_secrets(self):
        import service
        with patch.dict("os.environ", {"APCA_API_SECRET_KEY":"fixture-secret","APCA_API_KEY_ID":"fixture-key","PIP_INDEX_URL":"https://untrusted.invalid"}), patch.object(service,"runtime_dependencies_ready",side_effect=[False,True]), patch.object(service.subprocess,"run") as runner:
            service.ensure_runtime_dependencies()
        args=runner.call_args.args[0]
        kwargs=runner.call_args.kwargs
        self.assertIn("--require-hashes",args)
        self.assertIn("--only-binary=:all:",args)
        self.assertIn("--isolated",args)
        self.assertEqual(set(kwargs["env"]),{"HOME","PATH","LANG","PIP_CONFIG_FILE"})
        self.assertNotIn("fixture-secret",str(runner.call_args))
        self.assertTrue(kwargs["check"])
        self.assertEqual(kwargs["timeout"],180)

    def test_dependency_mismatch_blocks(self):
        import service
        with patch.object(service,"runtime_dependencies_ready",return_value=False), patch.object(service.subprocess,"run"):
            with self.assertRaisesRegex(RuntimeError,"runtime_dependency_lock_mismatch"):
                service.ensure_runtime_dependencies()

# Render's existing test_core build gate also exercises the full funded core.
def load_tests(loader, tests, pattern):
    import importlib
    for name in ('test_broker_ledger','test_funded_ledger','test_gateway',
                 'test_operational_acceptance','test_ops069','test_receipt_integrity',
                 'test_reserved_ledger','test_broker_sync','test_paper_submit'):
        tests.addTests(loader.loadTestsFromModule(importlib.import_module(name)))
    return tests
