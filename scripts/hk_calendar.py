"""港交所（HKEX）证券市场交易日历 · 内嵌官方假期表（标准库，不联网）

依据（证券市场官方通告，非仅互联互通开放日；2026-12-25 逐项核对）：
  · 2025 年：HKEX Participant Circular CT/063/24（17/05/2024）
    《Hong Kong Securities Market Holiday Schedule for Year 2025》
    https://www.hkex.com.hk/-/media/HKEX-Market/Services/Circulars-and-Notices/
    Participant-and-Members-Circulars/SEHK/2024/ce_SEHK_CT_063_2024.pdf
  · 2026 年：CT/075/25（02/06/2025），同名 2026 通告
    https://www.hkex.com.hk/-/media/HKEX-Market/Services/Circulars-and-Notices/
    Participant-and-Members-Circulars/SEHK/2025/ce_SEHK_CT_075_2025.pdf
  · 2027 年：CT/077/26（01/06/2026），同名 2027 通告（SEHK_CT_077_2026Jun01162846）
    https://www.hkex.com.hk/Services/Circulars-and-Notices/Participant-and-Members-Circulars/
    SEHK/2026/SEHK_CT_077_2026Jun01162846?sc_lang=en
  三年均按通告所依据的香港特区政府公众假期表编订；通告原文日期/星期/假期名
  与下表逐项一致（2025：15 全日 + 3 半日；2026：14 + 3；2027：13 + 3）。
  互联互通日历另有南向关闭日（如内地节假日港股仍开市），那是渠道口径、不是
  证券市场休市日，本表不采信——港股应有交易日只认证券市场通告。

口径：
  · 周一至周五为交易日，周六/日休市——此规则对任何年份都成立，不算「未知」。
  · 全日休市日 = 下表全日假期（落在周一至周五的才影响交易日判定）。
  · 半日市（农历新年前夕、圣诞前夕、除夕，早上交易、12:00 收市）**算交易日**：
    当天有日线 bar，是应有交易日，不能当休市跳过。
  · 本表只覆盖 COVERED_YEARS。区间一旦跨出覆盖年份、又含周一至周五，
    返回「不完整」而不是拿周规则硬猜节假日——调用方必须把这类区间标
    calendar_unknown，不得误判缺口。每年须在新一年开始前按 HKEX 官方
    日历续表（见 STATUS.md 上线决定）。

A/H 区分：本模块只管港股侧。A 股休市而港股开市（或反之）时，港股应有
交易日只按本表判定，不看 A 股盘后包日期。
"""
import datetime as dt
import json

# 全日休市（周一至周五的节假日；周六/日落入的节日不影响交易日，无需列）
_HOLIDAYS = {
    2025: {
        "2025-01-01",  # 元旦
        "2025-01-29", "2025-01-30", "2025-01-31",  # 农历年初一至初三
        "2025-04-04",  # 清明节
        "2025-04-18",  # 耶稣受难日
        "2025-04-21",  # 复活节星期一
        "2025-05-01",  # 劳动节
        "2025-05-05",  # 佛诞
        "2025-07-01",  # 香港特区成立纪念日
        "2025-10-01",  # 国庆日
        "2025-10-07",  # 中秋节翌日
        "2025-10-29",  # 重阳节
        "2025-12-25", "2025-12-26",  # 圣诞节及翌日
    },
    2026: {
        "2026-01-01",  # 元旦
        "2026-02-17", "2026-02-18", "2026-02-19",  # 农历年初一至初三
        "2026-04-03",  # 耶稣受难日
        "2026-04-06",  # 清明节翌日（清明 4/4 周六顺延）兼复活节星期一
        "2026-04-07",  # 复活节星期一翌日
        "2026-05-01",  # 劳动节
        "2026-05-25",  # 佛诞翌日（佛诞 5/24 周日顺延）
        "2026-06-19",  # 端午节
        "2026-07-01",  # 香港特区成立纪念日
        "2026-10-01",  # 国庆日
        "2026-10-19",  # 重阳节翌日（重阳 10/18 周日顺延）
        "2026-12-25",  # 圣诞节（12/26 周六）
    },
    2027: {  # HKEX CT/077/26（01/06/2026）证券市场通告原表，13 个全日休市
        "2027-01-01",  # 元旦（周五）
        "2027-02-08", "2027-02-09",  # 农历年初三、初四（初一 2/6 周六、初二 2/7 周日）
        "2027-03-26",  # 耶稣受难日
        "2027-03-29",  # 复活节星期一
        "2027-04-05",  # 清明节
        "2027-05-13",  # 佛诞
        "2027-06-09",  # 端午节
        "2027-07-01",  # 香港特区成立纪念日
        "2027-09-16",  # 中秋节翌日
        "2027-10-01",  # 国庆日
        "2027-10-08",  # 重阳节
        "2027-12-27",  # 圣诞节后第一个工作日（12/25 周六、12/26 周日）
    },
}

