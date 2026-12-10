import unittest,tempfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from reserved_ledger import ReservedLedger
from decimal import Decimal
class Reservations(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'db'; self.b=ReservedLedger(self.path,'test','20000'); self.m={'TMF':'100'}
    def reserve(self,id,q='100',side='buy'): return self.b.reserve(id,'TMF',side,q,'100','10',self.m)
    def fill(self,id,event,q='50'): return self.b.execute(id,event,q,'100','5',self.m)
    def test_double_buy(self):
        self.reserve('a')
        with self.assertRaises(ValueError): self.reserve('b')
    def test_partial_restart(self):
        self.reserve('a'); self.fill('a','e'); self.b=ReservedLedger(self.path,'test'); self.fill('a','f'); self.assertEqual(self.b.snapshot(self.m)['cash'],Decimal('9990'))
    def test_cancel(self):
        self.reserve('a'); self.b.cancel('a'); self.reserve('b')
        with self.assertRaises(ValueError): self.fill('a','e')
    def test_duplicate(self):
        self.reserve('a'); self.assertEqual(self.fill('a','e'),self.fill('a','e')); self.assertEqual(self.b.snapshot(self.m)['cash'],Decimal('14995'))
    def test_inventory(self):
        self.reserve('a'); self.fill('a','e','100'); self.reserve('s','80','sell')
        with self.assertRaises(ValueError): self.reserve('t','30','sell')
    def test_bypass(self):
        with self.assertRaises(ValueError): self.b.apply_fill('e','TMF','buy','1','100','0',self.m)
    def test_overfill(self):
        self.reserve('a')
        with self.assertRaises(ValueError): self.fill('a','e','101')
        self.assertEqual(self.b.snapshot(self.m)['cash'],Decimal('20000'))
    def test_concurrent(self):
        def run(i):
            try: self.reserve(str(i)); return True
            except ValueError: return False
        with ThreadPoolExecutor(2) as pool: self.assertEqual(sum(pool.map(run,range(2))),1)
    def test_tamper(self):
        self.reserve('a'); self.fill('a','e')
        with self.b.connect() as db: db.execute("UPDATE reserved_events SET receipt='{}'")
        with self.assertRaises(ValueError): self.fill('a','e')
