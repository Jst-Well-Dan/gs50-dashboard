"""历史页换肤：把 docs/YYYYMMDD.html 的表现层换成当前主题，正文数据一个字节都不碰。

为什么需要这个脚本
    2026-11-24 那次「接入 Dan's Investment Dashboard 主题」把模板 token 化了
    （scripts/build_gs50_dashboard.py + scripts/theme.css），但 docs/ 下已经发布的
    55 期历史页仍是换肤前的旧深蓝盘：旧色板写在页内 :root 里，图表颜色是写死的 hex，
    热力格是按 |t| 调透明度的 rgba。

    标准做法 `run_daily.py --rebuild --all` 会把页面连数字一起重算，而这些天之后
    数据被修正过（实测 20261124：沪深300 +0.14% → +0.79%、超额 0.82pt → 0.17pt、
    港股日线当日已无记录）。「每日一份、永不覆盖」的快照不该因为换肤改写数字，
    所以这里只替换表现层。

改什么
    1. <style> 换成 theme.css + 现模板 CSS。旧页与新模板的 CSS **选择器完全一致**，
       差别只在色值（已逐行核对过），所以整套换掉是安全的。
    2. 补 <meta name="color-scheme">、theme.js、顶栏 .theme-toggle（与首页同款）。
    3. 正文里写死的 hex 换成 var(--…) 令牌；热力格 rgba 底色换成 color-mix，
       与现模板 heat_color() 同一个写法。
    4. 旧色板 → 新令牌按语义一一对应，图层色沿用现模板的分配
       （半导体=series-4、基础设施=series-3、电力=guide、
        应用·物理=series-5、应用·AI+=plum-f、模型=ind-f）。

    旧页 #58a6ff 一个色值身兼两职（半导体图层色 / 强调色），靠所在 <svg> 是否出现
    「半导体」区分：图层图里是 series-4，其余（名单中位、PEG 1 虚线、量能标签）是
    var(--actual)。这是唯一需要看上下文的地方。

用法
    python scripts/reskin_pages.py                 # 体检：每页会改多少、哪些色值没对上
    python scripts/reskin_pages.py --write         # 真写（先 git commit 更稳）
    python scripts/reskin_pages.py --write 20261124 20261101
"""

import glob
import math
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DOCS = os.path.join(ROOT, "docs")

sys.path.insert(0, HERE)
import build_gs50_dashboard as BD  # noqa: E402  取 THEME_CSS / THEME_JS / CSS

THEME_CSS = BD.THEME_CSS
THEME_JS = BD.THEME_JS
PAGE_CSS = BD.CSS
THEME_BTN = BD.THEME_BTN

MARK = "dan-dash-theme"          # 只在 theme.js 里出现，用来判断「已换过肤」

# ---------------------------------------------------------------- 色值映射
# 旧色板（换肤前）→ 新令牌。左边的 hex 是旧页里真实出现过的全部色值，
# 右边按「用途相同」对应，不是按色相近似。
TOKEN = {
    # 文字层级
    "#e6edf3": "var(--ink)",           # 正文强调（数字/图表标题），热力格内另判
    "#c9d5e1": "var(--ink-2)",
    "#dbe6f0": "var(--ink-2)",
    "#8b949e": "var(--muted)",         # 旧 --dim：注释、轴标、次要值
    "#9aa7b4": "var(--muted)",
    "#6e7681": "var(--dim)",           # 更弱一档：基准线名、NaN 提示
    "#7d8894": "var(--dim)",
    "#dacfb3": "var(--dim)",           # 温度插值色 → 现模板直接给 --dim
    # 涨跌（A 股红涨绿跌）与语义色
    "#f85149": "var(--up)",
    "#3fb950": "var(--down)",
    "#d29922": "var(--guide)",         # 旧 --part / 60日新高标签
    "#39c5cf": "var(--series-3)",      # 旧「基础设施」青 → 现模板给梅花紫
    "#bc8cff": "var(--series-5)",      # 旧「应用·物理」紫 → 现模板给赭
    "#f778ba": "var(--plum-f)",        # 旧「应用·AI+」粉
    "#a5d6ff": "var(--ind-f)",         # 旧「模型」浅蓝
    # 线与底
    "#232b36": "var(--line)",
    "#30363d": "var(--line)",
    "#222a35": "var(--line)",
    "#39424e": "var(--line-strong)",
    "#3d4a5c": "var(--line-strong)",
    "#1b2430": "var(--line-soft)",
    "#12171e": "var(--card-2)",
    "#1a2028": "var(--paper-2)",
    "#b9c6d4": "var(--card)",          # 热力格内文字（弱档）
}

# 8 位带 alpha 的 hex：旧页只用在这些「标签胶囊」上，现模板写成 color-mix。
ALPHA_BASE = {
    "#58a6ff": "var(--actual)",
    "#6e7681": "var(--dim)",
    "#bc8cff": "var(--series-5)",
    "#d29922": "var(--guide)",
    "#f85149": "var(--up)",
    "#3fb950": "var(--down)",
}

