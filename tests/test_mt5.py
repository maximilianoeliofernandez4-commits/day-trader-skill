import copy
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT, FIX

mt5 = load("trader-mt5", "mt5")

DIR = os.path.join(FIX, "trader-mt5")
CFG_PATH = os.path.join(ROOT, "trader-mt5", "config.example.json")
NOW = mt5.parse_utc("2026-12-03T11:10:00Z")   # a Thursday, 06:10 New York
BUY = {"symbol": "EURUSD", "side": "buy", "type": "market", "stop": 1.0817, "target": 1.0862}


def cfg(**over):
    with open(CFG_PATH) as fh:
        c = json.load(fh)
    c.update(over)
    return c


def data(plan=None, **over):
    d = mt5.load_dir(DIR)
    d["plan"] = dict(plan if plan is not None else BUY)
    d.update(over)
    return copy.deepcopy(d)


def blocks(res, word):
    return [b for b in res["blocks"] if b.startswith(word + ":")]


class Time(unittest.TestCase):
    def test_axi_day_starts_at_five_pm_new_york(self):
        self.assertEqual(mt5.day_start(NOW, cfg()), mt5.parse_utc("2026-12-02T22:00:00Z"))
        # in US daylight time 17:00 New York is 21:00 UTC
        self.assertEqual(mt5.day_start(mt5.parse_utc("2026-07-01T12:00:00Z"), cfg()),
                         mt5.parse_utc("2026-06-30T21:00:00Z"))
        # right after 17:00 a new day has started
        self.assertEqual(mt5.day_start(mt5.parse_utc("2026-12-03T22:01:00Z"), cfg()),
                         mt5.parse_utc("2026-12-03T22:00:00Z"))

    def test_axi_timestamps_with_seven_digit_fractions(self):
        self.assertEqual(mt5.parse_utc("2026-12-03T10:58:10.4244119+00:00").second, 10)
        self.assertEqual(mt5.parse_utc("2026-12-03T09:56:15.119+00:00").minute, 56)


class Day(unittest.TestCase):
    def test_the_demo_account_today(self):
        day = mt5.today_so_far(data(), cfg(), NOW)
        self.assertAlmostEqual(day["realized"], -4.96)        # -2.85 + 0.13 - 2.17 - 0.07
        self.assertAlmostEqual(day["open_risk"], 2.66)        # EURUSD sell 0.01, 1.08394 -> 1.0866
        self.assertEqual(day["entries"], 0)                   # yesterday's entries were before 17:00 NY
        self.assertEqual(day["problems"], [])

    def test_the_balance_deposit_is_not_a_trade(self):
        day = mt5.today_so_far(data(), cfg(), mt5.parse_utc("2026-12-02T21:30:00Z"))
        self.assertEqual(day["realized"], 0)
        self.assertEqual(day["entries"], 3)

    def test_a_pending_order_counts_as_a_trade_and_its_risk(self):
        d = data(orders=[{"symbol": "EURUSD", "type": "buy_limit", "volumeCurrentLots": 0.01,
                          "priceOrder": 1.0800, "priceSL": 1.0780, "priceTP": 1.0850}])
        day = mt5.today_so_far(d, cfg(), NOW)
        self.assertEqual(day["entries"], 1)
        self.assertAlmostEqual(day["open_risk"], 2.66 + 2.00)

    def test_a_stop_in_profit_is_zero_risk(self):
        d = data()
        d["positions"][0]["priceSL"] = 1.0830   # below the 1.08394 sell entry
        self.assertEqual(mt5.today_so_far(d, cfg(), NOW)["open_risk"], 0)


