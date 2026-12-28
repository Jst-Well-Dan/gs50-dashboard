"""scripts/build_hk_kline.py 离线演练（假源数据，不联网、不碰生产 data/）。

在临时目录里复刻 data/ 布局（gs50.csv + hk/kline.csv），fetch_raw 用夹具源序列替换：
覆盖尾部补洞（12-22/23/24）、内部缺口、节假日不判缺口、停牌分类、主源失败备用接管、
全失败保旧、单股失败保旧、重复运行幂等、复权重标定不冲突、口径冲突拒绝合并、
当天原始日线缓存复用、周期全量触发与 dry-run 不写文件。
"""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import build_hk_kline as bk  # noqa: E402,F401  （导入会 chdir 到仓库 data/，setUp 里切临时目录）
import fetch_hk  # noqa: E402
import pandas as pd  # noqa: E402

_ORIG_CWD = os.getcwd()


def _read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()
_DATES = ["2026-12-17", "2026-12-18", "2026-12-21", "2026-12-22",
          "2026-12-23", "2026-12-24", "2026-12-28"]


def bars(dates, closes):
    return pd.DataFrame({"date": list(dates), "close": [float(c) for c in closes],
                         "raw": [float(c) for c in closes],
                         "amount_yi": [1.0] * len(dates)})


def series_for(code, dates):
    base = {"00700": 100.0, "09988": 50.0, "01810": 30.0}[code]
    return bars(dates, [base * (1 + 0.01 * i) for i in range(len(dates))])


def write_csv(path, df):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    df.to_csv(path, index=False, encoding="utf-8-sig")


class HkKlineCase(unittest.TestCase):
    CODES = ["00700", "09988"]

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self._tmp.name, "data")
        os.makedirs(os.path.join(self.root, "hk"))
        gs = "market,hk_code\n" + "".join(f"HK,{c}\n" for c in self.CODES)
        with open(os.path.join(self.root, "gs50.csv"), "w", encoding="utf-8") as fh:
            fh.write(gs)
        os.chdir(self.root)
        self._orig_fetch_raw = bk.fetch_raw

    def tearDown(self):
        bk.fetch_raw = self._orig_fetch_raw
        os.chdir(_ORIG_CWD)
        self._tmp.cleanup()

    def seed_old(self, dates_by_code):
        frames = [bk.bars_to_pct(series_for(c, ds), c) for c, ds in dates_by_code.items()]
        old = pd.concat(frames, ignore_index=True).sort_values(["hk_code", "date"])
        write_csv("hk/kline.csv", old)
        return old

    def fake_fetch(self, mapping):
        """mapping: code → kl DataFrame，或 (kl, src, info)，或 Exception 实例（抛错）。"""
        def _fetch(code, day, bars_n):
            v = mapping[code]
            if isinstance(v, Exception):
                raise v
            if isinstance(v, tuple):
                return v
            return v, "腾讯 hkfqkline", {"primary_failed": False, "fallback_used": False}
        bk.fetch_raw = _fetch

    def read_kline(self):
        return pd.read_csv("hk/kline.csv", encoding="utf-8-sig", dtype={"hk_code": str, "date": str})

    def read_meta(self):
        with open("hk/kline.meta.json", encoding="utf-8") as fh:
            return json.load(fh)


