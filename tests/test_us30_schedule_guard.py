import os
import sys
import unittest
from datetime import datetime, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import hankox_executor


class TestUS30ScheduleGuard(unittest.TestCase):
    def setUp(self):
        self._orig_env = dict(os.environ)
        for key in (
            "ALLOWED_TRADING_DAYS_US30",
            "ALLOWED_TRADING_DAYS",
            "SESSIONS_US30",
            "SESSIONS_DJI",
            "SESSIONS_EURUSD",
        ):
            os.environ.pop(key, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._orig_env)

    def test_01_blocks_us30_and_dji_on_monday_overlap(self):
        mon_utc = datetime(2026, 11, 30, 14, 0, 0, tzinfo=timezone.utc)
        self.assertFalse(hankox_executor.is_session_active("US30", now_utc=mon_utc))
        self.assertFalse(hankox_executor.is_session_active("DJI", now_utc=mon_utc))

    def test_02_allows_tue_through_fri_during_london_ny_overlap(self):
        # 2026-12-01 (Tue) .. 2026-12-04 (Fri)
        for day in (1, 2, 3, 4):
            for hour, minute in ((13, 0), (14, 30), (15, 59)):
                dt = datetime(2026, 12, day, hour, minute, 0, tzinfo=timezone.utc)
                self.assertTrue(
                    hankox_executor.is_session_active("US30", now_utc=dt),
                    f"Expected US30 allowed at {dt.isoformat()}",
                )

    def test_03_blocks_tuesday_outside_london_ny_overlap(self):
        for hour, minute in ((3, 0), (10, 0), (12, 59), (16, 0), (19, 0)):
            dt = datetime(2026, 12, 1, hour, minute, 0, tzinfo=timezone.utc)
            self.assertFalse(
                hankox_executor.is_session_active("US30", now_utc=dt),
                f"Expected US30 blocked at {dt.isoformat()}",
            )

    def test_04_allows_non_us30_on_monday(self):
        mon_utc = datetime(2026, 11, 30, 14, 0, 0, tzinfo=timezone.utc)
        self.assertTrue(hankox_executor.is_session_active("EURUSD", now_utc=mon_utc))

    def test_05_respects_explicit_env_overrides(self):
        os.environ["ALLOWED_TRADING_DAYS_US30"] = "Mon,Tue,Wed,Thu,Fri"
        os.environ["SESSIONS_US30"] = "London,New York"
        mon_10 = datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc)
        mon_18 = datetime(2026, 11, 30, 18, 0, 0, tzinfo=timezone.utc)
        self.assertTrue(hankox_executor.is_session_active("US30", now_utc=mon_10))
        self.assertTrue(hankox_executor.is_session_active("US30", now_utc=mon_18))


if __name__ == "__main__":
    unittest.main()