# 热力格底色：旧 rgba 颜色 → 现模板 heat_color() 的写法（不再按 |t| 调深浅）
HEAT_RGBA = {
    "248,81,73": ("var(--up)", "var(--card)"),
    "63,185,80": ("var(--down)", "var(--card)"),
}

COLOR_RE = re.compile(
    r"#([0-9a-fA-F]{6})([0-9a-fA-F]{2})\b"          # 1,2  带 alpha 的 hex
    r"|#([0-9a-fA-F]{6})\b"                          # 3    普通 hex
    r"|rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([\d.]+)\s*\)"  # 4,5,6,7
)
NUM_PCT = re.compile(r"^[-+]?\d+(?:\.\d+)?%$")

# ------------------------------------------------- 温度插值色的反解
# 旧页另有一批「算出来的」颜色：score_color() 在刻度色带上插值，再由 score_ink()
# 朝 #eef4fa 混 0.62 提亮。现模板不再插值，只给五档令牌（GAUGE_STOPS），
# 所以这里反解回去：先去掉白混，再投影到旧色带，读出分数，最后落到同一套分档。
OLD_RAMP = [(0, "#2b3947"), (25, "#3d6b8f"), (45, "#7d8894"),
            (62, "#d29922"), (80, "#f0883e"), (100, "#f85149")]
INK_MIX = 0.62
INK_WHITE = (0xEE, 0xF4, 0xFA)
BANDS = [(25, "var(--series-4)"), (45, "var(--actual)"), (62, "var(--dim)"),
         (80, "var(--guide)"), (100, "var(--up)")]


def _rgb(h):
    return tuple(int(h[k:k + 2], 16) for k in (1, 3, 5))


def gauge_token(h):
    """拿一个插值出来的 hex 反解成刻度令牌；不是这套色带里的就返回 None"""
    k = [(c - INK_MIX * w) / (1 - INK_MIX) for c, w in zip(_rgb(h), INK_WHITE)]
    best = None
    for i in range(len(OLD_RAMP) - 1):
        (a_s, a_h), (b_s, b_h) = OLD_RAMP[i], OLD_RAMP[i + 1]
        a, b = _rgb(a_h), _rgb(b_h)
        d = [b[j] - a[j] for j in range(3)]
        L = sum(x * x for x in d)
        t = max(0.0, min(1.0, sum((k[j] - a[j]) * d[j] for j in range(3)) / L)) if L else 0.0
        res = math.dist(k, [a[j] + d[j] * t for j in range(3)])
        if best is None or res < best[0]:
            best = (res, a_s + (b_s - a_s) * t)
    if best[0] > 12:          # 离色带太远：不是温度色，别乱猜
        return None
    return next(tok for top, tok in BANDS if best[1] <= top)

# 把「颜色写法」抹成同一个占位符：换肤只该动颜色，其余字节必须一一对应
COLOR_NORM = re.compile(
    r"color-mix\((?:[^()]|\([^()]*\))*\)|rgba?\([^()]*\)|#[0-9a-fA-F]{3,8}\b|var\(--[a-z0-9-]+\)")


def normalized(body):
    """去掉所有色值写法后的正文，用来跟原文对账"""
    return COLOR_NORM.sub("C", body)


def svg_spans(body):
    return [(m.start(), m.end()) for m in re.finditer(r"<svg\b.*?</svg>", body, re.S)]


def chunk_of(body, spans, i):
    for a, b in spans:
        if a <= i < b:
            return body[a:b]
    return body


def tag_at(body, i):
    """i 所在的标签（从上一个 '>'/'<' 到下一个 '>'）"""
    ls = body.rfind("<", 0, i)
    le = body.find(">", i)
    return (body[ls:le + 1] if ls != -1 and le != -1 else "", le)


def recolor(body):
    """正文配色一次性替换。返回 (新正文, 统计, 没对上的色值)"""
    spans = svg_spans(body)
    stats = {"hex": 0, "alpha": 0, "heat": 0}
    miss = {}

    def repl(m):
        # ① 8 位 hex（标签胶囊的底色/描边）
        if m.group(1):
            base = "#" + m.group(1).lower()
            tok = ALPHA_BASE.get(base)
            if tok is None:
                miss[m.group(0)] = miss.get(m.group(0), 0) + 1
                return m.group(0)
            pct = math.ceil(int(m.group(2), 16) / 255 * 100)
            stats["alpha"] += 1
            return f"color-mix(in oklch,{tok} {pct}%,transparent)"

        # ② 热力格：旧 rgba → 现模板的实色混色
        if m.group(4):
            key = f"{m.group(4)},{m.group(5)},{m.group(6)}"
            hit = HEAT_RGBA.get(key)
            if hit is None:
                miss[m.group(0)] = miss.get(m.group(0), 0) + 1
                return m.group(0)
            stats["heat"] += 1
            return f"color-mix(in oklch, {hit[0]} 42%, {hit[1]})"

        # ③ 普通 hex
        h = "#" + m.group(3).lower()
        i = m.start()
        if h == "#58a6ff":                      # 一色两职：图层色 vs 强调色
            tag, le = tag_at(body, i)
            nxt = body[le + 1:le + 24] if le != -1 else ""
            lab = nxt.split("<", 1)[0].strip()
            if "class='tag'" in tag or "stroke-dasharray" in tag:
                stats["hex"] += 1
                return "var(--actual)"
            if lab in ("PEG 1", "名单中位(日涨跌)"):
                stats["hex"] += 1
                return "var(--actual)"
            stats["hex"] += 1
            return ("var(--series-4)" if "半导体" in chunk_of(body, spans, i)
                    else "var(--actual)")
        tok = TOKEN.get(h)
        if tok is None:
            tok = gauge_token(h)          # 温度插值色（旧 score_color/score_ink）
        if tok is None:
            miss[h] = miss.get(h, 0) + 1
            return m.group(0)
        if h == "#e6edf3":                      # 热力格里的数字用卡片色压底
            tag, le = tag_at(body, i)
            nxt = body[le + 1:le + 24] if le != -1 else ""
            lab = nxt.split("<", 1)[0].strip()
            if NUM_PCT.match(lab):
                tok = "var(--card)"
        stats["hex"] += 1
        return tok

    return COLOR_RE.sub(repl, body), stats, miss