class TestGapFill(HkKlineCase):
    def test_tail_gap_1222_to_1224_filled(self):
        self.seed_old({c: _DATES[:3] for c in self.CODES})     # 存量停在 12-21（生产缺口复刻）
        self.fake_fetch({c: series_for(c, _DATES[:6]) for c in self.CODES})
        rc = bk.main(["20261224"])
        self.assertEqual(rc, 0)
        out = self.read_kline()
        for c in self.CODES:
            got = sorted(out[out.hk_code == c].date)
            self.assertEqual(got[-3:], ["2026-12-22", "2026-12-23", "2026-12-24"], c)
        meta = self.read_meta()
        self.assertEqual(meta["summary"]["tail_gaps_before"], 6)   # 3 日 × 2 股
        self.assertEqual(meta["summary"]["tail_gaps_after"], 0)

    def test_internal_gap_filled_holiday_not_a_gap(self):
        # 存量缺 12-22（内部缺口），没有 12-25（圣诞休市）与周末那几行——后者不该算缺口
        seeded = [_DATES[0], _DATES[1], _DATES[2], _DATES[4], _DATES[5]]
        self.seed_old({c: seeded for c in self.CODES})
        self.fake_fetch({c: series_for(c, _DATES) for c in self.CODES})
        self.assertEqual(bk.main(["20261228"]), 0)
        out = self.read_kline()
        self.assertIn("2026-12-22", set(out.date))
        self.assertNotIn("2026-12-25", set(out.date))
        meta = self.read_meta()
        self.assertEqual(meta["summary"]["internal_gaps_before"], 2)
        self.assertEqual(meta["summary"]["internal_gaps_after"], 0)
        self.assertEqual(meta["summary"]["tail_gaps_after"], 0)

    def test_idempotent_rerun_same_bytes(self):
        self.seed_old({c: _DATES[:3] for c in self.CODES})
        self.fake_fetch({c: series_for(c, _DATES[:6]) for c in self.CODES})
        self.assertEqual(bk.main(["20261224"]), 0)
        first = _read_bytes("hk/kline.csv")
        self.assertEqual(bk.main(["20261224"]), 0)
        self.assertEqual(first, _read_bytes("hk/kline.csv"))

    def test_dry_run_writes_nothing(self):
        self.seed_old({c: _DATES[:3] for c in self.CODES})
        before = _read_bytes("hk/kline.csv")
        self.fake_fetch({c: series_for(c, _DATES[:6]) for c in self.CODES})
        self.assertEqual(bk.main(["20261224", "--dry-run"]), 0)
        self.assertEqual(before, _read_bytes("hk/kline.csv"))
        self.assertFalse(os.path.exists("hk/kline.meta.json"))
        self.assertFalse(os.path.exists("hk/raw_daily"))


class TestSuspensionAndFallback(HkKlineCase):
    CODES = ["00700", "09988", "01810"]

    def _run_suspension_case(self, with_evidence):
        seeded = {"00700": _DATES[:6], "01810": _DATES[:6],
                  "09988": [d for d in _DATES[:6] if d != "2026-12-22"]}  # 09988 当日无 bar
        self.seed_old(seeded)
        fetched = {"00700": series_for("00700", _DATES[:6]),
                   "01810": series_for("01810", _DATES[:6]),
                   "09988": series_for("09988", [d for d in _DATES[:6] if d != "2026-12-22"])}
        self.fake_fetch(fetched)
        if with_evidence:
            with open("hk/suspensions.json", "w", encoding="utf-8") as fh:
                json.dump({"source": "HKEX announcement (test fixture)",
                           "as_of": "2026-12-24",
                           "suspensions": {"09988": ["2026-12-22"]}}, fh)
        self.assertEqual(bk.main(["20261224"]), 0)
        return self.read_meta()

    def test_single_stock_missing_bar_is_gap_without_evidence(self):
        # 仅某股无 bar、其他股齐全、源序列跨越该日——无停牌证据就是未核实缺口，不得静默放行
        meta = self._run_suspension_case(with_evidence=False)
        self.assertEqual(meta["codes"]["09988"]["suspended_with_evidence"], [])
        self.assertEqual(meta["summary"]["internal_gaps_after"], 1)
        self.assertFalse(meta["suspension_evidence"]["present"])

    def test_suspension_with_evidence_classified(self):
        meta = self._run_suspension_case(with_evidence=True)
        self.assertIn("2026-12-22", meta["codes"]["09988"]["suspended_with_evidence"])
        self.assertEqual(meta["summary"]["internal_gaps_after"], 0)
        self.assertTrue(meta["suspension_evidence"]["present"])
        # 不伪造：09988 的 12-22 仍然没有行
        out = self.read_kline()
        self.assertNotIn("2026-12-22", set(out[out.hk_code == "09988"].date))

    def test_primary_fail_fallback_recorded(self):
        self.seed_old({c: _DATES[:3] for c in self.CODES})
        mapping = {c: series_for(c, _DATES[:6]) for c in self.CODES}
        mapping["09988"] = (series_for("09988", _DATES[:6]), "腾讯 hkfqkline",
                            {"primary_failed": True, "fallback_used": True})
        self.fake_fetch(mapping)
        self.assertEqual(bk.main(["20261224"]), 0)
        meta = self.read_meta()
        self.assertTrue(meta["codes"]["09988"]["primary_failed"])
        self.assertTrue(meta["codes"]["09988"]["fallback_used"])
        self.assertEqual(meta["summary"]["fallback_codes"], ["09988"])
        self.assertEqual(meta["summary"]["tail_gaps_after"], 0)


