"""港股 13 家日线收益长表 → data/hk/kline.csv（hk_code,date,pct,amount_yi,raw）

为什么要这张表：`hk/YYYYMMDD.csv` 只是「当天快照」，每天一份，回看历史日时手里没有港股的历史截面，
于是「港股 13 家中位涨跌」这条线只有从建库那天才开始有。这里用 tushare `hk_daily` 把 13 家的日线收益
补回来，历史页就能和 A 股侧对称地算「港股中位 vs 恒生科技」。

为什么只存 pct 不存价格：`kline_tushare` 的前复权是「对齐到最新收盘」，每次重跑整体重新标定，
价格并存会在增量合并的接缝处跳一下；日收益与标定无关，可以安全地增量合并。

更新口径（2026-12-25 起，方案三 P1）：
  · **每天增量**：不再有「5 天内不重拉」的 STALE 跳过（那是 12-22/23/24 三天缺口的成因：
    表尾停在 12-21，而当日快照照常覆盖页面，缺口被掩盖）。run_daily 每天调用本脚本；
    有当天 fetch_hk 已拉的同口径原始日线缓存（hk/raw_daily/）且通过校验时优先复用，
    否则走原始接口增量拉取。绝不拿 hk/<day>.csv 当日快照拼一根 bar。
  · **周期性全量校正**：距上次全量超过 FULL_RECONCILE_DAYS（30 天）、无历史表、
    或显式 --full/--rewrite 时整表深拉重算（仍安全合并：拉不到的股票保留旧行，
    不因校正失败丢历史）。
  · **按港交所日历查缺口**（hk_calendar：半日市算交易日，A/H 休市分开）：
    逐股在存量区间内找内部缺口、在尾部找缺到应有交易日的缺口，拉取后复核；
    停牌只有在可靠证据文件 hk/suspensions.json（HKEX 停牌公告记录）明示时才单列
    suspended_with_evidence；仅凭单股无 bar 不认定停牌，无证据缺 bar 按未核实缺口
    计数并在 status 里降级，不静默放行。日历未覆盖年份的区间标未知、不判缺口。
  · **失败保旧**：逐股失败只跳过该股（旧行原样保留）；一只都没拉到则非零退出且不写文件。
  · **复权口径校验**：新旧重叠日期的 pct（复权无关的除净日收益）对不上且冲突率 >10%
    判口径不一致，该股本轮拒绝合并、保留旧表，并在 meta 里留痕。
  · 每次写表同时原子写 data/hk/kline.meta.json（源通道/主源失败/备用接管/缺口前后计数），
    供 build_status 在 docs/status.json 里如实透出（meta 不入库、不发布）。

    python scripts/build_hk_kline.py              # 每日增量（应有交易日对齐后幂等）
    python scripts/build_hk_kline.py 20261224     # 指定目标日增量
    python scripts/build_hk_kline.py --full       # 周期全量校正（深拉一遍）
    python scripts/build_hk_kline.py --bars 300   # 往回拉更多
    python scripts/build_hk_kline.py --only 09988 --force   # 只补某一只
    python scripts/build_hk_kline.py --dry-run    # 只报告缺口与计划，不写任何文件
"""
import datetime as dt
import json
import os
import sys

os.chdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data"))

import pandas as pd  # noqa: E402

import fetch_hk  # noqa: E402
import hk_calendar  # noqa: E402

PATH = "hk/kline.csv"
META_PATH = "hk/kline.meta.json"
RAW_CACHE_DIR = "hk/raw_daily"
KEEP_DAYS = 260
FULL_RECONCILE_DAYS = 30      # 距上次全量超过这么多天自动升级为全量校正
PCT_CONFLICT_TOL = 0.06       # 新旧 pct 差超过此值（百分点）算冲突（两边各保留 2 位小数）
PCT_CONFLICT_MAX_RATIO = 0.10
CST = dt.timezone(dt.timedelta(hours=8))


# ------------------------------------------------------------------ 基础纯函数（可测）
def _d(x):
    return hk_calendar._to_date(x)


def _iso(d):
    return d.isoformat() if d else None


