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
