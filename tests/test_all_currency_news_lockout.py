import os
import sys
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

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
                "last_utc_date": hankox_executor._news_cache.get("last_utc_date", ""),
            }
            self._orig_ff_cache = {
                "events": list(hankox_executor._ff_news_cache["events"]),
                "last_fetched": hankox_executor._ff_news_cache["last_fetched"],
            }
            self._orig_myfxbook_cache = {
                "events": list(hankox_executor._myfxbook_news_cache["events"]),
                "last_fetched": hankox_executor._myfxbook_news_cache["last_fetched"],
                "last_utc_date": hankox_executor._myfxbook_news_cache.get("last_utc_date", ""),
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
            hankox_executor._news_cache["last_utc_date"] = ""
            hankox_executor._ff_news_cache["events"] = []
            hankox_executor._ff_news_cache["last_fetched"] = 0.0
            hankox_executor._myfxbook_news_cache["events"] = []
            hankox_executor._myfxbook_news_cache["last_fetched"] = 0.0
            hankox_executor._myfxbook_news_cache["last_utc_date"] = ""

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
            hankox_executor._news_cache["last_utc_date"] = self._orig_news_cache["last_utc_date"]
            hankox_executor._ff_news_cache["events"] = self._orig_ff_cache["events"]
            hankox_executor._ff_news_cache["last_fetched"] = self._orig_ff_cache["last_fetched"]
            hankox_executor._myfxbook_news_cache["events"] = self._orig_myfxbook_cache["events"]
            hankox_executor._myfxbook_news_cache["last_fetched"] = self._orig_myfxbook_cache["last_fetched"]
            hankox_executor._myfxbook_news_cache["last_utc_date"] = self._orig_myfxbook_cache["last_utc_date"]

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

    @staticmethod
    def _sample_myfxbook_xml():
        return """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Calendar Events</title>
    <item>
      <title>Sweden GDP MoM</title>
      <link>https://www.myfxbook.com/forex-economic-calendar/sweden/gdp-mom</link>
      <pubDate>Thu, 10 Dec 2026 07:00 GMT</pubDate>
      <description>&lt;span class="sprite sprite-common sprite-low-impact"&gt;&lt;/span&gt;</description>
    </item>
    <item>
      <title>Canada Building Permits MoM</title>
      <link>https://www.myfxbook.com/forex-economic-calendar/canada/building-permits</link>
      <pubDate>Thu, 10 Dec 2026 13:30 GMT</pubDate>
      <description>&lt;span class="sprite sprite-common sprite-medium-impact"&gt;&lt;/span&gt;</description>
    </item>
    <item>
      <title>Switzerland SNB Interest Rate Decision</title>
      <link>https://www.myfxbook.com/forex-economic-calendar/switzerland/snb-interest-rate</link>
      <pubDate>Thu, 10 Dec 2026 08:30 GMT</pubDate>
      <description>&lt;span class="sprite sprite-common sprite-high-impact"&gt;&lt;/span&gt;</description>
    </item>
    <item>
      <title>United Kingdom GDP MoM</title>
      <link>https://www.myfxbook.com/forex-economic-calendar/united-kingdom/gdp-mom</link>
      <pubDate>Fri, 11 Dec 2026 07:00 GMT</pubDate>
      <description>&lt;span class="sprite sprite-common sprite-high-impact"&gt;&lt;/span&gt;</description>
    </item>
    <item>
      <title>Euro Area CPI</title>
      <link>https://www.myfxbook.com/forex-economic-calendar/euro-area/cpi</link>
      <pubDate>Thu, 10 Dec 2026 10:00 GMT</pubDate>
      <description>&lt;span class="sprite sprite-common sprite-high-impact"&gt;&lt;/span&gt;</description>
    </item>
    <item>
      <title>United States Cleveland CPI MoM</title>
      <link>https://www.myfxbook.com/forex-economic-calendar/united-states/cleveland-cpi-mom</link>
      <pubDate>Thu, 10 Dec 2026 16:00 GMT</pubDate>
      <description>&lt;span class="sprite sprite-common sprite-high-impact"&gt;&lt;/span&gt;</description>
    </item>
  </channel>
</rss>"""

    @staticmethod
    def _mock_http_response(ok=True, status_code=200, text="", json_data=None):
        resp = MagicMock()
        resp.ok = ok
        resp.status_code = status_code
        resp.text = text
        resp.json.return_value = json_data if json_data is not None else []
        return resp

    def test_06_parse_myfxbook_rss_extracts_only_high_impact_and_maps_currencies(self):
        events = hankox_executor._parse_myfxbook_rss(self._sample_myfxbook_xml())
        self.assertEqual(len(events), 4)
        by_title = {ev["title"]: ev for ev in events}
        self.assertNotIn("Sweden GDP MoM", by_title)
        self.assertNotIn("Canada Building Permits MoM", by_title)
        self.assertEqual(by_title["Switzerland SNB Interest Rate Decision"]["country"], "CHF")
        self.assertEqual(by_title["United Kingdom GDP MoM"]["country"], "GBP")
        self.assertEqual(by_title["Euro Area CPI"]["country"], "EUR")
        cleveland = by_title["United States Cleveland CPI MoM"]
        self.assertEqual(cleveland["country"], "USD")
        self.assertEqual(cleveland["source"], "myfxbook")
        self.assertEqual(
            cleveland["timestamp"],
            datetime(2026, 12, 10, 16, 0, 0, tzinfo=timezone.utc).timestamp(),
        )

    def test_07_myfxbook_cleveland_cpi_blocks_us30_within_window(self):
        xml_text = self._sample_myfxbook_xml()

        def fake_get(url, **kwargs):
            if "myfxbook" in url:
                return self._mock_http_response(ok=True, status_code=200, text=xml_text)
            return self._mock_http_response(ok=True, status_code=200, json_data=[])

        with patch.object(hankox_executor.requests, "get", side_effect=fake_get):
            events = hankox_executor.refresh_news_calendar(force=True)

        self.assertEqual(len(events), 4)
        trade_ts = datetime(2026, 12, 10, 15, 57, 2, tzinfo=timezone.utc).timestamp()
        locked, reason = hankox_executor.is_news_lockout_active("US30", now_ts=trade_ts)
        self.assertTrue(locked)
        self.assertIn("Cleveland CPI MoM", reason)

    def test_08_forexfactory_429_does_not_break_myfxbook_lockout(self):
        xml_text = self._sample_myfxbook_xml()

        def fake_get(url, **kwargs):
            if "myfxbook" in url:
                return self._mock_http_response(ok=True, status_code=200, text=xml_text)
            return self._mock_http_response(ok=False, status_code=429, json_data=[])

        with patch.object(hankox_executor.requests, "get", side_effect=fake_get):
            events = hankox_executor.refresh_news_calendar(force=True)

        self.assertEqual(len(events), 4)
        trade_ts = datetime(2026, 12, 10, 15, 57, 2, tzinfo=timezone.utc).timestamp()
        locked, reason = hankox_executor.is_news_lockout_active("US30", now_ts=trade_ts)
        self.assertTrue(locked)
        self.assertIn("Cleveland CPI MoM", reason)

    def test_09_merges_myfxbook_and_forexfactory_events(self):
        xml_text = self._sample_myfxbook_xml()
        ff_payload = [
            {
                "title": "Non-Farm Employment Change",
                "country": "USD",
                "date": "2026-12-11T13:30:00+00:00",
                "impact": "High",
            },
            {
                "title": "Low Impact Release",
                "country": "USD",
                "date": "2026-12-11T14:00:00+00:00",
                "impact": "Low",
            },
        ]

        def fake_get(url, **kwargs):
            if "myfxbook" in url:
                return self._mock_http_response(ok=True, status_code=200, text=xml_text)
            return self._mock_http_response(ok=True, status_code=200, json_data=ff_payload)

        with patch.object(hankox_executor.requests, "get", side_effect=fake_get):
            events = hankox_executor.refresh_news_calendar(force=True)

        titles = {ev["title"] for ev in events}
        self.assertIn("United States Cleveland CPI MoM", titles)
        self.assertIn("Non-Farm Employment Change", titles)
        self.assertNotIn("Low Impact Release", titles)

        nfp_ts = datetime(2026, 12, 11, 13, 32, 0, tzinfo=timezone.utc).timestamp()
        locked, reason = hankox_executor.is_news_lockout_active("US30", now_ts=nfp_ts)
        self.assertTrue(locked)
        self.assertIn("Non-Farm Employment Change", reason)

    def test_10_utc_day_rollover_refreshes_myfxbook_cache(self):
        now_ts = datetime(2026, 12, 11, 0, 5, 0, tzinfo=timezone.utc).timestamp()
        with hankox_executor._news_cache_lock:
            hankox_executor._news_cache["events"] = [
                {
                    "title": "Yesterday Event",
                    "country": "USD",
                    "timestamp": now_ts - 3600,
                    "date_iso": "2026-12-10T23:05:00+00:00",
                }
            ]
            hankox_executor._news_cache["last_fetched"] = now_ts - 600
            hankox_executor._news_cache["last_utc_date"] = "2026-12-10"
            hankox_executor._myfxbook_news_cache["events"] = list(hankox_executor._news_cache["events"])
            hankox_executor._myfxbook_news_cache["last_fetched"] = now_ts - 600
            hankox_executor._myfxbook_news_cache["last_utc_date"] = "2026-12-10"
            hankox_executor._ff_news_cache["events"] = []
            hankox_executor._ff_news_cache["last_fetched"] = now_ts - 600

        xml_text = self._sample_myfxbook_xml()
        called_urls = []

        def fake_get(url, **kwargs):
            called_urls.append(url)
            return self._mock_http_response(ok=True, status_code=200, text=xml_text)

        with patch.object(hankox_executor.time, "time", return_value=now_ts), patch.object(
            hankox_executor.requests, "get", side_effect=fake_get
        ):
            events = hankox_executor.refresh_news_calendar(force=False)

        self.assertTrue(any("myfxbook" in u for u in called_urls))
        self.assertEqual(hankox_executor._news_cache["last_utc_date"], "2026-12-11")
        self.assertTrue(any(ev["title"] == "United Kingdom GDP MoM" for ev in events))


if __name__ == "__main__":
    unittest.main()