def bars_to_pct(kl, code):
    """原始日线 [date,close,amount_yi,(raw)] → 长表行。pct 在**同一条源序列内部**计算
    （除净口径、与前复权标定无关），第一根没有前收、丢弃；绝不跨源/跨快照拼收益。"""
    if kl is None or kl.empty or len(kl) < 2:
        return pd.DataFrame(columns=["hk_code", "date", "pct", "amount_yi", "raw"])
    kl = kl.sort_values("date").reset_index(drop=True)
    kl = kl.drop_duplicates("date", keep="last")
    kl["pct"] = (kl.close.pct_change() * 100).round(2)
    kl = kl.iloc[1:]
    out = kl[["date", "pct", "amount_yi"]].copy()
    out["raw"] = kl["raw"] if "raw" in kl.columns else float("nan")
    out.insert(0, "hk_code", code)
    return out.reset_index(drop=True)


def per_code_dates(df):
    """长表 → {code: set[date]}（只收可解析日期）"""
    out = {}
    if df is None or df.empty:
        return out
    for code, ds in zip(df.hk_code.astype(str), df.date):
        d = _d(ds)
        if d:
            out.setdefault(code, set()).add(d)
    return out


# 停牌证据读取口径统一在 hk_calendar（与 build_status 共用同一文件格式，避免两处漂移）
load_suspension_evidence = hk_calendar.load_suspension_evidence


def gap_analysis(dates_by_code, target_day, expected_codes, suspended_evidence=None):
    """逐股内部缺口 + 尾部缺口（按港交所日历）。

    dates_by_code: {code: set[date]}；suspended_evidence: {code: set[date]} 可靠停牌证据
    （见 load_suspension_evidence）。只有证据里明示的日期才归 suspended_with_evidence；
    单股无 bar（哪怕其余股齐全、源序列跨越该日）没有证据就是未核实缺口，照常计数降级，
    不得静默当停牌放行。日历不完整的区间不判缺口（unknown=True），不误报。"""
    target = _d(target_day)
    codes = list(expected_codes)
    exp_last = hk_calendar.last_trading_day(target) if target else None
    evidence = suspended_evidence or {}
    result = {}
    for code in codes:
        have = dates_by_code.get(code, set())
        info = {"first": None, "last": None, "internal_gaps": [], "tail_gaps": [],
                "suspended_with_evidence": [], "unknown": False}
        if not have:
            info["unknown"] = True
            if exp_last:
                info["tail_gaps"] = None    # 无任何存量：整段未知，不冒充「缺口清单」
            result[code] = info
            continue
        first, last = min(have), max(have)
        info["first"], info["last"] = _iso(first), _iso(last)

        def classify(day):
            if day in evidence.get(code, ()):
                info["suspended_with_evidence"].append(_iso(day))
            else:
                info["internal_gaps"].append(_iso(day))

        days, complete = hk_calendar.trading_days(first, last)
        if not complete:
            info["unknown"] = True
        for day in days:
            if day not in have:
                classify(day)
        if exp_last and last < exp_last:
            tdays, tcomplete = hk_calendar.trading_days(
                last + dt.timedelta(days=1), exp_last)
            if not tcomplete:
                info["unknown"] = True
            for day in tdays:
                if day not in have:
                    classify(day)
            # classify 统一记入 internal_gaps，这里按 last 切开尾部缺口（语义干净）
            info["tail_gaps"] = [g for g in info["internal_gaps"] if _d(g) > last]
            info["internal_gaps"] = [g for g in info["internal_gaps"] if _d(g) <= last]
        result[code] = info
    return result


