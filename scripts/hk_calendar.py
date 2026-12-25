"""港交所（HKEX）交易日历 · 内嵌官方假期表（标准库，不联网）

依据：HKEX《Trading Calendar of Stock Connect》2025 / 2026 年官方日历
（hkex.com.hk Mutual Market 栏，2026-12-25 核对）与香港公众假期交叉核对。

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
        "2026-10-19",  # 重阳节
        "2026-12-25",  # 圣诞节（12/26 周六）
    },
}

# 半日市（算交易日；本表只影响 is_half_day 标注，不影响是否应有 bar）
_HALF_DAYS = {
    2025: {"2025-01-28", "2025-12-24", "2025-12-31"},
    2026: {"2026-02-16", "2026-12-24", "2026-12-31"},
}

COVERED_YEARS = (2025, 2026)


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