class TestFailureProtection(HkKlineCase):
    def test_all_fail_preserves_old_and_writes_no_meta(self):
        self.seed_old({c: _DATES[:3] for c in self.CODES})
        before = _read_bytes("hk/kline.csv")
        self.fake_fetch({c: RuntimeError("down") for c in self.CODES})
        self.assertEqual(bk.main(["20261224"]), 2)
        self.assertEqual(before, _read_bytes("hk/kline.csv"))
        self.assertFalse(os.path.exists("hk/kline.meta.json"))

    def test_one_code_fails_its_old_rows_untouched(self):
        old = self.seed_old({c: _DATES[:3] for c in self.CODES})
        self.fake_fetch({"00700": RuntimeError("down"),
                         "09988": series_for("09988", _DATES[:6])})
        self.assertEqual(bk.main(["20261224"]), 0)
        out = self.read_kline()
        mine = out[out.hk_code == "00700"].reset_index(drop=True)
        want = old[old.hk_code == "00700"].reset_index(drop=True)
        pd.testing.assert_frame_equal(
            mine, want.astype({c: str for c in ("hk_code", "date")}))


class TestCacheAndModes(HkKlineCase):
    def test_same_day_raw_cache_reused(self):
        old = self.seed_old({"00700": _DATES[:3], "09988": _DATES[:3]})
        # 预置 meta（上次全量=目标日 → 本轮增量），并给 00700 预置当天原始日线缓存
        with open("hk/kline.meta.json", "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "target_day": "20261224", "mode": "full",
                       "last_full_target_day": "20261224", "codes": {}}, fh)
        cache = series_for("00700", _DATES[:6])
        cache["src"] = "腾讯 hkfqkline"
        write_csv("hk/raw_daily/00700.csv", cache)

        def fetch(code, day, bars_n):
            if code == "00700":
                raise AssertionError("00700 应复用缓存，不应再拉接口")
            return series_for(code, _DATES[:6]), "腾讯 hkfqkline", \
                {"primary_failed": False, "fallback_used": False}
        bk.fetch_raw = fetch
        self.assertEqual(bk.main(["20261224"]), 0)
        meta = self.read_meta()
        self.assertEqual(meta["mode"], "incremental")
        self.assertTrue(meta["codes"]["00700"]["cache_used"])
        self.assertTrue(meta["codes"]["00700"]["source"].startswith("cache:"))

    def test_periodic_full_triggered_by_stale_meta(self):
        self.seed_old({c: _DATES[:3] for c in self.CODES})
        with open("hk/kline.meta.json", "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "target_day": "20261120", "mode": "incremental",
                       "last_full_target_day": "20261101", "codes": {}}, fh)
        self.fake_fetch({c: series_for(c, _DATES[:6]) for c in self.CODES})
        self.assertEqual(bk.main(["20261224"]), 0)
        meta = self.read_meta()
        self.assertEqual(meta["mode"], "full")
        self.assertEqual(meta["last_full_target_day"], "20261224")

    def test_decide_mode(self):
        self.assertEqual(bk.decide_mode(False, None, "20261224", False), "full")
        self.assertEqual(bk.decide_mode(True, None, "20261224", False), "full")
        self.assertEqual(bk.decide_mode(True, {"last_full_target_day": "20261201"},
                                        "20261224", False), "incremental")   # 23 天
        self.assertEqual(bk.decide_mode(True, {"last_full_target_day": "20261101"},
                                        "20261224", False), "full")          # 53 天
        self.assertEqual(bk.decide_mode(True, {"last_full_target_day": "20261224"},
                                        "20261224", True), "full")           # --full

    def test_fetch_hk_cache_writer_filters_future_and_marks_src(self):
        kl = series_for("00700", _DATES)
        kl.loc[len(kl)] = ["2027-01-04", 999.0, 999.0, 1.0]   # 目标日之后的一根不应进缓存
        fetch_hk.save_raw_cache("00700", kl, "腾讯 hkfqkline", end_day="20261224")
        got = pd.read_csv("hk/raw_daily/00700.csv", encoding="utf-8-sig", dtype={"date": str})
        self.assertLessEqual(got.date.max(), "2026-12-24")
        self.assertEqual(set(got.src), {"腾讯 hkfqkline"})