def merge_frames(old, new):
    """按 (hk_code,date) 去重合并，新行覆盖同键旧行（历史修正以新拉为准）。

    复权口径保护：某股新旧重叠日期 pct 冲突率 > PCT_CONFLICT_MAX_RATIO 时整股拒绝
    新行（保留旧行），返回的 conflicts[code] 里 rejected=True 留痕。
    返回 (merged_df, conflicts)。"""
    conflicts = {}
    if old is None or old.empty:
        return (new.sort_values(["hk_code", "date"]).reset_index(drop=True)
                if new is not None and not new.empty else new), conflicts
    if new is None or new.empty:
        return old, conflicts
    key = ["hk_code", "date"]
    old_idx = old.set_index(key)
    rej_codes = set()
    for code, grp in new.groupby("hk_code"):
        g = grp.set_index("date")
        common = [d for d in g.index if d in old_idx.index and d in
                  old_idx.index.get_level_values(0)]
        overlap_idx = [d for d in g.index
                       if (code, d) in old_idx.index]
        if len(overlap_idx) < 10:
            continue
        diffs = (g.loc[overlap_idx, "pct"].astype(float)
                 - old_idx.loc[[(code, d) for d in overlap_idx], "pct"].astype(float).values)
        bad = diffs.abs() > PCT_CONFLICT_TOL
        n_bad = int(bad.sum())
        conflicts[code] = {"overlap": len(overlap_idx), "conflict_n": n_bad,
                           "rejected": bool(n_bad / max(1, len(overlap_idx)) > PCT_CONFLICT_MAX_RATIO)}
        if conflicts[code]["rejected"]:
            rej_codes.add(code)
    if rej_codes:
        new = new[~new.hk_code.isin(rej_codes)]
    merged = pd.concat([old, new], ignore_index=True).drop_duplicates(key, keep="last")
    return merged.sort_values(key).reset_index(drop=True), conflicts


def decide_mode(old_exists, meta, target_day, force_full):
    """full（周期全量校正）| incremental。无表 / 无 meta / 距上次全量超期 → full。"""
    if force_full or not old_exists or not meta:
        return "full"
    last_full = _d(meta.get("last_full_target_day") or "")
    target = _d(target_day)
    if not last_full or not target:
        return "full"
    return "full" if (target - last_full).days > FULL_RECONCILE_DAYS else "incremental"


# ------------------------------------------------------------------ 原始日线取数
def fetch_raw(code, day, bars):
    """单只原始日线：tushare hk_daily 主源、腾讯兜底 → (kl, src, info)。
    只返回源序列本身的 bar（date,close,amount_yi[,raw]），不拼当日快照。"""
    target = dt.datetime.strptime(day, "%Y%m%d").date()
    want = target - dt.timedelta(days=7)
    info = {"primary_failed": False, "fallback_used": False}
    kl = fetch_hk.kline_tushare(code, day, bars=bars)
    src = "tushare hk_daily"
    tail_ok = bool(kl is not None and not kl.empty and len(kl) >= 2
                   and _d(kl.date.max()) and _d(kl.date.max()) >= want)
    if not tail_ok:
        info["primary_failed"] = True
        k2 = fetch_hk.kline_tencent(code)
        if k2 is not None and not k2.empty:
            k2 = k2[k2.date.astype(str).str.replace("-", "", regex=False) <= day]
        if k2 is not None and not k2.empty and (kl is None or kl.empty
                                                or str(k2.date.max()) > str(kl.date.max())):
            kl, src, info["fallback_used"] = k2, "腾讯 hkfqkline", True
    return kl, src, info


def fetch_one(code, day, bars):
    """兼容旧接口：单只 → 长表行（内部走 fetch_raw，收益在源序列内计算）。"""
    kl, _src, _info = fetch_raw(code, day, bars)
    return bars_to_pct(kl, code)


def load_raw_cache(code):
    """当天 fetch_hk 已落盘的同口径原始日线缓存 → (kl_df, src) 或 (None, None)。
    只认带 src 列、字段齐全的缓存文件；校验不过当没缓存，走接口拉取。"""
    path = os.path.join(RAW_CACHE_DIR, f"{code}.csv")
    if not os.path.exists(path):
        return None, None
    try:
        df = pd.read_csv(path, encoding="utf-8-sig", dtype={"date": str})
    except Exception:  # noqa: BLE001 —— 缓存坏了就当没有，接口拉取兜底
        return None, None
    if not {"date", "close", "amount_yi"}.issubset(df.columns) or df.empty:
        return None, None
    df = df.sort_values("date").drop_duplicates("date", keep="last")
    if len(df) < 2 or pd.to_numeric(df.close, errors="coerce").isna().all():
        return None, None
    srcs = df["src"].astype(str) if "src" in df.columns else pd.Series(["unknown"] * len(df))
    return df, str(srcs.mode().iloc[0]) if len(srcs) else "unknown"


