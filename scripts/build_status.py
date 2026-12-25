"""分数据源机器可读状态：docs/status.json（随页面一起发布，Pages 源目录 = docs/）

    python scripts/build_status.py                 # 按仓库根目录现有产物生成 docs/status.json
    python scripts/build_status.py --day 20261223  # 指定数据日（YYYYMMDD）
    python scripts/build_status.py --root DIR --out FILE   # 测试 / 演练用：根目录与输出可指到临时目录

设计口径（诚实优先，不冒充）：
  · 只读本地产物（data/ 与 docs/data/*.json），不联网、不读 .env、不调用任何上游。
    因此每个源的结论都能由已落盘的产物复核；查不出来就写 unknown，不猜成功。
  · 每个源给出自己的 latest_data_date 与判定基数数据日 data_day，不拿页面日期冒充分源成功。
  · 更新频率分开标注：日频源（盘后包/快照/日线）按交易日判新鲜；共识是慢变量，
    日常路径本来就是「周刷缓存 + 按日重算 / 仓库快照 + 3 天新鲜窗」，如实标 cached，不标 success。
  · 状态词：success（产物齐且日期=数据日）| degraded（滞后/部分缺失/退回旧产物或兜底通道）
    | failed（产物存在但不可读或为空）| missing（无可用产物）| cached（慢变量共识由缓存/快照供给且在新鲜窗内）
    | unknown（本次检查本身没能完成）。
  · reason_code / reason 是固定词表的人话版本；绝不写入异常原文、路径、密钥或上游响应。

挂接点：scripts/build_archive.py 跑完归档页后调用（日更 run_daily.py 与周刷共用这一出口）。
发布门禁：写出后立即回读校验（可解析、generated_at 带时区、data_day 与最新页面摘要日一致、
八源齐全、无敏感信息）；生成或校验失败就删掉本轮文件并让 build_archive 非零退出，
run_daily / 周刷脚本随之不提交、不发布——绝不拿上一轮旧 status.json 冒充本轮产物。
注意与内容状态区分：文件成功生成但源降级（degraded/failed/missing 是源的结论）照常发布，
那是对外要看的异常信号，不是流水线失败。
发布侧无需改自动化：服务器 deploy/run_daily.sh、run_weekly.sh 与两个 GHA workflow 都是
`git add -A docs`，新文件会随 docs/ 一起提交发布；status.json 不需要预先入库，首次跑数即生成。
  ⚠️ 本地 clone 里 data/ 日频产物不入库，所以在 clone 里生成的状态会如实显示 missing——
     那是 clone 的真相，不是生产真相；不要把 clone 里生成的样本当生产样本发布，生产机首跑会重生成。
"""

import argparse
import csv
import datetime as dt
import json
import os
import re
import sys

try:
    import hk_calendar as _hk_calendar
except Exception:  # noqa: BLE001 —— 日历模块缺失时港股日线一律按未知降级，不猜交易日
    _hk_calendar = None

CST = dt.timezone(dt.timedelta(hours=8))   # 北京时间，与 build_gs50_dashboard.py 一致
SCHEMA_VERSION = 1
HK_CONS_FRESH_DAYS = 3                      # 与 fetch_hk.consensus() 的 FRESH_DAYS 对齐（共识新鲜窗）

# 整体状态计算时的关键源：缺了它们页面结论就不成立（build_gs50_dashboard 直接依赖盘后包与快照）
CRITICAL = {"tdx_mkt_package", "a_share_quote"}
# 日频源：滞后/缺失直接把整体拖到 degraded（共识 cached 不拖，见 overall_status 的口径说明）
DAILY = {"tdx_mkt_package", "a_share_quote", "a_share_kline", "hk_quote", "hk_kline"}

_DAY_RE = re.compile(r"^(\d{8})$")
_DATE_RE = re.compile(r"^(\d{4})-?(\d{2})-?(\d{2})")

STATUSES = {"success", "degraded", "failed", "missing", "cached", "unknown"}
# 敏感信息粗筛（固定模式，只扫本文件生成的序列化文本）：token、私钥、IP、本机绝对路径
_SENSITIVE_RE = re.compile(
    r"(?i)tushare[_-]?token|tsr_[A-Za-z0-9]{8,}|sk-[A-Za-z0-9]{8,}|PRIVATE KEY"
    r"|\b(?:\d{1,3}\.){3}\d{1,3}\b|[A-Za-z]:[\\/]|/(?:Users|home)/")


def _parse_day(s):
    """YYYYMMDD / YYYY-MM-DD → datetime.date，解析不出返回 None"""
    if not s:
        return None
    m = _DATE_RE.match(str(s).strip())
    if not m:
        return None
    try:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _fmt_day(d):
    return d.strftime("%Y%m%d") if d else None


def _fmt_iso(d):
    return d.strftime("%Y-%m-%d") if d else None


