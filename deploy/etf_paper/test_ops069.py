import unittest,sqlite3
import test_gateway
from reserved_ledger import ReservedLedger
from alpaca_reader import PaperReader
from unittest.mock import Mock

class LegacyTests(test_gateway.TestGateway):
 def test_legacy_reserve_cancel(self):
  self.reserve(); b=ReservedLedger(self.path,'a')
  with self.assertRaises(sqlite3.IntegrityError): b.cancel('o')
  with self.assertRaises(sqlite3.IntegrityError): b.reserve('p','TMF','buy','1','100','0',self.m)

class ReaderTests(unittest.TestCase):
 def test_account_mismatch(self):
  r=PaperReader('k','s','00000000-0000-0000-0000-000000000001'); r._get=Mock(return_value={'id':'00000000-0000-0000-0000-000000000002','currency':'USD'})
  with self.assertRaises(ValueError): r.snapshot()
 def test_snapshot(self):
  r=PaperReader('k','s','00000000-0000-0000-0000-000000000001'); a={'id':r.account,'currency':'USD','cash':'100','equity':'110','portfolio_value':'110'}; r._get=Mock(side_effect=[a,[{'symbol':'TMF','qty':'1','market_value':'10'}],a]); self.assertEqual(r.snapshot()['equity'],110)