def cache_usable(kl, old_dates, target_day):
    """缓存是否足以覆盖尾部：最新 bar 达到应有交易日（日历已知时）且与存量区间重叠衔接。"""
    if kl is None or kl.empty:
        return False
    cdates = [_d(d) for d in kl.date]
    cdates = [d for d in cdates if d]
    if len(cdates) < 2:
        return False
    target = _d(target_day)
    exp_last = hk_calendar.last_trading_day(target) if target else None
    want = exp_last or (target - dt.timedelta(days=7) if target else None)
    if want and max(cdates) < want:
        return False
    if old_dates and min(cdates) > min(old_dates):
        return False    # 与存量首日都不重叠，接缝收益无从校验，宁可重新拉
    return True


def save_raw_cache(code, kl, src):
    """把本轮拉到的源序列存进缓存（写口径与 fetch_hk 共用一处，避免两份缓存格式漂移）。"""
    fetch_hk.save_raw_cache(code, kl, src)


def load_meta():
    try:
        with open(META_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _atomic_write_json(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = os.path.join(os.path.dirname(path) or ".", ".meta.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    bars = int(argv[argv.index("--bars") + 1]) if "--bars" in argv else 80
    only = argv[argv.index("--only") + 1].split(",") if "--only" in argv else None
    day = argv[0] if argv and argv[0].isdigit() else dt.date.today().strftime("%Y%m%d")
    dry = "--dry-run" in argv
    force_full = "--full" in argv or "--rewrite" in argv

    gs = pd.read_csv("gs50.csv", encoding="utf-8-sig", dtype=str).fillna("")
    codes = [c for c in gs[gs.market == "HK"].hk_code if c]
    if only:
        codes = [c for c in codes if c in only]
    if not codes:
        raise SystemExit("gs50.csv 里没有港股")

    old_exists = os.path.exists(PATH)
    old = (pd.read_csv(PATH, encoding="utf-8-sig", dtype={"hk_code": str, "date": str})
           if old_exists else pd.DataFrame(columns=["hk_code", "date", "pct", "amount_yi", "raw"]))
    old_dates = per_code_dates(old)
    prev_meta = load_meta()
    mode = decide_mode(old_exists, prev_meta, day, force_full)
    if mode == "full":
        bars = max(bars, 400)

    susp_evidence, susp_info = load_suspension_evidence()
    gaps_before = (gap_analysis(old_dates, day, codes, suspended_evidence=susp_evidence)
                   if old_exists else {})
    if not dry:
        print(f"模式 {mode}（目标日 {day}）" + ("" if old_exists else "：无存量表，本轮建表"))

    frames, infos, spans = [], {}, {}
    for i, c in enumerate(codes, 1):
        info = {"source": None, "primary_failed": False, "fallback_used": False,
                "cache_used": False, "fetched_bars": 0, "fetched_first": None,
                "fetched_last": None, "fetch_error": None}
        try:
            kl, src = None, None
            if mode != "full":
                cached, csrc = load_raw_cache(c)
                if cached is not None and cache_usable(cached, old_dates.get(c, set()), day):
                    cached = cached[cached.date.astype(str).str.replace("-", "", regex=False) <= day]
                    kl, src, info["cache_used"] = cached, f"cache:{csrc}", True
            if kl is None:
                kl, src, finfo = fetch_raw(c, day, bars)
                info.update(finfo)
                if not dry and kl is not None and not kl.empty:
                    save_raw_cache(c, kl, src)
            info["source"] = src
            if kl is None or kl.empty or len(kl) < 2:
                info["fetch_error"] = "empty_source"
                print(f"  ! {c} 没有拿到日线（保留旧行）")
                infos[c] = info
                continue
            kl = kl.sort_values("date").drop_duplicates("date", keep="last")
            spans[c] = (_d(kl.date.iloc[0]), _d(kl.date.iloc[-1]))
            info.update(fetched_bars=int(len(kl)), fetched_first=_iso(spans[c][0]),
                        fetched_last=_iso(spans[c][1]))
            f = bars_to_pct(kl, c)
            frames.append(f)
            print(f"  + {c} {len(f):4d} 根  {f.date.iloc[0]} ~ {f.date.iloc[-1]}  [{src}]"
                  + ("（主源失败→备用接管）" if info["fallback_used"] else "")
                  + ("（复用当天原始日线缓存）" if info["cache_used"] else ""))
        except Exception as exc:  # noqa: BLE001 —— 单股失败不拖垮整表，旧行保留
            info["fetch_error"] = type(exc).__name__
            print(f"  ✗ {c} {type(exc).__name__}（保留旧行）")
        infos[c] = info

    if not frames:
        # 一只都没拉到：非零退出且不写文件——存量原样保留，绝不清空/覆盖
        print("✗ 一只都没拉到，存量表保持不动（检查 tushare key / 网络）", file=sys.stderr)
        return 2

    new = pd.concat(frames, ignore_index=True)
    merged, conflicts = merge_frames(old, new)
    merged = merged.sort_values(["hk_code", "date"]).reset_index(drop=True)
    merged = merged.groupby("hk_code", group_keys=False).tail(KEEP_DAYS)
    merged_dates = per_code_dates(merged)
    gaps_after = gap_analysis(merged_dates, day, codes, suspended_evidence=susp_evidence)

    meta_codes = {}
    for c in codes:
        gb, ga = gaps_before.get(c, {}), gaps_after.get(c, {})
        meta_codes[c] = {
            **infos.get(c, {}),
            "internal_gaps_before": len(gb.get("internal_gaps") or []),
            "tail_gaps_before": len(gb.get("tail_gaps") or []) if gb else 0,
            "internal_gaps_after": len(ga.get("internal_gaps") or []),
            "tail_gaps_after": len(ga.get("tail_gaps") or []),
            "remaining_gaps": (ga.get("internal_gaps") or [])[:31],
            "suspended_with_evidence": (ga.get("suspended_with_evidence") or [])[:62],
            "conflicts": conflicts.get(c, {}).get("conflict_n", 0),
            "conflict_rejected": bool(conflicts.get(c, {}).get("rejected", False)),
        }
    exp_last = hk_calendar.last_trading_day(_d(day))
    meta = {
        "version": 1,
        "generated_at": dt.datetime.now(CST).isoformat(timespec="seconds"),
        "target_day": day,
        "mode": mode,
        "last_full_target_day": day if mode == "full"
        else (prev_meta or {}).get("last_full_target_day"),
        "expected_last_trading_day": _iso(exp_last),
        "suspension_evidence": susp_info,
        "codes": meta_codes,
        "summary": {
            "expected_codes": len(codes),
            "codes_fetched": len(frames),
            "codes_at_expected_tail": sum(
                1 for c in codes
                if exp_last and exp_last in merged_dates.get(c, set())),
            "internal_gaps_before": sum(v["internal_gaps_before"] for v in meta_codes.values()),
            "tail_gaps_before": sum(v["tail_gaps_before"] for v in meta_codes.values()),
            "internal_gaps_after": sum(v["internal_gaps_after"] for v in meta_codes.values()),
            "tail_gaps_after": sum(v["tail_gaps_after"] for v in meta_codes.values()),
            "primary_failed_codes": [c for c, v in meta_codes.items() if v.get("primary_failed")],
            "fallback_codes": [c for c, v in meta_codes.items() if v.get("fallback_used")],
            "cache_reused_codes": [c for c, v in meta_codes.items() if v.get("cache_used")],
            "failed_codes": [c for c, v in meta_codes.items() if v.get("fetch_error")],
        },
    }

    if dry:
        print(f"[dry-run] 不写文件。缺口前后：内部 "
              f"{meta['summary']['internal_gaps_before']}→{meta['summary']['internal_gaps_after']}，"
              f"尾部 {meta['summary']['tail_gaps_before']}→{meta['summary']['tail_gaps_after']}"
              f"（码日）；模式 {mode}")
        return 0

    os.makedirs("hk", exist_ok=True)
    tmp = "hk/.kline.tmp.csv"
    merged.to_csv(tmp, index=False, encoding="utf-8-sig")
    os.replace(tmp, PATH)
    _atomic_write_json(META_PATH, meta)

    days = merged.date.nunique()
    print(f"写出 {PATH}：{merged.hk_code.nunique()} 只 / {len(merged)} 行 / {days} 个交易日 "
          f"（{merged.date.min()} ~ {merged.date.max()}）"
          f"；缺口 内部 {meta['summary']['internal_gaps_before']}→{meta['summary']['internal_gaps_after']}、"
          f"尾部 {meta['summary']['tail_gaps_before']}→{meta['summary']['tail_gaps_after']}（码日）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
