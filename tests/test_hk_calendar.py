"""scripts/hk_calendar.py 离线测试（标准库，不联网）。

重点：半日市算交易日、A/H 休市只按港股表判、假日不判缺口、未覆盖年份不误判。
"""
import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import hk_calendar as cal  # noqa: E402


class TestHkCalendar(unittest.TestCase):
    def test_half_day_is_trading_day(self):
        self.assertTrue(cal.is_trading_day("2026-12-24"))   # 圣诞前夕半日市（周四）
        self.assertTrue(cal.is_half_day("2026-12-24"))
        self.assertTrue(cal.is_trading_day("20261231"))     # 除夕半日市
        self.assertTrue(cal.is_trading_day("2026-02-16"))   # 农历新年前夕半日市

    def test_full_holidays_and_weekends(self):
        self.assertFalse(cal.is_trading_day("2026-12-25"))  # 圣诞节全日休市
        self.assertFalse(cal.is_trading_day("2026-10-19"))  # 重阳节：港股休市（不看 A 股）
        self.assertFalse(cal.is_trading_day("2026-02-17"))  # 农历年初一
        self.assertFalse(cal.is_trading_day("2026-12-26"))  # 周六
        self.assertFalse(cal.is_trading_day("2026-12-27"))  # 周日

    def test_last_trading_day_walks_back_over_holidays(self):
        self.assertEqual(cal.last_trading_day("2026-12-24"), dt.date(2026, 12, 24))
        self.assertEqual(cal.last_trading_day("2026-12-25"), dt.date(2026, 12, 24))
        self.assertEqual(cal.last_trading_day("2026-12-27"), dt.date(2026, 12, 24))
        self.assertEqual(cal.last_trading_day("2026-12-28"), dt.date(2026, 12, 28))

    def test_trading_days_range(self):
        days, complete = cal.trading_days("2026-12-21", "2026-12-28")
        self.assertTrue(complete)
        self.assertEqual([d.isoformat() for d in days],
                         ["2026-12-21", "2026-12-22", "2026-12-23",
                          "2026-12-24", "2026-12-28"])   # 25 休市、26/27 周末，均不在内

    def test_unknown_years_not_guessed(self):
        self.assertIsNone(cal.is_trading_day("2030-01-02"))
        self.assertFalse(cal.calendar_known("2030-01-02"))
        self.assertIsNone(cal.last_trading_day("2030-01-02"))
        days, complete = cal.trading_days("2026-12-24", "2027-01-04")
        self.assertFalse(complete)
        self.assertEqual([d.isoformat() for d in days], ["2026-12-24", "2026-12-28",
                                                        "2026-12-29", "2026-12-30",
                                                        "2026-12-31"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