class Size(unittest.TestCase):
    def test_the_example(self):
        s = mt5.size(data(), cfg(), NOW)
        self.assertAlmostEqual(s["entry"], 1.08376)            # the ask
        self.assertAlmostEqual(s["loss_per_lot"], 206.00)
        self.assertAlmostEqual(s["daily_left"], 7.38)
        self.assertEqual(s["lots"], 0.02)
        self.assertAlmostEqual(s["loss_at_stop"], 4.12)

    def test_the_daily_limit_can_be_the_smaller_one(self):
        s = mt5.size(data(), cfg(max_daily_loss_usd=10), NOW)   # 10 - 4.96 - 2.66 = 2.38 left
        self.assertAlmostEqual(s["allowed_loss"], 2.38)
        self.assertEqual(s["lots"], 0.01)

    def test_too_far_a_stop_is_zero_lots(self):
        s = mt5.size(data(dict(BUY, stop=1.0700, target=1.1000)), cfg(), NOW)
        self.assertEqual(s["lots"], 0)
        self.assertIn("closer stop", s["note"])

    def test_usd_base_divides_by_the_price(self):
        d = data({"symbol": "USDJPY", "side": "buy", "type": "limit", "entry": 160.00, "stop": 159.50,
                  "target": 161.00})
        d["market"] = d["market"] + [{"symbol": "USDJPY", "currencyBase": "USD", "currencyProfit": "JPY",
                                      "contractSize": 100000, "digits": 3, "volumeMinLots": 0.01,
                                      "volumeMaxLots": 100, "volumeStepLots": 0.01}]
        s = mt5.size(d, cfg(), NOW)
        self.assertAlmostEqual(s["loss_per_lot"], 0.5 * 100000 / 159.50, places=2)   # $313.48
        self.assertEqual(s["lots"], 0.01)

    def test_a_cross_needs_a_rate(self):
        d = data({"symbol": "EURGBP", "side": "sell", "type": "limit", "entry": 0.8500, "stop": 0.8520,
                  "target": 0.8460})
        d["market"] = d["market"] + [{"symbol": "EURGBP", "currencyBase": "EUR", "currencyProfit": "GBP",
                                      "contractSize": 100000, "volumeMinLots": 0.01, "volumeStepLots": 0.01}]
        with self.assertRaises(mt5.MT5Error):
            mt5.size(d, cfg(), NOW)
        d["rates"] = {"GBP": 1.27}
        self.assertAlmostEqual(mt5.size(d, cfg(), NOW)["loss_per_lot"], 0.002 * 100000 * 1.27)


