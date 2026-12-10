import unittest
from datetime import datetime, timezone
from unittest.mock import Mock
from operational_acceptance import inspect, validate_fills, Block, START

class AcceptanceTests(unittest.TestCase):
    def reader(self,**kw):
        r=Mock(); a=dict(id='00000000-0000-0000-0000-000000000001',currency='USD',status='ACTIVE',cash='20000',equity='20000',portfolio_value='20000',account_blocked=False,trading_blocked=False,trade_suspended_by_user=False); a.update(kw)
        r._account.return_value=a; r._get.return_value=[]; r.fills.return_value=[]
        return r
    def inspect(self,r): return inspect(r,datetime(2026,12,10,tzinfo=timezone.utc))
    def test_flat(self):
        x=self.inspect(self.reader()); self.assertTrue(x['all_read_checks_pass']); self.assertEqual(x['fill_count'],0); self.assertFalse(x['execution_reconciled'])
    def test_blocked(self): self.assertFalse(self.inspect(self.reader(trading_blocked=True))['all_read_checks_pass'])
    def test_cash_mismatch(self): self.assertFalse(self.inspect(self.reader(equity='21000'))['checks']['accounting_match'])
    def test_pending_order(self):
        r=self.reader(); o=[{'id':'00000000-0000-0000-0000-000000000002'}]; r._get.side_effect=[[],o,[],o]; self.assertFalse(self.inspect(r)['checks']['open_orders_clear'])
    def test_unstable_inventory(self):
        r=self.reader(); r._get.side_effect=[[],[],[{'symbol':'TMF','qty':'1','market_value':'10'}],[]]
        with self.assertRaises(Block): self.inspect(r)
    def test_fill_duplicates(self):
        row=dict(id='event',order_id='00000000-0000-0000-0000-000000000003',transaction_time='2026-12-08T00:00:00Z',activity_type='FILL',type='fill',qty='1',price='100',cum_qty='1',leaves_qty='0',side='buy',symbol='TMF')
        self.assertEqual(validate_fills([row],START,'2026-12-10T00:00:00Z'),1)
        with self.assertRaises(Block): validate_fills([row,row],START,'2026-12-10T00:00:00Z')
    def test_cap(self):
        r=self.reader(cash='1000'); p=[{'symbol':'TMF','qty':'190','market_value':'19000'}]; r._get.side_effect=[p,[],p,[]]; self.assertFalse(self.inspect(r)['checks']['exposure_cap'])
