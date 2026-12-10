import unittest, tempfile, sqlite3, json
from pathlib import Path
from funded_ledger import FundedLedger

class IntegrityTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'book.db'
        self.book=FundedLedger(self.path,'test','20000')
    def fill(self):
        return self.book.apply_fill('a','TMF','buy','100','100','10',{'TMF':'100'})
    def test_tampered_receipt(self):
        receipt=self.fill(); receipt['cash']='999999'
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE funded_fills SET receipt=?',(json.dumps(receipt),))
        with self.assertRaisesRegex(ValueError,'receipt integrity'): self.fill()
        self.assertEqual(str(self.book.snapshot({'TMF':'100'})['cash']),'9990')
    def test_tampered_hash(self):
        self.fill()
        with sqlite3.connect(self.path) as db: db.execute("UPDATE funded_fills SET receipt_sha='bad'")
        with self.assertRaisesRegex(ValueError,'receipt integrity'): self.fill()
    def test_restart_duplicate(self):
        receipt=self.fill(); self.book=FundedLedger(self.path,'test')
        self.assertEqual(receipt,self.fill())
    def test_legacy_rejected(self):
        path=self.path.parent/'legacy.db'
        with sqlite3.connect(path) as db: db.execute('CREATE TABLE funded_fills(event TEXT PRIMARY KEY,payload TEXT,receipt TEXT)')
        with self.assertRaisesRegex(ValueError,'verified migration'): FundedLedger(path,'test','20000')