class Check(unittest.TestCase):
    def test_the_example_passes(self):
        res = mt5.check(data(dict(BUY, lots=0.02)), cfg(), NOW)
        self.assertEqual(res["verdict"], "PASS", res["blocks"])
        self.assertAlmostEqual(res["loss_at_stop"], 4.12)

    def test_one_more_step_breaks_the_trade_limit_only(self):
        res = mt5.check(data(dict(BUY, lots=0.03)), cfg(), NOW)
        self.assertEqual(res["verdict"], "BLOCK")
        self.assertTrue(blocks(res, "loss"))
        self.assertFalse(blocks(res, "daily loss"))

    def test_the_daily_limit(self):
        res = mt5.check(data(dict(BUY, lots=0.04)), cfg(), NOW)
        self.assertTrue(blocks(res, "daily loss"))

    def test_a_live_account_is_blocked_unless_allowed(self):
        d = data(dict(BUY, lots=0.02))
        d["account"]["accountType"] = "Live"
        self.assertTrue(blocks(mt5.check(d, cfg(), NOW), "account"))
        res = mt5.check(d, cfg(allow_live=True), NOW)
        self.assertEqual(res["verdict"], "PASS")
        self.assertTrue(any("LIVE" in w for w in res["warnings"]))

    def test_no_account_type_is_blocked(self):
        d = data(dict(BUY, lots=0.02))
        del d["account"]["accountType"]
        self.assertTrue(blocks(mt5.check(d, cfg(), NOW), "account"))

    def test_no_stop_and_wrong_side(self):
        nostop = dict(BUY, lots=0.02)
        del nostop["stop"]
        self.assertTrue(blocks(mt5.check(data(nostop), cfg(), NOW), "stop"))
        self.assertTrue(blocks(mt5.check(data(dict(BUY, lots=0.02, stop=1.0900)), cfg(), NOW), "stop"))

    def test_reward_risk(self):
        res = mt5.check(data(dict(BUY, lots=0.02, target=1.0850)), cfg(), NOW)
        self.assertTrue(blocks(res, "reward:risk"))

    def test_volume_step_and_limits(self):
        self.assertTrue(blocks(mt5.check(data(dict(BUY, lots=0.015)), cfg(), NOW), "volume"))
        self.assertTrue(blocks(mt5.check(data(dict(BUY, lots=0.005)), cfg(), NOW), "volume"))
        self.assertTrue(blocks(mt5.check(data(dict(BUY, lots=2)), cfg(max_loss_per_trade_usd=0,
                                                                     max_daily_loss_usd=0), NOW), "volume"))

    def test_trades_per_day(self):
        d = data(dict(BUY, lots=0.02))
        for i in range(5):
            d["fills"].insert(0, {"symbol": "EURUSD", "action": "dealbuy", "entry": "entryin", "profit": 0,
                                  "time": "2026-12-03T0%d:00:00Z" % (i + 1)})
        self.assertTrue(blocks(mt5.check(d, cfg(), NOW), "trades"))
        self.assertFalse(blocks(mt5.check(d, cfg(max_trades_per_day=6), NOW), "trades"))

    def test_an_open_position_without_a_stop_blocks_new_trades(self):
        d = data(dict(BUY, lots=0.02))
        d["positions"][0]["priceSL"] = 0
        self.assertTrue(blocks(mt5.check(d, cfg(), NOW), "open risk"))

    def test_market_closed_or_close_only(self):
        d = data(dict(BUY, lots=0.02))
        d["quote"]["tradeSessionOpen"] = False
        self.assertTrue(blocks(mt5.check(d, cfg(), NOW), "market"))
        d = data(dict(BUY, lots=0.02))
        d["quote"]["tradeMode"] = "shortonly"
        self.assertTrue(blocks(mt5.check(d, cfg(), NOW), "market"))

    def test_friday_afternoon(self):
        fri = mt5.parse_utc("2026-12-04T20:30:00Z")   # 15:30 New York
        self.assertTrue(blocks(mt5.check(data(dict(BUY, lots=0.02)), cfg(), fri), "friday"))
        self.assertFalse(blocks(mt5.check(data(dict(BUY, lots=0.02)), cfg(), NOW), "friday"))

    def test_blocked_symbol(self):
        self.assertTrue(blocks(mt5.check(data(dict(BUY, lots=0.02)), cfg(blocked=["eurusd"]), NOW), "blocked"))

    def test_fingerprint_changes_with_the_order(self):
        a = mt5.check(data(dict(BUY, lots=0.02)), cfg(), NOW)["fingerprint"]
        b = mt5.check(data(dict(BUY, lots=0.01)), cfg(), NOW)["fingerprint"]
        self.assertNotEqual(a, b)


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        for f in os.listdir(DIR):
            shutil.copy(os.path.join(DIR, f), self.tmp)
        shutil.copy(CFG_PATH, os.path.join(self.tmp, "config.json"))
        with open(os.path.join(self.tmp, "plan.json"), "w") as fh:
            json.dump(BUY, fh)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = mt5.main(list(args) + ["--dir", self.tmp, "--now", "2026-12-03T11:10:00Z"])
        return rc, out.getvalue(), err.getvalue()

    def test_size_write_then_check(self):
        rc, out, _ = self.run_cli("size", "--write")
        self.assertEqual(rc, 0)
        self.assertIn("lots 0.02", out)
        with open(os.path.join(self.tmp, "plan.json")) as fh:
            self.assertEqual(json.load(fh)["lots"], 0.02)
        rc, out, _ = self.run_cli("check")
        self.assertEqual(rc, 0, out)
        self.assertTrue(out.startswith("PASS"))
        with open(os.path.join(self.tmp, "state", "risk.json")) as fh:
            self.assertEqual(json.load(fh)["verdict"], "PASS")

    def test_check_without_lots_blocks(self):
        rc, out, _ = self.run_cli("check", "--no-write")
        self.assertEqual(rc, 1)
        self.assertIn("no lots", out)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "state")))


if __name__ == "__main__":
    unittest.main()
