import os
import sys
import unittest
from datetime import datetime, timezone

# Ensure repo root is importable
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import hankox_executor


class TestDailyProfitAlert(unittest.TestCase):
    def setUp(self):
        self._orig_redis = hankox_executor.redis_client
        hankox_executor.redis_client = hankox_executor.MemoryRedis()
        self.env_name = ".env.atlasdemo"
        self.day1_ts = datetime(2026, 11, 29, 14, 0, 0, tzinfo=timezone.utc).timestamp()

    def tearDown(self):
        hankox_executor.redis_client = self._orig_redis

    def test_01_fires_once_on_pure_floating_profit(self):
        # Cold start at $25,000 balance/equity
        res1 = hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25000.0, projected_balance=25000.0, now_ts=self.day1_ts
        )
        self.assertFalse(res1["should_notify"])
        self.assertAlmostEqual(res1["daily_profit_target_dollars"], 275.0, places=2)

        # Below threshold (+1.0% = +$250)
        res2 = hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25000.0, projected_balance=25250.0, now_ts=self.day1_ts + 45
        )
        self.assertFalse(res2["should_notify"])

        # Reaches +1.1% (+$275)
        res3 = hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25000.0, projected_balance=25275.0, now_ts=self.day1_ts + 90
        )
        self.assertTrue(res3["should_notify"])
        self.assertTrue(res3["daily_profit_already_sent"])
        self.assertAlmostEqual(res3["utc_day_total_pnl"], 275.0, places=2)

    def test_02_fires_on_combined_realized_plus_floating(self):
        # Cold start at $25,000
        hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25000.0, projected_balance=25000.0, now_ts=self.day1_ts
        )
        # Realized +$180 today (balance $25,180) + floating +$95 (equity $25,275) -> combined +$275 (+1.1%)
        res = hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25180.0, projected_balance=25275.0, now_ts=self.day1_ts + 120
        )
        self.assertTrue(res["should_notify"])
        self.assertAlmostEqual(res["utc_day_realized_pnl"], 180.0, places=2)
        self.assertAlmostEqual(res["floating_pnl"], 95.0, places=2)
        self.assertAlmostEqual(res["utc_day_total_pnl"], 275.0, places=2)

    def test_03_does_not_refire_on_subsequent_polls_or_after_close(self):
        hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25000.0, projected_balance=25000.0, now_ts=self.day1_ts
        )
        first = hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25000.0, projected_balance=25280.0, now_ts=self.day1_ts + 45
        )
        self.assertTrue(first["should_notify"])

        # Subsequent poll while still open
        second = hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25000.0, projected_balance=25310.0, now_ts=self.day1_ts + 90
        )
        self.assertFalse(second["should_notify"])

        # Positions closed -> floating becomes 0 while realized stays +$310
        after_close = hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25310.0, projected_balance=25310.0, now_ts=self.day1_ts + 135
        )
        self.assertFalse(after_close["should_notify"])
        self.assertTrue(after_close["daily_profit_already_sent"])

    def test_04_rearms_below_half_target_and_fires_again_on_rally(self):
        hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25000.0, projected_balance=25000.0, now_ts=self.day1_ts
        )
        hit1 = hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25000.0, projected_balance=25275.0, now_ts=self.day1_ts + 45
        )
        self.assertTrue(hit1["should_notify"])

        # Pullback to +$200 (still >= half target of $137.50 -> remains armed/sent)
        mid = hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25000.0, projected_balance=25200.0, now_ts=self.day1_ts + 90
        )
        self.assertFalse(mid["should_notify"])
        self.assertTrue(mid["daily_profit_already_sent"])

        # Pullback to +$100 (< half target $137.50 -> re-arms)
        rearm = hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25000.0, projected_balance=25100.0, now_ts=self.day1_ts + 135
        )
        self.assertFalse(rearm["should_notify"])
        self.assertFalse(rearm["daily_profit_already_sent"])

        # Rally back to +$280 -> fires again
        hit2 = hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25000.0, projected_balance=25280.0, now_ts=self.day1_ts + 180
        )
        self.assertTrue(hit2["should_notify"])

    def test_05_resets_at_utc_midnight_anchoring_to_realized_balance(self):
        # Day 1 hits target and still has overnight open trade (+$100 open floating)
        hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25000.0, projected_balance=25280.0, now_ts=self.day1_ts
        )
        # Cross into Day 2 (00:05 UTC) with realized balance $25,200 and floating equity $25,350 (+$150 open)
        day2_ts = datetime(2026, 11, 30, 0, 5, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(
            hankox_executor._get_utc_daily_rollover_ts(day2_ts),
            datetime(2026, 11, 30, 0, 0, 0, tzinfo=timezone.utc).timestamp(),
        )
        day2_start = hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25200.0, projected_balance=25350.0, now_ts=day2_ts
        )
        self.assertAlmostEqual(day2_start["utc_day_baseline"], 25200.0, places=2)
        self.assertFalse(day2_start["should_notify"])

        # Overnight trade closed at +$277.20 above $25,200 (1.1% of $25,200) -> fires on Day 2
        day2_hit = hankox_executor.evaluate_daily_profit_alert(
            self.env_name, balance=25477.20, projected_balance=25477.20, now_ts=day2_ts + 60
        )
        self.assertTrue(day2_hit["should_notify"])

    def test_06_respects_starting_balance_override(self):
        # Account balance is $25,704.53, but starting_balance=25000.0 -> 1.1% target is $275.00
        hankox_executor.evaluate_daily_profit_alert(
            self.env_name,
            balance=25704.53,
            projected_balance=25704.53,
            now_ts=self.day1_ts,
            starting_balance=25000.0,
        )
        # +$275.00 above UTC open $25,704.53 -> $25,979.53
        res = hankox_executor.evaluate_daily_profit_alert(
            self.env_name,
            balance=25704.53,
            projected_balance=25979.53,
            now_ts=self.day1_ts + 45,
            starting_balance=25000.0,
        )
        self.assertTrue(res["should_notify"])
        self.assertAlmostEqual(res["daily_profit_base"], 25000.0, places=2)
        self.assertAlmostEqual(res["daily_profit_target_dollars"], 275.0, places=2)

    def test_07_does_not_fire_when_disabled(self):
        res = hankox_executor.evaluate_daily_profit_alert(
            self.env_name,
            balance=25000.0,
            projected_balance=25500.0,
            now_ts=self.day1_ts,
            daily_profit_alert_enabled=False,
        )
        self.assertFalse(res["should_notify"])
        self.assertFalse(res["daily_profit_already_sent"])


if __name__ == "__main__":
    unittest.main()