def _dated_files(dirpath, suffix=".csv"):
    """目录下 YYYYMMDD<suffix> → [(day_str, date, path)] 按日期升序（文件名非法日期不算）"""
    out = []
    if not os.path.isdir(dirpath):
        return out
    for name in os.listdir(dirpath):
        m = _DAY_RE.match(os.path.splitext(name)[0]) if name.endswith(suffix) else None
        if m and _parse_day(m.group(1)):
            out.append((m.group(1), _parse_day(m.group(1)), os.path.join(dirpath, name)))
    return sorted(out)


def _read_csv(path, want_cols=()):
    """读 CSV → (rows, ok)。表头缺关键列或文件为空都算不可读，走 failed 而不是默默当缺失。"""
    try:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            if reader.fieldnames is None:
                return [], False
            cols = {c.strip() for c in reader.fieldnames if c}
            if want_cols and not set(want_cols) <= cols:
                return [], False
            rows = [r for r in reader if any((v or "").strip() for v in r.values() if v is not None)]
    except (OSError, csv.Error, UnicodeDecodeError):
        return [], False
    return rows, True


def _nonempty(v):
    try:
        return float(v) > 0
    except (TypeError, ValueError):
        return False


def _src(sid, name, cadence, artifact, status, latest, reason_code, reason, detail=None):
    return {
        "id": sid,
        "name": name,
        "refresh_cadence": cadence,
        "artifact": artifact,
        "status": status,
        "latest_data_date": _fmt_iso(latest),
        "reason_code": reason_code,
        "reason": reason,
        "detail": detail or {},
    }


# ------------------------------------------------------------------ 各源检查
def _expected_counts(root):
    """数据日对应名单家数（从 gs50.csv 现数，名单变了跟着变；读不到就 None，不硬编 41/13）"""
    path = os.path.join(root, "data", "gs50.csv")
    try:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
    except (OSError, csv.Error):
        return None, None, [], []
    a_codes = [(r.get("a_code6") or "").strip() for r in rows if r.get("market") == "A"]
    a_codes = [c for c in a_codes if c]
    hk_codes = [(r.get("hk_code") or "").strip() for r in rows if r.get("market") == "HK"]
    hk_codes = [c for c in hk_codes if c]
    return (len(a_codes) or None), (len(hk_codes) or None), a_codes, hk_codes


def check_tdx(root, data_day):
    files = _dated_files(os.path.join(root, "data", "mkt"))
    rel = "data/mkt/YYYYMMDD.csv"
    if not files:
        return _src("tdx_mkt_package", "通达信盘后包（A 股全市场截面）", "daily_trading_day", rel,
                    "missing", None, "artifact_missing", "没有找到任何盘后包产物。")
    day_str, day_date, path = files[-1]
    rows, ok = _read_csv(path, want_cols=("code", "close"))
    if not ok or not rows:
        return _src("tdx_mkt_package", "通达信盘后包（A 股全市场截面）", "daily_trading_day", rel,
                    "failed", day_date, "artifact_unreadable", "最新盘后包产物存在但不可读或为空。",
                    {"file": f"data/mkt/{day_str}.csv", "rows": len(rows)})
    detail = {"file": f"data/mkt/{day_str}.csv", "rows": len(rows)}
    if data_day and day_date == data_day:
        return _src("tdx_mkt_package", "通达信盘后包（A 股全市场截面）", "daily_trading_day", rel,
                    "success", day_date, "ok", "数据日盘后包已落盘。", detail)
    if data_day and day_date < data_day:
        return _src("tdx_mkt_package", "通达信盘后包（A 股全市场截面）", "daily_trading_day", rel,
                    "degraded", day_date, "lagging", "最新盘后包早于数据日，页面用的是更早的交易日截面。", detail)
    return _src("tdx_mkt_package", "通达信盘后包（A 股全市场截面）", "daily_trading_day", rel,
                "success", day_date, "ok", "最新盘后包已落盘（无数据日基数，只报日期）。", detail)


def check_a_quote(root, data_day):
    files = _dated_files(os.path.join(root, "data", "quote"))
    rel = "data/quote/YYYYMMDD.csv"
    base = {"channels": ["tencent_qt", "tushare_daily_basic"],
            "provenance": "产物未记录通道（腾讯当日快照 / tushare daily_basic 历史回补），无法从产物区分"}
    if not files:
        return _src("a_share_quote", "A 股快照（市值/PE_TTM/换手）", "daily_trading_day", rel,
                    "missing", None, "artifact_missing", "没有找到任何 A 股快照产物。", base)
    # 与建页逻辑一致：取 ≤ 数据日 的最新一份；一份都没有才退回最早一份（页面会标注回溯）
    chosen = None
    if data_day:
        le = [f for f in files if f[1] <= data_day]
        chosen = le[-1] if le else files[0]
    else:
        chosen = files[-1]
    day_str, day_date, path = chosen
    rows, ok = _read_csv(path, want_cols=("code", "pe_ttm"))
    detail = {**base, "file": f"data/quote/{day_str}.csv", "rows": len(rows)}
    if not ok or not rows:
        return _src("a_share_quote", "A 股快照（市值/PE_TTM/换手）", "daily_trading_day", rel,
                    "failed", day_date, "artifact_unreadable", "最新 A 股快照产物存在但不可读或为空。", detail)
    if data_day and day_date == data_day:
        return _src("a_share_quote", "A 股快照（市值/PE_TTM/换手）", "daily_trading_day", rel,
                    "success", day_date, "ok", "数据日快照已落盘。", detail)
    if data_day and day_date < data_day:
        return _src("a_share_quote", "A 股快照（市值/PE_TTM/换手）", "daily_trading_day", rel,
                    "degraded", day_date, "lagging", "数据日没有快照，建页退回了更早一份快照。", detail)
    return _src("a_share_quote", "A 股快照（市值/PE_TTM/换手）", "daily_trading_day", rel,
                "degraded", day_date, "retro_future_snapshot",
                "数据日之前没有快照，建页用的是之后日期的快照（页面标注为回溯页）。", detail)