class TestMergeCaliber(unittest.TestCase):
    def _frame(self, code, closes):
        return bk.bars_to_pct(bars(_DATES[:len(closes)], closes), code)

    def test_adj_rescale_keeps_pct_no_conflict(self):
        # 前复权整体重标定（历史 close 减半）只改价格水平、不改日收益 → 合并后 pct 不变
        old = self._frame("00700", [100, 101, 102, 103, 104, 105])
        new = self._frame("00700", [50, 50.5, 51, 51.5, 52, 52.5, 53])
        merged, conflicts = bk.merge_frames(old, new)
        self.assertFalse(conflicts.get("00700", {}).get("rejected", False))
        got = merged.set_index("date").pct
        want = old.set_index("date").pct
        for d in want.index:
            self.assertAlmostEqual(got[d], want[d], places=6)

    def test_mass_conflict_rejects_new_rows(self):
        closes = [100.0 * (1.01 ** i) for i in range(30)]
        dates = [(dt.date(2026, 11, 2) + dt.timedelta(days=i)).isoformat()
                 for i in range(30)]
        old = bk.bars_to_pct(bars(dates, closes), "00700")
        bad = bk.bars_to_pct(bars(dates, [c * (1 + 0.05 * (i % 2)) for i, c in enumerate(closes)]), "00700")
        merged, conflicts = bk.merge_frames(old, bad)
        self.assertTrue(conflicts["00700"]["rejected"])
        pd.testing.assert_frame_equal(merged.reset_index(drop=True),
                                      old.reset_index(drop=True))

    def test_kline_tushare_removed_and_fetch_raw_uses_tencent(self):
        import unittest.mock as mock
        self.assertFalse(hasattr(fetch_hk, "kline_tushare"))
        sample = series_for("00700", _DATES)
        with mock.patch.object(fetch_hk, "kline_tencent", return_value=sample) as m_tx:
            kl, src, info = bk.fetch_raw("00700", "20261224", 80)
        m_tx.assert_called_once_with("00700")
        self.assertEqual(src, "腾讯 hkfqkline")
        self.assertEqual(kl.date.max(), "2026-12-24")
        self.assertFalse(info["primary_failed"])
        self.assertFalse(info["fallback_used"])

    def test_merge_preserves_existing_raw_when_new_is_nan(self):
        old = bk.bars_to_pct(bars(_DATES[:4], [100, 101, 102, 103]), "00700")
        new = bk.bars_to_pct(bars(_DATES[:5], [100, 101, 102, 103, 104]).drop(columns=["raw"]), "00700")
        merged, _ = bk.merge_frames(old, new)
        m = merged.set_index("date")
        self.assertAlmostEqual(float(m.loc["2026-12-18", "raw"]), 101.0)
        self.assertAlmostEqual(float(m.loc["2026-12-22", "raw"]), 103.0)
        self.assertTrue(pd.isna(m.loc["2026-12-23", "raw"]))

    def test_gap_analysis_unknown_year_not_flagged(self):
        dates = {dt.date(2030, 1, 2), dt.date(2030, 1, 7)}
        res = bk.gap_analysis({"00700": dates}, "20300107", ["00700"])
        self.assertTrue(res["00700"]["unknown"])
        self.assertEqual(res["00700"]["internal_gaps"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