# 半日市（算交易日；本表只影响 is_half_day 标注，不影响是否应有 bar）
_HALF_DAYS = {
    2025: {"2025-01-28", "2025-12-24", "2025-12-31"},
    2026: {"2026-02-16", "2026-12-24", "2026-12-31"},
    2027: {"2027-02-05", "2027-12-24", "2027-12-31"},
}

COVERED_YEARS = (2025, 2026, 2027)


def load_suspension_evidence(path="hk/suspensions.json"):
    """读取可靠停牌证据文件（HKEX 停牌公告等的记录），供 build_hk_kline / build_status 共用。

    格式：{"source": "...", "as_of": "YYYY-MM-DD",
           "suspensions": {"<hk_code>": ["YYYY-MM-DD", ...]}}
    返回 ({code: set[date]}, info)。文件缺失/损坏 → 空证据 + present=False。
    **仅凭某股无 bar、其他股齐全不能认定停牌**——没有这份证据的缺 bar 一律按
    未核实缺口报告，不得静默放行。"""
    info = {"present": False, "source": None, "as_of": None, "code_days": 0}
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return {}, info
    if not isinstance(raw, dict) or not isinstance(raw.get("suspensions"), dict):
        return {}, info
    out = {}
    for code, days in raw["suspensions"].items():
        if not isinstance(days, (list, tuple)):
            continue
        s = {d for d in (_to_date(x) for x in days) if d}
        if s:
            out[str(code)] = s
    info.update(present=True, source=str(raw.get("source") or "") or None,
                as_of=str(raw.get("as_of") or "") or None,
                code_days=sum(len(v) for v in out.values()))
    return out, info


def _to_date(x):
    """date / datetime / 'YYYYMMDD' / 'YYYY-MM-DD' → date；解析不出返回 None"""
    if x is None:
        return None
    if isinstance(x, dt.datetime):
        return x.date()
    if isinstance(x, dt.date):
        return x
    s = str(x).strip().replace("-", "")
    if len(s) != 8 or not s.isdigit():
        return None
    try:
        return dt.date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


def _iso(d):
    return d.isoformat() if d else None


def calendar_known(x):
    """该日期的年份在本表覆盖内（周末本身不需要假期表也知道休市，
    但「是否应有 bar」的判定只对已知年份给出结论）"""
    d = _to_date(x)
    return bool(d and d.year in COVERED_YEARS)


def is_holiday(x):
    d = _to_date(x)
    return bool(d and _iso(d) in _HOLIDAYS.get(d.year, ()))


def is_half_day(x):
    d = _to_date(x)
    return bool(d and _iso(d) in _HALF_DAYS.get(d.year, ()))


def is_trading_day(x):
    """已知日历年份内的港股交易日（半日市算）。未知年份返回 None（不猜）。"""
    d = _to_date(x)
    if d is None or d.year not in COVERED_YEARS:
        return None
    if d.weekday() >= 5:
        return False
    return not is_holiday(d)


def trading_days(start, end):
    """[start, end] 内应有的港股交易日 → (dates, complete)。
    complete=False 表示区间跨出覆盖年份：返回的只是已知年份内的交易日，
    未知年份的周一至周五没有被猜成交易日或休市日，调用方不得据此判缺口。"""
    s, e = _to_date(start), _to_date(end)
    if s is None or e is None or e < s:
        return [], False
    out, complete = [], True
    d = s
    while d <= e:
        if d.weekday() < 5:
            if d.year not in COVERED_YEARS:
                complete = False
            elif not is_holiday(d):
                out.append(d)
        d += dt.timedelta(days=1)
    return out, complete


def last_trading_day(x):
    """≤ x 的最近一个港股交易日。往前走到覆盖年份之外仍找不到 → None（未知，不猜）。
    x 本身是周末/假期时照常往前找（返回上一交易日）。"""
    d = _to_date(x)
    if d is None:
        return None
    for _ in range(400):
        if d.year not in COVERED_YEARS:
            if d.weekday() < 5:
                return None
        elif d.weekday() < 5 and not is_holiday(d):
            return d
        d -= dt.timedelta(days=1)
    return None
