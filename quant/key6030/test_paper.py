import os
import sqlite3
import unittest
from unittest.mock import patch
import pandas as pd
from . import paper

class TestPaper(unittest.TestCase):
    def test_cycle(self):
        orders={}
        now=pd.Timestamp("2026-10-01")
        db=sqlite3.connect(":memory:")
        def fake(path,params=None,order=None,**kwargs):
            if path=="/v2/clock": return dict(is_open=True,timestamp="2026-10-01T13:31:00Z")
            if path=="/v2/account": return dict(id="demo",cash="20000",equity="20000",trading_blocked=False,account_blocked=False)
            if path=="/v2/positions": return []
            if path.endswith("by_client_order_id"): return orders.get(params["client_order_id"])
            if order:
                cid=order["client_order_id"]
                self.assertNotIn(cid,orders)
                orders[cid]=dict(status="accepted",client_order_id=cid)
                return orders[cid]
            return [v for v in orders.values() if v['status']!='filled']
        with patch.object(paper,'api',fake),patch.object(paper,'today_signal',return_value=((now,'TMF',True),now.date())),patch.dict(os.environ,KEY6030_PAPER_ACCOUNT_ID="demo"):
            plan=paper.cycle(db,False)
            self.assertEqual(len(plan),5)
            self.assertFalse(orders)
            # The archived direct-submit route must fail before contacting Alpaca.
            with self.assertRaisesRegex(RuntimeError,"Legacy submission disabled"):
                paper.cycle(db,True)
            self.assertFalse(orders)

    def test_direct_order_and_untrusted_path_rejected(self):
        with patch.object(paper.request,"build_opener") as opener:
            for body in ({},{"symbol":"TMF","qty":"1","side":"buy"}):
                with self.assertRaisesRegex(RuntimeError,"Legacy submission disabled"):
                    paper.api("/v2/orders",order=body)
            with self.assertRaisesRegex(ValueError,"Unsupported legacy read path"):
                paper.api("//untrusted.example")
            opener.assert_not_called()

    def test_explicit_get_only(self):
        from unittest.mock import MagicMock
        response=MagicMock()
        response.__enter__.return_value=response
        response.read.return_value=b'{}'
        with patch.dict(os.environ,APCA_API_KEY_ID="fixture",APCA_API_SECRET_KEY="fixture"),patch.object(paper.request,"build_opener") as opener:
            opener.return_value.open.return_value=response
            paper.api("/v2/clock")
            req=opener.return_value.open.call_args.args[0]
            self.assertEqual(req.get_method(),"GET")
            self.assertIsNone(req.data)

    def test_switch(self):
        plan=paper.make_plan({'TMV':{'qty':'120','market_value':'12000'}},paper.D(20000),'TMF',True)
        self.assertEqual(plan[0]['side'],'sell')
        self.assertEqual(paper.D(plan[0]['qty']),120)
        self.assertLess(sum(paper.D(o['notional']) for o in plan[1:]),18000)
