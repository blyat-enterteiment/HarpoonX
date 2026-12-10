import unittest,tempfile,hmac,hashlib
from pathlib import Path
from gateway import Gateway
from funded_ledger import encode
class TestGateway(unittest.TestCase):
 def setUp(self):
  self.t=tempfile.TemporaryDirectory(); self.addCleanup(self.t.cleanup); self.path=Path(self.t.name)/'g.db'; self.key=b'x'*32; self.g=Gateway(self.path,'a',self.key,'20000'); self.m={'TMF':'100'}
 def reserve(self,strategy='KEY6030',oid='o'): return self.g.reserve(strategy,oid,'TMF','buy','100','100','10',self.m)
 def event(self): return dict(id='e',order='o',symbol='TMF',side='buy',qty='50',price='100',fee='5')
 def sign(self,e): return hmac.new(self.key,encode(['adapter-v1','a',e]).encode(),hashlib.sha256).hexdigest()
 def test_eligibility(self):
  with self.assertRaises(ValueError): self.reserve('RAPTOR')
 def test_forgery(self):
  with self.assertRaises(ValueError): self.g.ingest(self.event(),'0'*64,self.m)
 def test_partial_duplicate(self):
  self.reserve(); e=self.event(); a=self.g.ingest(e,self.sign(e),self.m); self.assertEqual(a['flags'],[]); self.assertEqual(a,self.g.ingest(e,self.sign(e),self.m)); self.assertEqual(a['cash'],'14995')
 def test_unmatched_halt(self):
  e=self.event(); self.assertIn('unmatched_fill',self.g.ingest(e,self.sign(e),self.m)['flags'])
  with self.assertRaises(ValueError): self.reserve()
 def test_legacy(self):
  from funded_ledger import FundedLedger
  import sqlite3
  b=FundedLedger(self.path,'a')
  with self.assertRaises(sqlite3.IntegrityError): b.apply_fill('x','TMF','buy','1','100','0',self.m)
  self.assertEqual(self.g.snapshot(self.m)['cash'],20000)
 def test_double_reserve(self):
  self.reserve()
  with self.assertRaises(ValueError): self.reserve(oid='p')