def _long_table_latest(path, code_col, date_col, codes, data_day):
    """长表日线：返回 ({code: 最新日期}, ok)。日期统一成 date 对象，只看 ≤ 数据日的部分（与建页时点切开一致）。"""
    per_code, ok = {}, True
    try:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            if reader.fieldnames is None or code_col not in reader.fieldnames or date_col not in reader.fieldnames:
                return {}, False
            for r in reader:
                code = (r.get(code_col) or "").strip()
                if not code or (codes and code not in codes):
                    continue
                d = _parse_day(r.get(date_col))
                if d and (data_day is None or d <= data_day) and d > per_code.get(code, dt.date.min):
                    per_code[code] = d
    except (OSError, csv.Error, UnicodeDecodeError):
        return {}, False
    return per_code, ok


def check_a_kline(root, data_day, a_codes, a_expected):
    rel = "data/kline/daily.csv"
    path = os.path.join(root, "data", "kline", "daily.csv")
    name = "A 股前复权日线（腾讯）"
    if not os.path.exists(path):
        return _src("a_share_kline", name, "daily_trading_day", rel,
                    "missing", None, "artifact_missing", "没有找到日线长表产物。")
    codes = set(a_codes) if a_codes else None
    per_code, ok = _long_table_latest(path, "code", "date", codes, data_day)
    if not ok or not per_code:
        return _src("a_share_kline", name, "daily_trading_day", rel,
                    "failed", None, "artifact_unreadable", "日线长表存在但不可读或没有有效日期。")
    latest = max(per_code.values())
    n_at = sum(1 for d in per_code.values() if d == latest)
    detail = {"codes": len(per_code), "codes_at_latest": n_at, "expected_codes": a_expected}
    lagging = [c for c, d in per_code.items() if d < latest]
    if data_day and latest < data_day:
        return _src("a_share_kline", name, "daily_trading_day", rel,
                    "degraded", latest, "lagging", "日线最新日期早于数据日。", detail)
    if lagging or (a_expected and len(per_code) < a_expected):
        return _src("a_share_kline", name, "daily_trading_day", rel,
                    "degraded", latest, "partial_codes",
                    "日线覆盖不齐：部分名单股的日线停在更早日期。", {**detail, "lagging_codes": len(lagging)})
    return _src("a_share_kline", name, "daily_trading_day", rel,
                "success", latest, "ok", "名单股日线齐至最新日期。", detail)


def check_a_consensus(root, data_day, a_expected):
    files = _dated_files(os.path.join(root, "data", "consensus"))
    rel = "data/consensus/YYYYMMDD.csv"
    name = "A 股卖方共识 PE_NTM（tushare report_rc）"
    cadence = "weekly_refresh_cache_recompute"
    if not files:
        return _src("a_consensus", name, cadence, rel,
                    "missing", None, "artifact_missing", "没有找到 A 股共识产物，页面 PE_NTM 会缺失。")
    chosen = None
    if data_day:
        le = [f for f in files if f[1] <= data_day]
        chosen = le[-1] if le else None
    else:
        chosen = files[-1]
    if chosen is None:
        latest = files[-1][1]
        return _src("a_consensus", name, cadence, rel,
                    "missing", latest, "artifact_missing", "数据日之前没有共识产物。")
    day_str, day_date, path = chosen
    rows, ok = _read_csv(path, want_cols=("code6", "ntm_yi"))
    covered = sum(1 for r in rows if _nonempty(r.get("ntm_yi")))
    detail = {"file": f"data/consensus/{day_str}.csv", "rows": len(rows), "covered": covered,
              "expected": a_expected, "served_from": ".cache/consensus（周刷缓存按日重算）"}
    if not ok or not rows:
        return _src("a_consensus", name, cadence, rel,
                    "failed", day_date, "artifact_unreadable", "最新共识产物存在但不可读或为空。", detail)
    if a_expected and covered < a_expected:
        return _src("a_consensus", name, cadence, rel,
                    "degraded", day_date, "partial_coverage",
                    "共识覆盖不齐，缺失的家页面退回 PE_TTM。", detail)
    if data_day and day_date == data_day:
        return _src("a_consensus", name, cadence, rel,
                    "cached", day_date, "cache_fresh",
                    "共识按数据日由周刷缓存重算并齐至最新日期；底层研报为周刷缓存，不是当日新拉。", detail)
    return _src("a_consensus", name, cadence, rel,
                "degraded", day_date, "lagging", "用的是更早日期的共识重算产物。", detail)


