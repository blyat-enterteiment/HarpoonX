import py_compile
import unittest
from service import ROOT,state

class HostTest(unittest.TestCase):
    def test_model(self):
        self.assertEqual((state["engine"],state["limit"],state["mode"]),("KEY6030",.90,"preview"))
        for filename in ["engine.py","paper.py"]:
            py_compile.compile(str(ROOT/"quant"/"key6030"/filename),doraise=True)
