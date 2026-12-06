"""Testy bez internetu.  python -m unittest discover tests -v"""
import csv
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import minute_bot as m  # noqa: E402

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


class TestSignal(unittest.TestCase):
    def test_dip_detected(self):
        close = pd.Series([100.0] * 10 + [99, 98, 97.5, 97.2, 96.9])
        self.assertTrue(m.signal(close, 96.85, 96.95)["dip"])          # o 3,1 % pod maximem 100

    def test_no_dip(self):
        self.assertFalse(m.signal(pd.Series([100.0] * 14 + [98.0]), 97.95, 98.05)["dip"])

    def test_old_high_outside_window_ignored(self):
        close = pd.Series([120.0] + [100.0] * 15 + [98.5])
        self.assertFalse(m.signal(close, 98.45, 98.55)["dip"])

    def test_single_spike_in_bars_is_ignored(self):
        close = pd.Series([100.0] * 10 + [110.0] + [100.0] * 4)        # jedna chybná svíčka +10 %
        self.assertFalse(m.signal(close, 99.95, 100.05)["dip"])        # není to propad o 9 %

    def test_bad_data_and_wide_spread_block_buy(self):
        close = pd.Series([100.0] * 12 + [98.0, 97.5, 96.8])
        self.assertFalse(m.signal(close, 90.0, 90.1)["data_ok"])       # svíčky 96,8 vs. nabídka 90
        wide = m.signal(close, 96.4, 97.2)
        self.assertFalse(wide["dip"])
        self.assertEqual(m.decide(wide, None, False, NOW)[0], "WAIT")


class TestDecide(unittest.TestCase):
    SIG = {"price": 100.0, "bid": 100.0, "ask": 100.0, "drop": -0.031, "spread": 0.0, "data_ok": True, "dip": True}

    def test_buy_on_dip(self):
        self.assertEqual(m.decide(self.SIG, None, False, NOW)[0], "BUY")

    def test_no_buy_without_dip_or_when_blocked(self):
        self.assertEqual(m.decide({**self.SIG, "dip": False}, None, False, NOW)[0], "WAIT")
        self.assertEqual(m.decide(self.SIG, None, True, NOW)[0], "WAIT")

    def test_exits(self):
        pos = {"entry": 100.0, "time": NOW.isoformat()}
        self.assertEqual(m.decide({**self.SIG, "bid": 103.1}, pos, False, NOW)[0], "SELL")          # take-profit
        self.assertEqual(m.decide({**self.SIG, "bid": 98.4}, pos, False, NOW)[0], "SELL")           # stop-loss
        later = NOW + timedelta(minutes=61)
        self.assertEqual(m.decide({**self.SIG, "bid": 100.5}, pos, False, later)[0], "SELL")        # časový limit
        self.assertEqual(m.decide({**self.SIG, "bid": 100.5}, pos, False, NOW)[0], "HOLD")
        # chybná svíčka +9 % nesmí spustit "take-profit", když skutečná nabídka je pod nákupem
        self.assertEqual(m.decide({**self.SIG, "price": 109.0, "bid": 99.0}, pos, False, NOW)[0], "HOLD")


class TestResults(unittest.TestCase):
    def test_pl_per_coin_from_journal(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "j.csv")
        with open(p, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["cas_utc", "mena", "akce", "cena", "mnozstvi", "duvod"])
            w.writerow(["2026-12-04T10:00:00+00:00", "ETH/USD", "BUY", 1500, 6.5, ""])
            w.writerow(["2026-12-04T10:01:00+00:00", "SOL/USD", "BUY", 100, 99, ""])
            w.writerow(["2026-12-04T10:30:00+00:00", "ETH/USD", "SELL", 1545, 6.48, ""])
            w.writerow(["2026-12-04T10:40:00+00:00", "SOL/USD", "SELL", 98.5, 98.75, ""])
        with mock.patch.object(m, "JOURNAL", p):
            t = m.trade_results()
        self.assertEqual([x[1] for x in t], ["ETH/USD", "SOL/USD"])
        self.assertAlmostEqual(t[0][2], 6.48 * 1545 * 0.9975 - 6.5 * 1500, places=2)
        self.assertLess(t[1][2], 0)


class TestLoop(unittest.TestCase):
    def test_one_cycle_buys_both_dips_and_writes_status(self):
        class FakeBroker:
            def __init__(self):
                self.h = {}

            def closes(self):
                s = pd.Series([100.0] * 12 + [98.0, 97.5, 96.8])
                return {"ETH/USD": s * 15, "SOL/USD": s}

            def quotes(self):
                return {"ETH/USD": (1451.9, 1452.1), "SOL/USD": (96.79, 96.81)}

            def qty(self, sym):
                return self.h.get(sym, 0.0)

            def buy(self, sym, usd):
                px = 1452.0 if sym == "ETH/USD" else 96.8
                self.h[sym] = usd / px * 0.9975
                return px, self.h[sym]

            def sell_all(self, sym):
                q = self.h.pop(sym)
                return 1.0, q

        d = tempfile.mkdtemp()
        calls = iter([0, 0, 10 ** 10])
        with mock.patch.object(m, "Broker", FakeBroker), mock.patch.object(m, "STATE", os.path.join(d, "s.json")), \
             mock.patch.object(m, "JOURNAL", os.path.join(d, "j.csv")), mock.patch.object(m, "STATUS", os.path.join(d, "S.md")), \
             mock.patch.object(m.time, "time", lambda: next(calls)), mock.patch.object(m.time, "sleep", lambda s: None), \
             mock.patch.object(sys, "argv", ["x", "--minutes", "1"]):
            m.main()
        j = open(os.path.join(d, "j.csv"), encoding="utf-8").read()
        self.assertEqual(j.count("BUY"), 2)
        self.assertIn("Lovec propadů", open(os.path.join(d, "S.md"), encoding="utf-8").read())


if __name__ == "__main__":
    unittest.main()