def check_hk_quote(root, data_day, hk_expected):
    files = _dated_files(os.path.join(root, "data", "hk"))
    rel = "data/hk/YYYYMMDD.csv"
    name, cadence = "港股快照+日线派生（腾讯快照 / tushare hk_daily 主源）", "daily_trading_day"
    exact = [f for f in files if data_day and f[1] == data_day]
    if not exact:
        latest = files[-1][1] if files else None
        return _src("hk_quote", name, cadence, rel,
                    "missing", latest, "artifact_missing",
                    "数据日没有港股产物（建页只认当天那份，不拿旧快照冒充）；港股休市时也会是这个状态。")
    day_str, day_date, path = exact[-1]
    rows, ok = _read_csv(path, want_cols=("hk_code", "price"))
    hist_src = sorted({(r.get("hist_src") or "").strip() for r in rows if (r.get("hist_src") or "").strip()})
    basis = sorted({(r.get("basis") or "").strip() for r in rows if (r.get("basis") or "").strip()})
    detail = {"file": f"data/hk/{day_str}.csv", "rows": len(rows), "expected": hk_expected,
              "hist_src": hist_src, "basis": basis,
              "hk_calendar_known": bool(_hk_calendar and _hk_calendar.calendar_known(data_day)),
              "hk_trading_day": (_hk_calendar.is_trading_day(data_day)
                                 if _hk_calendar else None),
              "hk_half_day": (bool(_hk_calendar and _hk_calendar.is_half_day(data_day)))}
    if not ok or not rows:
        return _src("hk_quote", name, cadence, rel,
                    "failed", day_date, "artifact_unreadable", "港股当日产物存在但不可读或为空。", detail)
    if basis and any(b in ("approx", "chain") for b in basis):
        return _src("hk_quote", name, cadence, rel,
                    "degraded", day_date, "approx_basis", "当日港股产物含近似回补行（非当日真实快照）。", detail)
    if hist_src and all(s.startswith("腾讯") for s in hist_src):
        return _src("hk_quote", name, cadence, rel,
                    "degraded", day_date, "fallback_channel", "日线主源未供数，退回腾讯兜底通道。", detail)
    if hk_expected and len(rows) < hk_expected:
        return _src("hk_quote", name, cadence, rel,
                    "degraded", day_date, "partial_coverage", "港股当日产物家数不齐。", detail)
    return _src("hk_quote", name, cadence, rel,
                "success", day_date, "ok", "数据日港股产物已落盘且家数齐。", detail)


def _long_table_dates(path, code_col, date_col, codes, data_day):
    """长表 → ({code: set[date]}, ok)，只收 ≤ data_day 的日期（与 _long_table_latest 同口径）。"""
    per_code = {}
    try:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            if reader.fieldnames is None or code_col not in reader.fieldnames or date_col not in reader.fieldnames:
                return {}, False
            for r in reader:
                code = (r.get(code_col) or "").strip()
                if not code or (codes and code not in codes):
                    continue
                d = _parse_day(r.get(date_col))
                if d and (data_day is None or d <= data_day):
                    per_code.setdefault(code, set()).add(d)
    except (OSError, csv.Error, UnicodeDecodeError):
        return {}, False
    return per_code, True


