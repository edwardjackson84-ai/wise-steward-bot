import os
import sys
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import hankox_executor


class TestAllCurrencyNewsLockout(unittest.TestCase):
    def setUp(self):
        self._orig_env = dict(os.environ)
        with hankox_executor._news_cache_lock:
            self._orig_news_cache = {
                "events": list(hankox_executor._news_cache["events"]),
                "last_fetched": hankox_executor._news_cache["last_fetched"],
            }

        self.eur_ts = datetime(2026, 11, 30, 8, 0, 0, tzinfo=timezone.utc).timestamp()
        self.usd_ts = datetime(2026, 12, 1, 15, 0, 0, tzinfo=timezone.utc).timestamp()

        with hankox_executor._news_cache_lock:
            hankox_executor._news_cache["events"] = [
                {
                    "title": "EUR CPI Flash Estimate",
                    "country": "EUR",
                    "timestamp": self.eur_ts,
                    "date_iso": "2026-11-30T08:00:00+00:00",
                },
                {
                    "title": "USD ISM Manufacturing PMI",
                    "country": "USD",
                    "timestamp": self.usd_ts,
                    "date_iso": "2026-12-01T15:00:00+00:00",
                },
            ]
            hankox_executor._news_cache["last_fetched"] = time.time()

        os.environ.pop("NEWS_LOCKOUT_ALL_CURRENCIES", None)
        os.environ.pop("DISABLE_NEWS_LOCKOUT", None)
        os.environ.pop("NEWS_LOCKOUT_WINDOWS", None)
        os.environ["NEWS_BUFFER_MINUTES"] = "5"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._orig_env)
        with hankox_executor._news_cache_lock:
            hankox_executor._news_cache["events"] = self._orig_news_cache["events"]
            hankox_executor._news_cache["last_fetched"] = self._orig_news_cache["last_fetched"]

    def test_01_blocks_non_usd_high_impact_within_window_by_default(self):
        locked, reason = hankox_executor.is_news_lockout_active("US30", now_ts=self.eur_ts + 120)
        self.assertTrue(locked)
        self.assertIn("[EUR]", reason)
        self.assertIn("EUR CPI Flash Estimate", reason)

    def test_02_allows_outside_five_minute_window(self):
        locked_before, _ = hankox_executor.is_news_lockout_active("US30", now_ts=self.eur_ts - 360)
        locked_after, _ = hankox_executor.is_news_lockout_active("US30", now_ts=self.eur_ts + 360)
        self.assertFalse(locked_before)
        self.assertFalse(locked_after)

    def test_03_respects_all_currencies_false_override(self):
        os.environ["NEWS_LOCKOUT_ALL_CURRENCIES"] = "false"
        eur_locked, _ = hankox_executor.is_news_lockout_active("US30", now_ts=self.eur_ts + 60)
        usd_locked, usd_reason = hankox_executor.is_news_lockout_active("US30", now_ts=self.usd_ts + 60)
        self.assertFalse(eur_locked)
        self.assertTrue(usd_locked)
        self.assertIn("[USD]", usd_reason)

    def test_04_close_all_blocked_during_eur_news_window(self):
        os.environ["WEBHOOK_SECRET"] = "test-secret"
        os.environ["EXECUTOR_BASE_URL"] = "https://wise-steward.onrender.com"
        client = hankox_executor.app.test_client()

        with patch.object(
            hankox_executor,
            "is_news_lockout_active",
            return_value=(True, "Red Folder News Lockout: [EUR] EUR CPI Flash Estimate (2.0m ago, ±5m window)"),
        ), patch.object(hankox_executor, "notify_telegram") as mock_notify, patch.object(
            hankox_executor, "flatten_account"
        ) as mock_flatten, patch.object(
            hankox_executor, "get_active_configs"
        ) as mock_configs:
            resp = client.get("/close-all?token=test-secret&account=.env.atlasdemo")

        self.assertEqual(resp.status_code, 409)
        body = resp.get_json()
        self.assertEqual(body["status"], "blocked_by_news")
        self.assertIn("[EUR]", body["reason"])
        self.assertIn("&account=.env.atlasdemo&force=true", body["force_url"])
        mock_notify.assert_called_once()
        mock_flatten.assert_not_called()
        mock_configs.assert_not_called()

    def test_05_close_all_force_true_bypasses_news_block(self):
        os.environ["WEBHOOK_SECRET"] = "test-secret"
        client = hankox_executor.app.test_client()

        with patch.object(
            hankox_executor,
            "is_news_lockout_active",
            return_value=(True, "Red Folder News Lockout: [EUR] EUR CPI Flash Estimate (2.0m ago, ±5m window)"),
        ) as mock_news, patch.object(
            hankox_executor, "get_active_configs", return_value=[]
        ), patch.object(
            hankox_executor, "get_tradelocker_configs_only", return_value=[]
        ), patch.object(
            hankox_executor, "notify_telegram"
        ) as mock_notify:
            resp = client.get("/close-all?token=test-secret&force=true")

        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "success")
        mock_news.assert_not_called()
        mock_notify.assert_called_once()


if __name__ == "__main__":
    unittest.main()
