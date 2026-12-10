"""Synthetic engineering tests; not the original 32 economic evaluations."""
import tempfile
import unittest
from pathlib import Path
from decimal import Decimal
from funded_ledger import FundedLedger, funded_plan

class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"ledger.sqlite"
        self.book=FundedLedger(self.path,"test","20000")
        self.marks={"TMF":"100","HCMT":"25"}
    def buy(self,event="a",qty="100"):
        return self.book.apply_fill(event,"TMF","buy",qty,"100","10",self.marks)
    def test_restart(self):
        self.buy()
        reopened=FundedLedger(self.path,"test")
        self.assertEqual(reopened.snapshot(self.marks)["cash"],Decimal("9990"))
    def test_duplicate(self):
        self.assertEqual(self.buy(),self.buy())
        self.assertEqual(self.book.snapshot(self.marks)["positions"]["TMF"],Decimal("100"))
    def test_conflict(self):
        self.buy()
        with self.assertRaises(ValueError): self.buy(qty="99")
    def test_cap_rollback(self):
        with self.assertRaises(ValueError): self.buy(qty="181")
        self.assertEqual(self.book.snapshot(self.marks)["cash"],Decimal("20000"))
    def test_oversell(self):
        with self.assertRaises(ValueError):
            self.book.apply_fill("s","TMF","sell","1","100","0",self.marks)
    def test_fractional_hcmt(self):
        with self.assertRaises(ValueError):
            self.book.apply_fill("h","HCMT","buy","1.5","25","0",self.marks)
    def test_account_binding(self):
        with self.assertRaises(ValueError): FundedLedger(self.path,"other")
    def test_dynamic_equity(self):
        self.buy()
        result=funded_plan(self.book,{"TMF":"110"},"TMF",True,lambda p,c,k,r:c)
        self.assertEqual(result,Decimal("20990"))
    def test_missing_mark(self):
        self.buy()
        with self.assertRaises(ValueError): self.book.snapshot({})
    def test_sell(self):
        self.buy()
        self.book.apply_fill("s","TMF","sell","50","100","5",self.marks)
        self.assertEqual(self.book.snapshot(self.marks)["equity"],Decimal("19985"))

if __name__=="__main__": unittest.main()
