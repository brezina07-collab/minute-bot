"""Testy bez internetu.  python -m unittest discover tests -v"""
import os
import sys
import unittest

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import minute_bot as m  # noqa: E402

SIG = {"price": 100.0, "cross_up": True, "trend_down": False, "rsi": 50.0}


class TestDecide(unittest.TestCase):
    def test_buy_on_cross(self):
        self.assertEqual(m.decide(SIG, None, False)[0], "BUY")

    def test_no_buy_when_overheated_or_no_cross_or_blocked(self):
        self.assertEqual(m.decide({**SIG, "rsi": 80}, None, False)[0], "WAIT")
        self.assertEqual(m.decide({**SIG, "cross_up": False}, None, False)[0], "WAIT")
        self.assertEqual(m.decide(SIG, None, True)[0], "WAIT")

    def test_take_profit_stop_loss_and_trend_exit(self):
        pos = {"entry": 100.0}
        self.assertEqual(m.decide({**SIG, "price": 100.5}, pos, False)[0], "SELL")
        self.assertEqual(m.decide({**SIG, "price": 99.6}, pos, False)[0], "SELL")
        self.assertEqual(m.decide({**SIG, "price": 100.1, "trend_down": True}, pos, False)[0], "SELL")
        self.assertEqual(m.decide({**SIG, "price": 100.1}, pos, False)[0], "HOLD")


class TestSignal(unittest.TestCase):
    def test_cross_detected(self):
        down = np.linspace(110, 100, 60)
        up = np.linspace(100, 104, 8)
        close = pd.Series(np.r_[down, up])
        crosses = [m.signal(close.iloc[:i])["cross_up"] for i in range(40, len(close) + 1)]
        self.assertTrue(any(crosses))
        self.assertEqual(sum(crosses), 1)          # křížení nahoru se ohlásí jen jednou


if __name__ == "__main__":
    unittest.main()
