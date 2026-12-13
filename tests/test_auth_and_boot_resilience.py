import importlib.util
import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import hankox_executor


def _make_response(status_code=200, text="", json_data=None, json_exc=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.ok = 200 <= status_code < 400
    resp.text = text
    if json_exc is not None:
        resp.json.side_effect = json_exc
    elif json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("Expecting value: line 1 column 1 (char 0)")
    return resp


class TestAuthAndBootResilience(unittest.TestCase):
    def setUp(self):
        self._clear_state()
        self.cfg = {
            "name": ".env.atlasdemo",
            "type": "tradelocker",
            "api_url": "https://demo.tradelocker.com/backend-api",
            "email": "user@example.com",
            "password": "secret",
            "server": "AtlasFunded-Demo",
            "account_id": "2554833",
            "acc_num": "10",
        }

    def tearDown(self):
        self._clear_state()

    def _clear_state(self):
        hankox_executor._TL_AUTH_CACHE.clear()
        hankox_executor._TL_RATE_LIMIT_UNTIL.clear()
        with hankox_executor._INSTRUMENT_REGISTRY_LOCK:
            hankox_executor._INSTRUMENT_REGISTRY.clear()
            hankox_executor._DEFERRED_REGISTRY_ACCOUNTS.clear()

    def test_summarize_http_error_variants(self):
        self.assertEqual(
            hankox_executor._summarize_http_error(_make_response(200, "")),
            "HTTP 200 Empty response body",
        )
        self.assertIn(
            "Cloudflare Rate Limit",
            hankox_executor._summarize_http_error(_make_response(429, "Error 1015 rate limited")),
        )
        self.assertEqual(
            hankox_executor._summarize_http_error(_make_response(502, "<!DOCTYPE html><html>Bad Gateway</html>")),
            "HTTP 502 HTML Error Page from Cloudflare/Server",
        )
        self.assertEqual(
            hankox_executor._summarize_http_error(_make_response(400, "invalid credentials")),
            "HTTP 400: invalid credentials",
        )

    @patch("hankox_executor.time.sleep")
    @patch("hankox_executor.requests.post")
    def test_authenticate_empty_body_logs_http_status_and_skips_final_sleep(self, mock_post, mock_sleep):
        mock_post.return_value = _make_response(200, "")

        with self.assertRaises(Exception) as ctx:
            hankox_executor.authenticate_tradelocker(self.cfg, force_refresh=True)

        self.assertIn("HTTP 200 Empty response body", str(ctx.exception))
        self.assertEqual(mock_post.call_count, 4)
        self.assertEqual(mock_sleep.call_count, 3)

    @patch("hankox_executor.time.sleep")
    @patch("hankox_executor.requests.get")
    @patch("hankox_executor.requests.post")
    def test_authenticate_recovers_after_empty_token_and_all_accounts_bodies(self, mock_post, mock_get, mock_sleep):
        mock_post.side_effect = [
            _make_response(200, ""),
            _make_response(200, '{"accessToken": "tok-123"}', json_data={"accessToken": "tok-123"}),
        ]
        mock_get.side_effect = [
            _make_response(200, ""),
            _make_response(
                200,
                '{"accounts": [{"id": "2554833", "accNum": 10}]}',
                json_data={"accounts": [{"id": "2554833", "accNum": 10}]},
            ),
        ]

        token, acc_id, acc_num = hankox_executor.authenticate_tradelocker(self.cfg, force_refresh=True)

        self.assertEqual((token, acc_id, acc_num), ("tok-123", "2554833", 10))
        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(mock_sleep.call_count, 2)

    @patch("hankox_executor.requests.get")
    @patch("hankox_executor.authenticate_tradelocker")
    def test_fetch_instrument_registry_non_json_raises_informative_error(self, mock_auth, mock_get):
        mock_auth.return_value = ("tok-123", "2554833", 10)
        mock_get.return_value = _make_response(200, "")

        with self.assertRaises(RuntimeError) as ctx:
            hankox_executor.fetch_instrument_registry(self.cfg)

        self.assertIn("HTTP 200 Empty response body", str(ctx.exception))

    @patch("notifications.notify_telegram")
    @patch("hankox_executor.refresh_news_calendar", return_value=[])
    @patch("hankox_executor.fetch_instrument_registry", side_effect=RuntimeError("TradeLocker down"))
    @patch("hankox_executor.get_active_configs")
    def test_check_startup_health_degraded_boot_on_registry_failure(
        self, mock_get_configs, mock_fetch_reg, mock_news, mock_notify
    ):
        mock_get_configs.return_value = [self.cfg]

        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "bot", "TELEGRAM_CHAT_ID": "chat"}):
            hankox_executor.check_startup_health()

        mock_fetch_reg.assert_called_once_with(self.cfg)
        self.assertIn(".env.atlasdemo", hankox_executor._DEFERRED_REGISTRY_ACCOUNTS)
        mock_notify.assert_called_once()
        self.assertIn("degraded mode", mock_notify.call_args[0][0])

    def test_compute_auth_backoff_seconds(self):
        expected = {0: 0, 1: 60, 2: 120, 3: 240, 4: 480, 5: 600, 10: 600}
        for failures, seconds in expected.items():
            self.assertEqual(hankox_executor._compute_auth_backoff_seconds(failures), seconds)

    def test_init_redis_redacts_credentials_on_connection_error(self):
        fake_redis = MagicMock()
        fake_client = MagicMock()
        fake_client.ping.side_effect = ConnectionError("connection refused")
        fake_redis.from_url.return_value = fake_client

        buf = io.StringIO()
        with patch.dict(os.environ, {"REDIS_URL": "redis://default:supersecretpassword@redis.example.com:6379/0"}):
            with patch.dict(sys.modules, {"redis": fake_redis}):
                with redirect_stdout(buf):
                    store = hankox_executor.init_redis()

        self.assertIsInstance(store, hankox_executor.MemoryRedis)
        output = buf.getvalue()
        self.assertNotIn("supersecretpassword", output)
        self.assertIn("redis.example.com:6379", output)

    def test_gunicorn_config_settings(self):
        conf_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "gunicorn.conf.py"))
        spec = importlib.util.spec_from_file_location("gunicorn_conf", conf_path)
        gunicorn_conf = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gunicorn_conf)

        self.assertEqual(gunicorn_conf.workers, 1)
        self.assertEqual(gunicorn_conf.worker_class, "gthread")
        self.assertEqual(gunicorn_conf.threads, 4)
        self.assertEqual(gunicorn_conf.timeout, 60)


if __name__ == "__main__":
    unittest.main()
