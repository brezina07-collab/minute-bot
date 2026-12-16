"""Testy cvičného snipera bez internetu.  python -m unittest discover sniper/tests"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sniper as s  # noqa: E402


def pool(addr, price=0.001, liq=10_000, buys=30, buyers=20, age_min=30, quote="WETH", token="0xabc"):
    created = (datetime.now(timezone.utc) - timedelta(minutes=age_min)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"attributes": {"address": addr, "name": f"TOK / {quote}", "base_token_price_usd": str(price),
                           "reserve_in_usd": str(liq), "fdv_usd": "50000", "pool_created_at": created,
                           "transactions": {"h1": {"buys": buys, "buyers": buyers}}},
            "relationships": {"base_token": {"data": {"id": f"eth_{token}"}}}}


class TestSelect(unittest.TestCase):
    def test_filters(self):
        ok = s.parse_pool(pool("a"))
        with mock.patch.object(s, "honeypot_ok", return_value=(True, "ok")):
            self.assertTrue(s.select(ok, "eth")[0])
        self.assertFalse(s.select(s.parse_pool(pool("b", quote="USDT")), "eth")[0])
        self.assertFalse(s.select(s.parse_pool(pool("c", age_min=500)), "eth")[0])
        self.assertFalse(s.select(s.parse_pool(pool("d", liq=500)), "eth")[0])
        self.assertEqual(s.select(s.parse_pool(pool("e", buys=3)), "eth")[1], "málo kupujících")
        with mock.patch.object(s, "honeypot_ok", return_value=(False, "honeypot – nejde prodat")):
            self.assertFalse(s.select(ok, "eth")[0])


class TestExit(unittest.TestCase):
    def pos(self):
        c = s.parse_pool(pool("a", price=1.0, liq=10_000))
        return s.open_position(c, "solana")

    def test_costs_on_entry(self):
        p = self.pos()
        self.assertAlmostEqual(p["entry"], 1.02)
        g = 100 * 0.99 - 0.05
        self.assertAlmostEqual(s.exit_value(p, 1.02, "solana"), g * (0.98 - g / 10_000) * 0.99 - 0.05, places=4)

    def test_take_profit_trailing_rug(self):
        p = self.pos()
        self.assertEqual(s.check_exit(p, {"price": 5.0, "liq": 20_000})[1:], ("Take-profit 2×", 2.04))
        p = self.pos()
        s.check_exit(p, {"price": 1.5, "liq": 20_000})
        self.assertTrue(s.check_exit(p, {"price": 1.34, "liq": 20_000})[1].startswith("Trailing"))
        p = self.pos()
        self.assertIn("rug pull", s.check_exit(p, {"price": 0.2, "liq": 1_000})[1])
        p = self.pos()
        self.assertEqual(s.check_exit(p, {"price": 1.0, "liq": 0})[1:], ("Pool uzavřen / přesunut – prodáno za poslední cenu", 1.0))
        p = self.pos()
        for _ in range(14):
            self.assertFalse(s.check_exit(p, None)[0])
        self.assertTrue(s.check_exit(p, None)[0])


class TestVariants(unittest.TestCase):
    def test_strict_needs_survival_and_interest(self):
        young = s.parse_pool(pool("a", liq=50_000, buys=100, buyers=80, age_min=10, quote="SOL"))
        old = s.parse_pool(pool("b", liq=50_000, buys=100, buyers=80, age_min=45, quote="SOL"))
        self.assertTrue(s.select(young, "solana", "video")[0])
        self.assertEqual(s.select(young, "solana", "prisny")[1], "ještě moc mladý")
        self.assertTrue(s.select(old, "solana", "prisny")[0])
        self.assertFalse(s.select(old, "solana", "trpelivy")[0])

    def test_patient_exits(self):
        p = s.open_position(s.parse_pool(pool("a", price=1.0, quote="SOL")), "solana", "trpelivy")
        self.assertFalse(s.check_exit(p, {"price": 2.2, "liq": 20_000})[0])     # 2× ještě neprodává
        self.assertTrue(s.check_exit(p, {"price": 1.5, "liq": 20_000})[1].startswith("Trailing stop −30"))


class TestCycle(unittest.TestCase):
    def test_buy_then_sell_and_status(self):
        d = tempfile.mkdtemp()
        prices = {"now": 0.001}
        def fake_get(url, retries=2):
            if "new_pools?page=1" in url and "solana" in url:
                return {"data": [pool("p1", price=0.001, quote="SOL")]}
            if "pools/multi" in url:
                return {"data": [pool("p1", price=prices["now"], quote="SOL")]}
            return {"data": []}
        with mock.patch.object(s, "get", fake_get), mock.patch.object(s, "JOURNAL", os.path.join(d, "t.csv")), \
             mock.patch.object(s, "STATUS", os.path.join(d, "S.md")):
            with mock.patch.object(s, "STATE", os.path.join(d, "none.json")):
                st = s.load_state()
            s.cycle(st, scan_new=True)
            self.assertEqual([p["var"] for p in st["open"]], ["video"])   # mladý malý token -> jen varianta „video“
            s.cycle(st, scan_new=True)                     # stejný pool se nekoupí dvakrát
            self.assertEqual(len(st["open"]), 1)
            prices["now"] = 0.0025
            s.cycle(st, scan_new=False)                    # 2,5× -> take-profit
            self.assertEqual(len(st["open"]), 0)
            s.write_status(st)
            txt = open(os.path.join(d, "S.md"), encoding="utf-8").read()
            self.assertIn("Take-profit", txt)
            self.assertIn("Solana", txt)


if __name__ == "__main__":
    unittest.main()
