import unittest
import numpy as np
import pandas as pd
from .noise import book, efficiency


class NoiseTests(unittest.TestCase):
    def test_paths(self):
        values = pd.DataFrame({'trend':range(15),'flat':[5]*15,'zig':[1,2]*7+[1]})
        result = efficiency(values,4)
        np.testing.assert_allclose(result.iloc[-1], [1,0,0])
        pd.testing.assert_frame_equal(result.iloc[:9],efficiency(values.iloc[:9],4))

    def test_expiry_cash_and_costs(self):
        dates = pd.bdate_range('2025-01-06',periods=30)
        mask = np.zeros((30,2),dtype=bool)
        mask[0]=True
        ones = np.ones(mask.shape)
        panel = dates, {}, (ones*50,ones*50,ones,ones*0)
        for horizon in (15,20):
            nav,trades = book(panel,mask,horizon,.002,0,30)
            self.assertAlmostEqual(nav[-1],20000-20000/3*.004)
            self.assertEqual(len(trades),2)
            self.assertEqual(trades[0][2],dates[dates.searchsorted(dates[0]+pd.Timedelta(days=horizon))])
