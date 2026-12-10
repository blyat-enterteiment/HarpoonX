import unittest,tempfile
from pathlib import Path
from broker_ledger import BrokerLedger
class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'b.sqlite'; self.b=BrokerLedger(self.path,'fixture','20000')
    def fill(self,qty='190',marks=None):
        return self.b.ingest('e','o','TMF','buy',qty,'100','0',{'TMF':'100'} if marks is None else marks)
    def test_cap_fact(self):
        self.assertIn('exposure_cap',self.fill()['flags']); self.assertTrue(self.b.reconcile('1000',{'TMF':'190'}))
    def test_duplicate_restart(self):
        r=self.fill(); self.b=BrokerLedger(self.path,'fixture'); self.assertEqual(r,self.fill()); self.assertTrue(self.b.reconcile('1000',{'TMF':'190'}))
    def test_conflict(self):
        self.fill(); self.assertRaises(ValueError,self.fill,'191')
    def test_missing_marks(self):
        self.assertIn('missing_marks',self.fill(marks={})['flags']); self.assertTrue(self.b.reconcile('1000',{'TMF':'190'}))
    def test_negative_cash(self):
        self.assertIn('negative_cash',self.fill('210')['flags']); self.assertTrue(self.b.reconcile('-1000',{'TMF':'210'}))
    def test_no_submit(self):
        self.assertRaises(ValueError,self.b.reserve)
    def test_mismatch(self):
        self.fill(); self.assertFalse(self.b.reconcile('1001',{'TMF':'190'}))