def reskin(path, write=False):
    src = open(path, encoding="utf-8").read()
    name = os.path.basename(path)
    if MARK in src:
        return name, "skip", None, None

    # ---- 1. 页内 CSS 换成 theme.css + 现模板 CSS
    m = re.search(r"<style>.*?</style>", src, re.S)
    if not m:
        return name, "no <style>", None, None
    head = src[:m.start()] + f"<style>{THEME_CSS}</style><style>{PAGE_CSS}</style>" + src[m.end():]

    # ---- 2. color-scheme（深色模式下的表单/滚动条），与现模板一致
    if 'name="color-scheme"' not in head:
        head = head.replace(
            '<meta name="viewport" content="width=device-width,initial-scale=1">',
            '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
            '<meta name="color-scheme" content="light dark">', 1)

    # ---- 3. 明暗开关脚本
    if MARK not in head:
        head = head.replace("</head>", f"<script>{THEME_JS}</script></head>", 1)

    # ---- 4. 正文配色 token 化（只动 <body> 之后，绝不碰 theme.css 里的色板）
    cut = head.index("<body>")
    body, stats, miss = recolor(head[cut:])
    out = head[:cut] + body

    # ---- 5. 自检：除色值外，<body> 必须逐字相同（换肤不许动数据）
    #     只比正文：head 的 CSS 本来就要整套换掉。颜色写法先抹成占位符再比。
    before = normalized(src[src.index("<body>"):])
    after = normalized(out[out.index("<body>"):])
    if before != after:
        k = next((i for i, (a, b) in enumerate(zip(before, after)) if a != b), min(len(before), len(after)))
        return name, (f"正文不一致（第 {k} 字节）："
                      f"{before[max(0, k - 40):k + 40]!r} → {after[max(0, k - 40):k + 40]!r}，不写"), None, None

    # ---- 6. 顶栏明暗开关（放在对账之后：它确实是正文里新增的一个元素）
    #     判据不能用 "theme-toggle"：theme.css 里本来就有 .theme-toggle 选择器。
    if 'class="theme-toggle"' not in out:
        out = out.replace('</div><div class="prog">',
                          THEME_BTN + '</div><div class="prog">', 1)

    if write:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(out)
    return name, "ok", stats, miss


def main():
    argv = sys.argv[1:]
    write = "--write" in argv
    days = [a for a in argv if re.fullmatch(r"\d{8}", a)]
    paths = ([os.path.join(DOCS, f"{d}.html") for d in days] if days else
             sorted(glob.glob(os.path.join(DOCS, "20*.html"))))

    total = {"hex": 0, "alpha": 0, "heat": 0}
    allmiss, done, skipped = {}, [], []
    for p in paths:
        name, status, stats, miss = reskin(p, write=write)
        if status == "ok":
            done.append(name)
            for k in total:
                total[k] += stats[k]
            for k, v in (miss or {}).items():
                allmiss[k] = allmiss.get(k, 0) + v
            print(f"  {name}  hex {stats['hex']:4d} · alpha {stats['alpha']:3d} · 热力格 {stats['heat']:3d}")
        elif status == "skip":
            skipped.append(name)
        else:
            print(f"!! {name}: {status}")

    verb = "换肤" if write else "可换肤（体检，未写盘）"
    print(f"\n{verb} {len(done)} 页 · 已是最新主题跳过 {len(skipped)} 页"
          f" · hex {total['hex']} · alpha {total['alpha']} · 热力格 {total['heat']}")
    if allmiss:
        print("没对上的色值（原样保留，需要人工看一眼）：")
        for k, v in sorted(allmiss.items(), key=lambda kv: -kv[1]):
            print(f"  {v:5d}  {k}")
    if not write:
        print("\n加 --write 才会写盘：python scripts/reskin_pages.py --write")


if __name__ == "__main__":
    main()