def _read_hk_meta(root):
    """build_hk_kline 写出的源通道 sidecar（data/hk/kline.meta.json）。
    只用来透出主源失败/备用接管/缓存复用，日期与覆盖一律以 kline.csv 本身为准。"""
    try:
        with open(os.path.join(root, "data", "hk", "kline.meta.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) and isinstance(meta.get("codes"), dict) else None


def check_hk_kline(root, data_day, hk_expected, hk_codes=None):
    rel = "data/hk/kline.csv"
    path = os.path.join(root, "data", "hk", "kline.csv")
    name, cadence = "港股日线收益长表（tushare hk_daily 主 / 腾讯兜底）", "daily_trading_day"
    if not os.path.exists(path):
        return _src("hk_kline", name, cadence, rel,
                    "missing", None, "artifact_missing", "没有找到港股日线长表产物，归档页港股中位无源。")
    expected_codes = list(hk_codes or [])
    dates_by, ok = _long_table_dates(path, "hk_code", "date",
                                     set(expected_codes) if expected_codes else None, data_day)
    if not ok or not dates_by:
        return _src("hk_kline", name, cadence, rel,
                    "failed", None, "artifact_unreadable", "港股日线长表存在但不可读或没有有效日期。")
    per_code_latest = {c: max(ds) for c, ds in dates_by.items()}
    latest = max(per_code_latest.values())
    if not expected_codes:
        expected_codes = sorted(dates_by)
    n_exp = len(expected_codes)
    exp_last = (_hk_calendar.last_trading_day(data_day)
                if _hk_calendar and data_day else None)
    calendar_known = bool(exp_last) or bool(
        _hk_calendar and data_day and _hk_calendar.calendar_known(data_day))
    # 源通道透出靠 meta sidecar；停牌判定只认可靠证据文件（data/hk/suspensions.json，
    # HKEX 停牌公告记录），与 build_hk_kline 共用 hk_calendar.load_suspension_evidence。
    # 仅凭「某股无 bar、其他股齐全」或源序列跨越该日**不能**认定停牌：无证据的缺 bar
    # 一律按未核实缺口计数并降级，绝不静默放行（meta 的 fetched 区间只作信息，不作证据）。
    meta = _read_hk_meta(root)
    meta_codes = meta["codes"] if meta else {}
    susp_evidence, susp_info = ({}, {"present": False, "code_days": 0})
    if _hk_calendar is not None:
        susp_evidence, susp_info = _hk_calendar.load_suspension_evidence(
            os.path.join(root, "data", "hk", "suspensions.json"))

    def _suspended(code, day):
        return day in susp_evidence.get(code, ())

    internal_gaps, suspended_days, unknown_spans = 0, 0, False
    if _hk_calendar:
        for c in expected_codes:
            have = dates_by.get(c, set())
            if not have:
                continue
            days, complete = _hk_calendar.trading_days(min(have), max(have))
            unknown_spans = unknown_spans or not complete
            for day in days:
                if day not in have:
                    if _suspended(c, day):
                        suspended_days += 1
                    else:
                        internal_gaps += 1
    else:
        unknown_spans = True
    tail_missing, codes_at_exp = [], 0
    if exp_last:
        for c in expected_codes:
            if exp_last in dates_by.get(c, set()):
                codes_at_exp += 1
            elif _suspended(c, exp_last):
                suspended_days += 1
            else:
                tail_missing.append(c)
    channels, primary_failed, fallback = {}, [], []
    for c in expected_codes:
        v = meta_codes.get(c)
        if not isinstance(v, dict):
            channels["unknown"] = channels.get("unknown", 0) + 1
            continue
        src = str(v.get("source") or "unknown")
        key = src.split(":")[-1]
        key = ("tushare" if key.startswith("tushare") else
               "tencent" if key.startswith("腾讯") else "unknown")
        channels[key] = channels.get(key, 0) + 1
        if v.get("primary_failed"):
            primary_failed.append(c)
        if v.get("fallback_used"):
            fallback.append(c)
    detail = {"codes": len(dates_by), "expected": hk_expected,
              "codes_at_latest": sum(1 for d in per_code_latest.values() if d == latest),
              "codes_at_expected": codes_at_exp, "expected_codes": n_exp,
              "expected_last_trading_day": _fmt_iso(exp_last),
              "data_day_is_hk_trading_day": (exp_last == data_day) if exp_last else None,
              "calendar_known": calendar_known, "unknown_calendar_spans": unknown_spans,
              "internal_gaps": internal_gaps, "tail_missing_codes": tail_missing,
              "suspended_with_evidence_code_days": suspended_days,
              "suspended_or_no_trade_code_days": suspended_days,   # 兼容旧名，同值（现仅含证据停牌）
              "suspension_evidence_present": bool(susp_info.get("present")),
              "suspension_evidence_code_days": int(susp_info.get("code_days") or 0),
              "channels": channels, "primary_failed_codes": primary_failed,
              "fallback_codes": fallback}
    if meta:
        detail["meta_target_day"] = str(meta.get("target_day") or "") or None
        detail["meta_mode"] = str(meta.get("mode") or "") or None
    if not calendar_known or unknown_spans:
        return _src("hk_kline", name, cadence, rel,
                    "degraded", latest, "calendar_unknown",
                    "港交所日历未覆盖该区间年份，无法按应有交易日判定港股日线缺口（不猜）。", detail)
    if internal_gaps:
        return _src("hk_kline", name, cadence, rel,
                    "degraded", latest, "gaps_present",
                    f"港股日线存在 {internal_gaps} 个历史内部缺口（码日，按港交所日历核）。", detail)
    if tail_missing:
        code = "lagging" if latest < exp_last else "partial_codes"
        reason = ("港股日线尾部缺口：未齐至应有交易日。" if code == "lagging"
                  else "港股日线覆盖不齐：部分名单股缺应有交易日那根。")
        return _src("hk_kline", name, cadence, rel, "degraded", latest, code, reason, detail)
    if fallback and len(fallback) >= n_exp:
        return _src("hk_kline", name, cadence, rel,
                    "degraded", latest, "fallback_channel",
                    "主源整轮未供数，全部名单股由备用通道接管（数据齐全，主源状态见 channels）。", detail)
    return _src("hk_kline", name, cadence, rel,
                "success", latest, "ok",
                "港股日线齐至应有交易日（半日市计交易日，按港交所日历核；通道明细见 channels）。", detail)


def check_hk_consensus(root, data_day, hk_expected):
    rel = "data/hk_consensus/*.json"
    name, cadence = "港股共识（Yahoo，经 GHA 日刷仓库快照）", "daily_snapshot_slow_variable"
    dirs = [os.path.join(root, "data", "hk_consensus")]
    cache_dir = os.path.join(root, ".cache", "hk_consensus")
    if os.path.isdir(cache_dir):
        dirs.insert(0, cache_dir)   # 与 fetch_hk 三级回退一致：缓存优先，再看仓库快照，取每家更新的一份
    newest = {}
    for d in dirs:
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            if not fn.endswith(".json"):
                continue
            code = fn[:-5]
            try:
                with open(os.path.join(d, fn), encoding="utf-8") as fh:
                    obj = json.load(fh)
            except (OSError, ValueError):
                continue
            cd = _parse_day(obj.get("cons_date")) if isinstance(obj, dict) else None
            if cd and (code not in newest or cd > newest[code]):
                newest[code] = cd
    base = {"served_from": "data/hk_consensus 仓库快照（.cache/hk_consensus 有则优先取更新的）",
            "fresh_days": HK_CONS_FRESH_DAYS}
    if not newest:
        return _src("hk_consensus", name, cadence, rel,
                    "missing", None, "artifact_missing", "没有找到任何港股共识快照，页面港股 PE_NTM 不可用。", base)
    latest = max(newest.values())
    oldest = min(newest.values())
    fresh = sum(1 for d in newest.values() if data_day and 0 <= (data_day - d).days <= HK_CONS_FRESH_DAYS)
    detail = {**base, "files": len(newest), "expected": hk_expected,
              "oldest_cons_date": _fmt_iso(oldest), "fresh_within_window": fresh}
    if hk_expected and len(newest) < hk_expected:
        return _src("hk_consensus", name, cadence, rel,
                    "degraded", latest, "partial_coverage", "港股共识快照家数不齐。", detail)
    if data_day and (data_day - oldest).days > HK_CONS_FRESH_DAYS:
        return _src("hk_consensus", name, cadence, rel,
                    "degraded", latest, "stale_snapshot", "最旧的港股共识快照已超出 3 天新鲜窗。", detail)
    return _src("hk_consensus", name, cadence, rel,
                "cached", latest, "cache_fresh",
                "港股共识在 3 天新鲜窗内，由缓存/仓库快照供给（日更路径不联网拉 Yahoo）。", detail)


def check_em_baseline(root):
    rel = "data/em_cons.csv"
    name, cadence = "东财概念板块成分基线（静态）", "static_manual_refresh"
    path = os.path.join(root, "data", "em_cons.csv")
    if not os.path.exists(path):
        return _src("em_board_baseline", name, cadence, rel,
                    "missing", None, "artifact_missing", "没有找到板块成分基线产物。")
    rows, ok = _read_csv(path, want_cols=("code6", "board"))
    if not ok or not rows:
        return _src("em_board_baseline", name, cadence, rel,
                    "failed", None, "artifact_unreadable", "板块成分基线存在但不可读或为空。")
    boards = len({(r.get("board") or "").strip() for r in rows if (r.get("board") or "").strip()})
    return _src("em_board_baseline", name, cadence, rel,
                "success", None, "ok",
                "静态基线产物完整；该基线没有数据日期字段，不编日期（板块调整需手动重抓）。",
                {"rows": len(rows), "boards": boards or None})


CHECKS = [
    ("tdx_mkt_package", lambda root, dd, ctx: check_tdx(root, dd)),
    ("a_share_quote", lambda root, dd, ctx: check_a_quote(root, dd)),
    ("a_share_kline", lambda root, dd, ctx: check_a_kline(root, dd, ctx[2], ctx[0])),
    ("a_consensus", lambda root, dd, ctx: check_a_consensus(root, dd, ctx[0])),
    ("hk_quote", lambda root, dd, ctx: check_hk_quote(root, dd, ctx[1])),
    ("hk_kline", lambda root, dd, ctx: check_hk_kline(root, dd, ctx[1], ctx[3] if len(ctx) > 3 else [])),
    ("hk_consensus", lambda root, dd, ctx: check_hk_consensus(root, dd, ctx[1])),
    ("em_board_baseline", lambda root, dd, ctx: check_em_baseline(root)),
]


def _resolve_data_day(root, data_day):
    """数据日基数：显式指定 > docs/data 最新摘要 > 最新盘后包。都没有则 None（不拿生成日冒充）。"""
    if data_day:
        d = _parse_day(data_day)
        if d is None:
            raise ValueError("data_day 格式不对，应为 YYYYMMDD")
        return d
    summaries = _dated_files(os.path.join(root, "docs", "data"), suffix=".json")
    if summaries:
        return summaries[-1][1]
    mkt = _dated_files(os.path.join(root, "data", "mkt"))
    if mkt:
        return mkt[-1][1]
    return None


def overall_status(sources, data_day):
    """failed（关键源缺失/失败）> unknown（关键源查不出来或无数据日）> degraded（有源滞后/缺失/不达标）> success。
    共识的 cached 是正常供给方式（周刷缓存重算 / 3 天新鲜窗快照），不拖低整体；但共识缺失或过期照常算 degraded。"""
    by_id = {s["id"]: s for s in sources}
    if data_day is None:
        return "unknown", "没有可依据的数据日产物，无法判定各源新鲜度。"
    if any(by_id.get(k, {}).get("status") in ("missing", "failed") for k in CRITICAL):
        bad = "、".join(f"{k}={by_id[k]['status']}" for k in sorted(CRITICAL)
                        if by_id.get(k, {}).get("status") in ("missing", "failed"))
        return "failed", f"关键源不可用：{bad}。"
    if any(by_id.get(k, {}).get("status") == "unknown" for k in CRITICAL):
        return "unknown", "关键源本次没能完成检查。"
    bad = [s for s in sources if s["status"] in ("degraded", "missing", "failed")]
    if bad:
        return "degraded", "部分源滞后、缺失或不可用：" + "、".join(f"{s['id']}={s['status']}" for s in bad) + "。"
    return "success", "关键与日频源齐至数据日；共识由缓存/快照供给（见各源 cached 明细）。"


def build_status(root, data_day=None, now=None):
    """root = 仓库根目录（含 data/ 与 docs/）。now 可注入（测试用），默认当前北京时间。"""
    root = os.path.abspath(root)
    dd = _resolve_data_day(root, data_day)
    ctx = _expected_counts(root)
    sources = []
    for sid, fn in CHECKS:
        try:
            sources.append(fn(root, dd, ctx))
        except Exception:  # noqa: BLE001 —— 单源检查意外不拖垮整份状态；原因只记固定词，不带异常原文
            sources.append(_src(sid, sid, "unknown", "", "unknown", None,
                                "check_failed", "该源本次检查未完成（产物存在性/可读性无法确认）。"))
    status, reason = overall_status(sources, dd)
    gen = now or dt.datetime.now(CST)
    if gen.tzinfo is None:
        gen = gen.replace(tzinfo=CST)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": gen.astimezone(CST).isoformat(timespec="seconds"),
        "timezone": "Asia/Shanghai",
        "data_day": _fmt_day(dd),
        "data_date": _fmt_iso(dd),
        "overall_status": status,
        "overall_reason": reason,
        "sources": sources,
        "notes": [
            "各源结论来自本地已落盘产物（data/、docs/data/*.json），不联网复核上游；产物没有的日期不编造。",
            "页面日期不冒充分源成功：每源单独给出 latest_data_date，滞后/缺失如实标 degraded/missing。",
            "共识为慢变量：A 股走周刷缓存按日重算、港股走 3 天新鲜窗的仓库快照，供给方式即 cached。",
            "本地 clone 不含 data/ 日频产物，在 clone 里生成会显示 missing；生产机带全量 data/ 首跑后即为真实状态。",
            "港股日线按港交所日历核应有交易日（半日市算交易日，A/H 休市分开）；日历未覆盖年份标 calendar_unknown 降级，不猜缺口。hk_kline.detail.channels/primary_failed_codes/fallback_codes 透出来源通道（数据齐全时 success 也在 detail 里可见备用接管）。停牌只认 suspensions.json 证据文件（HKEX 公告记录），无证据的缺 bar 按未核实缺口降级，不凭单股无 bar 推定停牌。",
        ],
    }


def validate_payload(payload, root=None, require_latest_page=False):
    """发布前校验（结构/日期/完整性/敏感信息）。通过返回 payload，不通过抛 ValueError（固定人话，不带原文）。

    require_latest_page=True 时还要求 data_day 与 root 下 docs/data 最新摘要日一致——
    发布路径都用默认数据日生成，所以这一条恒应成立；显式 --day 演练构建不走这一条。"""
    def fail(msg):
        raise ValueError(msg)
    if not isinstance(payload, dict):
        fail("status.json 不是 JSON 对象")
    if payload.get("schema_version") != SCHEMA_VERSION:
        fail("status.json schema_version 不匹配")
    try:
        gen = dt.datetime.fromisoformat(str(payload.get("generated_at") or ""))
    except ValueError:
        fail("status.json generated_at 不可解析")
    if gen.tzinfo is None or gen.utcoffset() != dt.timedelta(hours=8) or payload.get("timezone") != "Asia/Shanghai":
        fail("status.json generated_at 缺少 Asia/Shanghai 时区")
    dd = _parse_day(payload.get("data_day")) if payload.get("data_day") else None
    if (payload.get("data_day") is None) != (payload.get("data_date") is None):
        fail("status.json data_day 与 data_date 不一致")
    if dd is not None and payload.get("data_date") != _fmt_iso(dd):
        fail("status.json data_day 与 data_date 不一致")
    if require_latest_page and root:
        latest = _resolve_data_day(os.path.abspath(root), None)
        if _fmt_day(latest) != payload.get("data_day"):
            fail("status.json data_day 与最新页面摘要日不一致")
    sources = payload.get("sources")
    expected = [sid for sid, _ in CHECKS]
    if not isinstance(sources, list) or [s.get("id") for s in sources if isinstance(s, dict)] != expected:
        fail("status.json 分源列表不完整")
    for s in sources:
        if s.get("status") not in STATUSES:
            fail(f"status.json 源 {s.get('id')} 状态词不在词表内")
        if not (s.get("reason_code") or "").strip():
            fail(f"status.json 源 {s.get('id')} 缺 reason_code")
        latest = s.get("latest_data_date")
        if latest is not None and _parse_day(latest) is None:
            fail(f"status.json 源 {s.get('id')} latest_data_date 不可解析")
        if s["status"] == "success" and s["id"] in DAILY and _fmt_iso(dd) != latest:
            # 港股日线例外：数据日是港股休市日（A 开 H 休）时，齐至上一港股交易日即成功；
            # 日历未知年份不许标 success（校验时按同一本港交所日历复核，不信自报）
            if not (s["id"] == "hk_kline" and _hk_calendar is not None and dd is not None
                    and _hk_calendar.last_trading_day(dd) is not None
                    and _fmt_iso(_hk_calendar.last_trading_day(dd)) == latest):
                fail(f"status.json 源 {s['id']} 标 success 但日期不是数据日")
        if s["id"] == "hk_kline" and s["status"] == "success":
            det = s.get("detail") if isinstance(s.get("detail"), dict) else {}
            if det.get("internal_gaps") or det.get("tail_missing_codes"):
                fail("status.json 源 hk_kline 标 success 但 detail 显示仍有缺口")
    if payload.get("overall_status") not in STATUSES - {"cached"}:
        fail("status.json overall_status 不在词表内")
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    if _SENSITIVE_RE.search(text):
        fail("status.json 含敏感信息形态文本（token/私钥/IP/本机路径）")
    return payload


def validate_file(path, root=None, require_latest_page=True):
    """回读落盘文件并校验（发布方在提交前可单独调用）。读不到/解析不了都抛 ValueError。"""
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        raise ValueError("status.json 不存在或不可解析")
    return validate_payload(payload, root=root, require_latest_page=require_latest_page)


def write_status(root, out_path, data_day=None, now=None):
    """生成 → 原子写出 → 回读校验。校验不过删掉本轮文件并抛错（发布门禁靠这一抛错阻断，
    绝不让上一轮旧文件留在原地冒充本轮产物）。返回校验通过的 payload。"""
    payload = build_status(root, data_day=data_day, now=now)
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    tmp = os.path.join(out_dir, ".status.json.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, out_path)
    try:
        validate_file(out_path, root=root, require_latest_page=data_day is None)
    except ValueError:
        try:
            os.remove(out_path)
        except OSError:
            pass
        raise
    return payload


def main(argv=None):
    ap = argparse.ArgumentParser(description="生成 docs/status.json（分数据源状态，不联网）")
    ap.add_argument("--root", default=None, help="仓库根目录（默认脚本所在仓库根）")
    ap.add_argument("--day", default=None, help="数据日 YYYYMMDD（默认取 docs/data 最新摘要日）")
    ap.add_argument("--out", default=None, help="输出路径（默认 <root>/docs/status.json）")
    ap.add_argument("--check", nargs="?", const="", default=None,
                    help="只回读校验已生成的 status.json（默认校验 <root>/docs/status.json），不重新生成")
    args = ap.parse_args(argv)
    root = args.root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = args.out or os.path.join(root, "docs", "status.json")
    if args.check is not None:
        try:
            payload = validate_file(args.check or out, root=root)
        except ValueError as exc:
            print(f"✗ 校验未通过：{exc}", file=sys.stderr)
            return 2
        print(f"✓ status.json 校验通过（data_day={payload['data_day'] or '无'} overall_status={payload['overall_status']} generated_at={payload['generated_at']}）")
        return 0
    try:
        payload = write_status(root, out, data_day=args.day)
    except ValueError as exc:
        print(f"✗ status.json 生成/校验失败，本轮不发布：{exc}", file=sys.stderr)
        return 2
    print(f"写出 {out}（data_day={payload['data_day'] or '无'} overall_status={payload['overall_status']}）")
    for s in payload["sources"]:
        print(f"  {s['id']:<18} {s['status']:<9} latest={s['latest_data_date'] or '-'}  {s['reason_code']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
