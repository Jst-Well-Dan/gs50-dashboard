import os as _os, sys as _sys
_os.chdir(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "data"))

"""Tushare 官方端点客户端：限速 + 重试（2026-12 起只走官方，镜像端点已停用）

   .env 查找顺序：本服务根目录 → 上级投资目录（老位置）→ 环境变量 TUSHARE_TOKEN。
   只认形如 tushare_token=xxx 的键值（56 位个人账号 token）。

   为什么砍掉镜像（tl.kaixin8.top + 47 位 tsr_ key）：
     · 那个 key 已过期；镜像本身在盘后高峰会 upstream_pool_exhausted / 整段 SSL EOF，
       daily_basic 拿不到要切官方、report_rc 拉到一半断掉，比官方慢还不可预测。
     · 官方端点一次就能拉全市场 daily_basic；只有 report_rc 是硬限 1 次/分钟，
       所以「41 家共识全刷」留在周六的 run_weekly.sh，日常只按 .cache/ 重算（见 fetch_consensus.py）。
"""
import os, time
import tushare as ts

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_CANDIDATES = [os.path.join(HERE, "..", ".env"),
                  os.path.join(HERE, "..", "..", ".env"),        # 从原 20261026 AI 目录搬来时的老位置
                  "E:/Python_Doc/Investment/.env"]


def _token():
    """官方端点 token（56 位个人账号）。只认 tushare_token，不再有 tushare_key 那一套。"""
    for p in ENV_CANDIDATES:
        if not os.path.exists(p):
            continue
        raw = open(p, encoding="utf-8").read().replace("\r", "")
        for line in raw.split("\n"):
            if line.lower().startswith("tushare_token"):
                return line.split("=", 1)[1].strip()
    for k in ("TUSHARE_TOKEN", "TUSHARE_OFFICIAL_TOKEN"):
        if os.environ.get(k):
            return os.environ[k]
    raise RuntimeError("找不到 tushare 官方 token：在 .env 里写 tushare_token=xxx"
                       "（56 位个人账号 token）或设环境变量 TUSHARE_TOKEN")


_pro = None
def pro():
    """官方端点客户端（api.waditu.com）。镜像端点已停用，所有调用都走这里。"""
    global _pro
    if _pro is None:
        ts.set_token(_token())
        _pro = ts.pro_api()
    return _pro


def _is_rate_limit(msg):
    return ("频率超限" in msg or "rate_limited" in msg or "每分钟" in msg
            or "额度" in msg or "抱歉，您每分钟" in msg)


MIN_GAP = 2.5      # 秒/次；daily_basic / hk_daily 这类批量接口够用，report_rc 请用 call_official
_last = [0.0]
def call(fn, *a, tries=8, rate_limit_sleep=61, **kw):
    """调任意 pro.xxx，自动限速与退避。频率超限就退到 1 次/分钟，慢但不会被丢。

    rate_limit_sleep=0：频率超限立即抛，不睡 61 秒。给「本身就限 1 次/分钟、退避也没用」
    的接口用（例：2026-12 起降频的 hk_daily，退避 61s × tries 次 = 整轮跑死）。
    """
    for i in range(tries):
        gap = time.time() - _last[0]
        if gap < MIN_GAP:
            time.sleep(MIN_GAP - gap)
        _last[0] = time.time()
        try:
            return fn(*a, **kw)
        except Exception as e:
            msg = repr(e)
            if _is_rate_limit(msg):
                if not rate_limit_sleep:
                    raise
                time.sleep(rate_limit_sleep)
            elif "Timeout" in msg or "timed out" in msg or "SSL" in msg:
                time.sleep(8)
            else:
                raise
    raise RuntimeError("tushare 重试耗尽")


OFFICIAL_GAP = 62   # report_rc 硬限 1 次/分钟，留 2s 余量
_o_last = [0.0]
def call_official(fn, *a, tries=3, **kw):
    """按分钟限速串行调用。慢（41 家 ≈ 41 分钟）但不会被丢股——report_rc 专用。"""
    for i in range(tries):
        gap = time.time() - _o_last[0]
        if gap < OFFICIAL_GAP:
            time.sleep(OFFICIAL_GAP - gap)
        _o_last[0] = time.time()
        try:
            return fn(*a, **kw)
        except Exception as e:
            msg = repr(e)
            if _is_rate_limit(msg):
                time.sleep(61)
            elif "Timeout" in msg or "timed out" in msg:
                time.sleep(10)
            else:
                raise
    raise RuntimeError("官方端点重试耗尽")
