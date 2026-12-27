"""scripts/build_status.py 的离线演练（标准库 unittest，不联网、不依赖 pandas）。

    python -m unittest discover -s tests -v
    python tests/test_build_status.py

场景对应任务要求：正常 / 滞后 / 失败（产物损坏）/ 缺失 / 发布产物落盘。
夹具是临时目录里手写的小产物集（家数从夹具 gs50.csv 现数，2 家 A + 1 家港股），
只验证判定逻辑，不冒充真实生产数据。
"""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import build_status  # noqa: E402

DAY = "20261223"
NOW = dt.datetime(2026, 12, 24, 17, 0, 0, tzinfo=build_status.CST)

GS50 = (
    "name_cn,name_en,gs_ticker,lists,ai_layer,ai_sector,market,a_code6,hk_code,trackable\n"
    "寒武纪,Cambricon,688256 CG,X,Semiconductors,IC Design,A,688256,,True\n"
    "北方华创,NAURA,002371 CS,X,Infrastructure,SPE,A,002371,,True\n"
    "腾讯,Tencent,00700 HK,X,Application (AI+),Gaming,HK,,00700,True\n"
)


def _w(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def make_normal(root):
    _w(root, "data/gs50.csv", GS50)
    _w(root, f"docs/data/{DAY}.json", '{"day": "%s"}\n' % DAY)
    _w(root, f"data/mkt/{DAY}.csv",
       "code,name,close,pct_chg,amount_yi\n688256,寒武纪,100.0,1.0,10\n002371,北方华创,50.0,-1.0,5\n")
    _w(root, f"data/quote/{DAY}.csv",
       "code,name,pe_ttm,mcap_yi\n688256,寒武纪,30.0,1000\n002371,北方华创,20.0,500\n")
    _w(root, "data/kline/daily.csv",
       "code,date,close\n688256,2026-12-22,99.0\n688256,2026-12-23,100.0\n"
       "002371,2026-12-22,50.5\n002371,2026-12-23,50.0\n")
    _w(root, f"data/consensus/{DAY}.csv",
       "code6,ntm_yi,date\n688256,100.0,20261223\n002371,50.0,20261223\n")
    _w(root, f"data/hk/{DAY}.csv",
       "hk_code,price,pe_ttm,hist_src,basis\n00700,400.0,15.0,腾讯 hkfqkline + 当日快照,snapshot\n")
    _w(root, "data/hk/kline.csv", "hk_code,date,pct\n00700,2026-12-23,1.2\n")
    _w(root, "data/hk_consensus/00700.json",
       '{"cons_date": "2026-12-23", "fy0_eps": 28.37, "n_brokers": 36}\n')
    _w(root, "data/em_cons.csv", "bk,board,code6,name\nBK1,半导体,688256,寒武纪\n")


def by_id(payload):
    return {s["id"]: s for s in payload["sources"]}


class TestBuildStatus(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        make_normal(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def build(self, **kw):
        return build_status.build_status(self.root, now=NOW, **kw)

    def test_normal_all_daily_success_consensus_cached(self):
        p = self.build()
        self.assertEqual(p["data_day"], DAY)
        self.assertEqual(p["data_date"], "2026-12-23")
        self.assertEqual(p["timezone"], "Asia/Shanghai")
        self.assertTrue(p["generated_at"].endswith("+08:00"))
        self.assertEqual(p["overall_status"], "success")
        s = by_id(p)
        for sid in ("tdx_mkt_package", "a_share_quote", "a_share_kline", "hk_quote", "hk_kline"):
            self.assertEqual(s[sid]["status"], "success", sid)
            self.assertEqual(s[sid]["latest_data_date"], "2026-12-23", sid)
        # 共识是慢变量：如实标 cached，不冒充当日新拉成功
        self.assertEqual(s["a_consensus"]["status"], "cached")
        self.assertEqual(s["hk_consensus"]["status"], "cached")
        # 静态基线没有数据日期字段：报 null，不编日期
        self.assertEqual(s["em_board_baseline"]["status"], "success")
        self.assertIsNone(s["em_board_baseline"]["latest_data_date"])

    def test_lagging_sources_degraded_not_impersonated(self):
        # 数据日已出页，但盘后包/快照只到前一交易日
        os.remove(os.path.join(self.root, "data", "mkt", f"{DAY}.csv"))
        _w(self.root, "data/mkt/20261222.csv", "code,name,close\n688256,寒武纪,99.0\n")
        os.remove(os.path.join(self.root, "data", "quote", f"{DAY}.csv"))
        _w(self.root, "data/quote/20261222.csv", "code,name,pe_ttm\n688256,寒武纪,30.0\n")
        p = self.build()
        s = by_id(p)
        self.assertEqual(p["overall_status"], "degraded")
        self.assertEqual(s["tdx_mkt_package"]["status"], "degraded")
        self.assertEqual(s["tdx_mkt_package"]["reason_code"], "lagging")
        # 关键断言：滞后源的日期是它自己的最新日期，不是页面/数据日
        self.assertEqual(s["tdx_mkt_package"]["latest_data_date"], "2026-12-22")
        self.assertNotEqual(s["tdx_mkt_package"]["latest_data_date"], p["data_date"])
        self.assertEqual(s["a_share_quote"]["status"], "degraded")
        self.assertEqual(s["a_share_quote"]["latest_data_date"], "2026-12-22")

    def test_corrupt_artifact_failed_sanitized(self):
        _w(self.root, f"data/mkt/{DAY}.csv", "")   # 产物存在但为空
        p = self.build()
        s = by_id(p)
        self.assertEqual(s["tdx_mkt_package"]["status"], "failed")
        self.assertEqual(s["tdx_mkt_package"]["reason_code"], "artifact_unreadable")
        self.assertEqual(p["overall_status"], "failed")
        text = json.dumps(p, ensure_ascii=False, allow_nan=False)   # 可序列化、无 NaN
        self.assertNotIn("Traceback", text)
        self.assertNotIn(self.root, text)          # 不泄漏本机绝对路径
        self.assertNotIn(".env", text)

    def test_missing_everything(self):
        with tempfile.TemporaryDirectory() as bare:
            _w(bare, "data/gs50.csv", GS50)
            p = build_status.build_status(bare, data_day=DAY, now=NOW)
            s = by_id(p)
            self.assertEqual(s["tdx_mkt_package"]["status"], "missing")
            self.assertIsNone(s["tdx_mkt_package"]["latest_data_date"])
            self.assertEqual(p["overall_status"], "failed")
            # 无任何产物、也无显式数据日 → unknown，不拿生成日冒充数据日
            p2 = build_status.build_status(bare, now=NOW)
            self.assertIsNone(p2["data_day"])
            self.assertEqual(p2["overall_status"], "unknown")

    def test_publish_artifact_written_under_docs(self):
        out = os.path.join(self.root, "docs", "status.json")
        rc = build_status.main(["--root", self.root, "--out", out])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(out))
        with open(out, encoding="utf-8") as fh:
            p = json.load(fh)
        self.assertEqual(p["schema_version"], 1)
        self.assertEqual(p["overall_status"], "success")
        ids = {s["id"] for s in p["sources"]}
        self.assertEqual(ids, {"tdx_mkt_package", "a_share_quote", "a_share_kline",
                               "a_consensus", "hk_quote", "hk_kline",
                               "hk_consensus", "em_board_baseline"})
        for s in p["sources"]:
            self.assertIn(s["status"], ("success", "degraded", "failed", "missing", "cached", "unknown"))
            self.assertTrue(s["reason_code"])
        # 原子写：不留临时文件残片
        self.assertFalse(os.path.exists(os.path.join(self.root, "docs", ".status.json.tmp")))

    def test_degraded_content_still_writes_and_validates(self):
        # 内容降级 ≠ 流水线失败：校验通过的异常状态必须能正常对外发布
        os.remove(os.path.join(self.root, "data", "mkt", f"{DAY}.csv"))
        _w(self.root, "data/mkt/20261222.csv", "code,name,close\n688256,寒武纪,99.0\n")
        out = os.path.join(self.root, "docs", "status.json")
        payload = build_status.write_status(self.root, out, now=NOW)
        self.assertEqual(payload["overall_status"], "degraded")
        self.assertTrue(os.path.exists(out))
        build_status.validate_file(out, root=self.root)
        self.assertEqual(build_status.main(["--root", self.root, "--check", out]), 0)

    def test_hk_quote_tencent_primary_is_success_and_partial_degraded(self):
        _w(self.root, f"data/hk/{DAY}.csv",
           "hk_code,price,pe_ttm,hist_src,basis\n00700,400.0,15.0,腾讯 hkfqkline,snapshot\n")
        s = by_id(self.build())["hk_quote"]
        self.assertEqual(s["status"], "success")
        self.assertEqual(s["reason_code"], "ok")
        # 仍保留真实质量告警：家数不全必须 degraded
        gs2 = GS50 + "阿里,Alibaba,9988 HK,X,App,Ecom,HK,,09988,True\n"
        _w(self.root, "data/gs50.csv", gs2)
        s2 = by_id(self.build())["hk_quote"]
        self.assertEqual(s2["status"], "degraded")
        self.assertEqual(s2["reason_code"], "partial_coverage")

    def test_hk_kline_tail_gap_judged_by_hk_calendar(self):
        # 数据日 12-23（周三，港股交易日）；日线只到 12-22 → 按应有交易日判尾部缺口
        _w(self.root, "data/hk/kline.csv",
           "hk_code,date,pct\n00700,2026-12-21,1.0\n00700,2026-12-22,1.1\n")
        s = by_id(self.build())["hk_kline"]
        self.assertEqual(s["status"], "degraded")
        self.assertEqual(s["reason_code"], "lagging")
        self.assertEqual(s["latest_data_date"], "2026-12-22")
        self.assertEqual(s["detail"]["expected_last_trading_day"], "2026-12-23")
        self.assertEqual(s["detail"]["tail_missing_codes"], ["00700"])
        self.assertEqual(s["detail"]["codes_at_expected"], 0)

    def test_hk_kline_success_when_data_day_is_hk_holiday(self):
        # A 股数据日 12-25（港股圣诞休市）：齐至上一港股交易日 12-24（半日市）即算齐
        _w(self.root, "data/hk/kline.csv",
           "hk_code,date,pct\n00700,2026-12-23,1.0\n00700,2026-12-24,0.5\n")
        p = build_status.build_status(self.root, data_day="20261225", now=NOW)
        s = by_id(p)["hk_kline"]
        self.assertEqual(s["status"], "success")
        self.assertEqual(s["latest_data_date"], "2026-12-24")
        self.assertEqual(s["detail"]["expected_last_trading_day"], "2026-12-24")
        self.assertFalse(s["detail"]["data_day_is_hk_trading_day"])
        build_status.validate_payload(p, root=self.root)   # 发布校验放行这一例外

    def test_hk_kline_internal_gap_degraded(self):
        _w(self.root, "data/hk/kline.csv",
           "hk_code,date,pct\n00700,2026-12-21,1.0\n00700,2026-12-23,1.1\n")
        s = by_id(self.build())["hk_kline"]
        self.assertEqual(s["status"], "degraded")
        self.assertEqual(s["reason_code"], "gaps_present")
        self.assertEqual(s["detail"]["internal_gaps"], 1)   # 缺 12-22 一个码日

    def test_hk_kline_calendar_unknown_not_success(self):
        _w(self.root, "data/hk/kline.csv",
           "hk_code,date,pct\n00700,2030-01-02,1.0\n")
        p = build_status.build_status(self.root, data_day="20300102", now=NOW)
        s = by_id(p)["hk_kline"]
        self.assertEqual(s["status"], "degraded")
        self.assertEqual(s["reason_code"], "calendar_unknown")
        self.assertFalse(s["detail"]["calendar_known"])

    def test_hk_kline_fallback_visible_and_still_publishes(self):
        _w(self.root, "data/hk/kline.meta.json", json.dumps({
            "version": 1, "target_day": DAY, "mode": "incremental",
            "codes": {"00700": {"source": "腾讯 hkfqkline", "primary_failed": True,
                                "fallback_used": True, "fetched_first": "2026-12-23",
                                "fetched_last": "2026-12-23"}}}))
        p = self.build()
        s = by_id(p)["hk_kline"]
        self.assertEqual(s["status"], "degraded")          # 全员备用接管 → 合法降级
        self.assertEqual(s["reason_code"], "fallback_channel")
        self.assertEqual(s["detail"]["channels"], {"tencent": 1})
        self.assertEqual(s["detail"]["primary_failed_codes"], ["00700"])
        self.assertEqual(s["detail"]["fallback_codes"], ["00700"])
        out = os.path.join(self.root, "docs", "status.json")
        build_status.write_status(self.root, out, now=NOW)  # 降级内容照常发布
        self.assertTrue(os.path.exists(out))

    def _hk_two_codes(self, with_evidence):
        gs2 = GS50 + "阿里,Alibaba,9988 HK,X,App,Ecom,HK,,09988,True\n"
        _w(self.root, "data/gs50.csv", gs2)
        _w(self.root, "data/hk/kline.csv",
           "hk_code,date,pct\n00700,2026-12-21,1.0\n00700,2026-12-22,1.0\n00700,2026-12-23,1.0\n"
           "09988,2026-12-21,1.0\n09988,2026-12-23,1.0\n")   # 09988 缺 12-22 那根
        # meta 的 fetched 区间跨越 12-22、另一股齐全——按收尾口径这**不构成**停牌证据
        _w(self.root, "data/hk/kline.meta.json", json.dumps({
            "version": 1, "target_day": DAY, "mode": "full", "codes": {
                "00700": {"source": "tushare hk_daily", "fetched_first": "2026-12-21",
                          "fetched_last": "2026-12-23"},
                "09988": {"source": "tushare hk_daily", "fetched_first": "2026-12-21",
                          "fetched_last": "2026-12-23"}}}))
        if with_evidence:
            _w(self.root, "data/hk/suspensions.json", json.dumps({
                "source": "HKEX announcement (test fixture)", "as_of": "2026-12-23",
                "suspensions": {"09988": ["2026-12-22"]}}))

    def test_hk_kline_suspended_day_not_counted_as_gap(self):
        self._hk_two_codes(with_evidence=True)   # 有可靠停牌证据 → 不算缺口
        p = self.build()
        s = by_id(p)["hk_kline"]
        self.assertEqual(s["status"], "success")
        self.assertEqual(s["detail"]["internal_gaps"], 0)
        self.assertEqual(s["detail"]["suspended_with_evidence_code_days"], 1)
        self.assertEqual(s["detail"]["suspended_or_no_trade_code_days"], 1)   # 兼容旧名同值
        self.assertTrue(s["detail"]["suspension_evidence_present"])
        self.assertEqual(s["detail"]["channels"], {"tushare": 2})
        build_status.validate_payload(p, root=self.root)

    def test_hk_kline_single_stock_missing_without_evidence_is_gap(self):
        # 同样的数据形状但无停牌证据：单股漏数按未核实缺口降级，绝不静默成功
        self._hk_two_codes(with_evidence=False)
        s = by_id(self.build())["hk_kline"]
        self.assertEqual(s["status"], "degraded")
        self.assertEqual(s["reason_code"], "gaps_present")
        self.assertEqual(s["detail"]["internal_gaps"], 1)
        self.assertEqual(s["detail"]["suspended_with_evidence_code_days"], 0)
        self.assertFalse(s["detail"]["suspension_evidence_present"])

    def test_validate_rejects_hk_success_with_gaps(self):
        p = self.build()
        hk = [s for s in p["sources"] if s["id"] == "hk_kline"][0]
        hk["detail"]["internal_gaps"] = 2
        with self.assertRaises(ValueError):
            build_status.validate_payload(p, root=self.root)

    def test_validate_rejects_mismatch_incomplete_and_sensitive(self):
        p = self.build()
        bad_day = json.loads(json.dumps(p))
        bad_day["data_day"], bad_day["data_date"] = "20261222", "2026-12-22"
        with self.assertRaises(ValueError):
            build_status.validate_payload(bad_day, root=self.root, require_latest_page=True)
        bad_src = json.loads(json.dumps(p))
        bad_src["sources"] = bad_src["sources"][:-1]
        with self.assertRaises(ValueError):
            build_status.validate_payload(bad_src, root=self.root)
        bad_secret = json.loads(json.dumps(p))
        bad_secret["sources"][0]["reason"] = "upstream 203.0.113.7 refused"
        with self.assertRaises(ValueError):
            build_status.validate_payload(bad_secret, root=self.root)
        bad_success = json.loads(json.dumps(p))
        bad_success["sources"][0]["latest_data_date"] = "2026-12-22"   # success 但日期不是数据日
        with self.assertRaises(ValueError):
            build_status.validate_payload(bad_success, root=self.root)

    def test_write_failure_removes_file_and_hook_aborts(self):
        import unittest.mock as mock
        out = os.path.join(self.root, "docs", "status.json")
        _w(self.root, "docs/status.json", "old-round")   # 上一轮旧文件在原地
        tampered = self.build()
        tampered["sources"] = tampered["sources"][:-1]   # 分源不全 → 回读校验必挂
        with mock.patch.object(build_status, "build_status", return_value=tampered):
            with self.assertRaises(ValueError):
                build_status.write_status(self.root, out, now=NOW)
        self.assertFalse(os.path.exists(out))   # 本轮坏文件被删，旧文件不冒充本轮成功
        # build_archive 挂接点：status 失败必须非零退出，而不是只警告
        import build_archive
        with mock.patch.object(build_archive, "build", lambda docs: None), \
                mock.patch.object(build_status, "write_status", side_effect=RuntimeError("boom")):
            with self.assertRaises(SystemExit):
                build_archive.main()


if __name__ == "__main__":
    unittest.main(verbosity=2)
