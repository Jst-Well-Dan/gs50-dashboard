# 现状说明（2026-12-01）

这份文件回答一个问题：**这套东西现在到底靠哪些东西在跑、哪一环容易坏、坏了怎么看出来。**
要动手的命令在 [`deploy/README.md`](deploy/README.md)；口径与算法在 [`README.md`](README.md)。

---

## 1. 一句话现状

调度在**自己的服务器**（2 个 systemd timer），页面托管在 **GitHub Pages**（`main` / `docs`）；
数据来自 **4 个外部源**，其中 **Yahoo 对服务器出口 IP 硬限流**，所以港股共识改由 **GitHub Actions** 抓、
以**仓库内快照**的形式发给服务器。除此之外全部正常。

```
                 ┌────────────── GitHub Actions ──────────────┐
   03:00 CST ────▶ │ hk-consensus.yml  拉 Yahoo 港股共识 13 家 │ ──┐
                 └────────────────────────────────────────────┘   │  commit
                                                                  ▼
  ┌─── 服务器 117.72.111.211（deploy@/opt/gs50-dashboard） ──▶ data/hk_consensus/*.json
  │        gs50-daily.timer   Mon-Fri 17:00–21:40 每 20 分钟心跳（gate 只放 1 次真跑）
  │             └─ run_daily.sh → run_daily.py <day> --require-today
  │        gs50-weekly.timer  Sat 18:00（A 股共识全刷，官方端点 ≈41 分钟）
  │                                     │
  │                                     └─ git push docs/ ──▶ GitHub Pages
  └── 本机（可选）python scripts/fetch_hk.py --consensus-only --publish
```

---

## 2. 自动调度：只有 3 条

| 调度 | 时间 | 入口 | 干什么 |
|---|---|---|---|
| `gs50-daily.timer`（服务器） | Mon–Fri **17:00–21:40 每 20 分钟**，共 15 次心跳 | `deploy/run_daily.sh` | gate 挑出「盘后包已发但页面还缺」的那天，跑完整流水线 → push `docs/` |
| `gs50-weekly.timer`（服务器） | Sat **18:00** | `deploy/run_weekly.sh` | A 股共识全刷（官方 `report_rc` 41 家 ≈41 分钟）→ 重出最近一期 |
| `hk-consensus.yml`（GitHub Actions） | 每天 **03:00 CST**（`0 19 * * *` UTC）+ 手动 | — | 拉 Yahoo 港股共识 → 写 `data/hk_consensus/` → commit/push |

另外两个 workflow **只剩手动触发**（`daily.yml`、`weekly-consensus.yml`），是服务器挂掉时的应急通道。

> **gate 的判据**：往前看 5 个日历日，挑「`http://www.tdx.com.cn/.../g4day/<day>.zip` 返回 200」且
> `docs/data/<day>.json` 不存在的最晚一天。注意盘后包不存在时返回的是 **301 而不是 404**。
> 页面已经出过的那天，后续心跳 ~10 秒退出（`最近 5 天都没有待出的页面 → 跳过`）。

---

## 3. 数据源与凭证

| 源 | 用在哪 | 端点 | 凭证 | 现状 |
|---|---|---|---|---|
| 通达信盘后包 | 全市场截面、gate 判据 | `http://www.tdx.com.cn`（**只通 80，443 握手失败**） | 无 | ✅ |
| 腾讯行情/日线 | A 股快照、港股兜底日线、K 线 | `qt.gtimg.cn` / `web.ifzq.gtimg.cn` | 无 | ✅ |
| tushare **官方** | A 股共识 `report_rc`、`daily_basic`、港股日线 | `api.waditu.com` | `.env` 的 `tushare_token`（**56 位**） | ✅ |
| ~~tushare 镜像~~ | ~~日常共识、daily_basic 快兜~~ | ~~`tl.kaixin8.top`~~ | ~~47 位 `tsr_` key~~ | ❌ **2026-12 停用**：key 过期 + 盘后池子爆 |
| Yahoo（yfinance） | 港股 13 家 FY0/FY1 共识 EPS、汇率 | `query1/query2.finance.yahoo.com` | 无 | ⚠️ **服务器出口 IP 被硬 429**；GHA 可拉 |

**A 股共识**：日常只按 `.cache/consensus/`（41 家齐）重算，**不联网**——官方 `report_rc` 硬限 1 次/分钟，
全刷要 41 分钟，所以放周六。缓存窗口 190 天，研报按季度更新，够用。

**港股共识**：来源三级回退，取最新一份：

```
.cache/hk_consensus/<code>.json   →   data/hk_consensus/<code>.json（仓库快照）  →   Yahoo
        跑出来的缓存                       GHA / 本机 publish 的结果                  只在前两者过期时才试
```

`FRESH_DAYS = 3`：3 天内直接用，不打网络；Yahoo 一旦返回 429，**本轮剩余 12 家直接跳过**
（以前是 13 家各等 25 秒 ≈ 18 分钟白等）。

---

## 4. 已知限制（都是刻意的取舍，不是待办）

| 限制 | 为什么这么办 | 后果 / 怎么看出来 |
|---|---|---|
| Yahoo 对服务器出口 IP 429 | 代理只是把问题推给另一个 IP；共识是慢变量，不需要每天拉 | 页面正文写「港股 n/13 家，共识快照 YYYYMMDD」，快照会变旧但**不会变空** |
| tushare `hk_daily` 降到 **1 次/分钟**（2026-12 起，本账号积分掉了） | 13 家 × 最多 3 段 = 39 次调用，等不起 | 本轮**首家失败即整体退腾讯 `hkfqkline`**（0.3 秒/家）；日志出现 `↺ hk_daily 本轮不再试` 就是这条。⚠️ **2026-12-01~04 页面全丢就是它**：退避 61 秒 × 8 次 → 一轮 5 小时 → 撞 `TimeoutStartSec=5400` 被杀 |
| GHA 的 `schedule` 在本账号不靠谱（实测每天 0–1 次、晚几小时） | 历史包袱，改 cron 治不好 | 共识最多晚一天刷新；急用 `gh workflow run hk-consensus.yml` |
| 服务器上手动 `git pull` 必须带 `GIT_SSH_COMMAND` | deploy key 不在默认路径 | 不加会报 `Please make sure you have the correct access rights and the repository exists`，**看着像权限问题其实不是** |
| 本机开 Clash TUN 时 SSH 连不上服务器 | TUN 把目标端口 22 静默黑洞（github:22 / bitbucket:22 同样不通，443 正常） | 关 TUN 或加 `IP-CIDR,117.72.111.211/32,DIRECT`；关 TUN 后本机 `git push` 要显式 `-c http.proxy=http://127.0.0.1:7897` |
| 汇率取不到就用常量（CNY 1.18 / USD 7.78） | Yahoo 429 时 `CNYHKD=X` 也拉不到 | 对 PE 影响 <1%（2026-11-30 实测真实值 1.1748） |
| `data/` 日频数据不入库 | 体积大（mkt 单日 ~600 KB），页面已把结论固化 | 服务器上才有全量 `data/`；换机器要重新回补 |
| 历史页「每日一份，永不覆盖」 | 快照应等于发布时原文 | 见下一节的缺口 |

---

## 5. 历史缺口（明确不补）

**`docs/20261109.html` ~ `docs/20261129.html` 这 15 期的分层 PE / PEG 图上没有港股点。**
原因：11-09 调度搬到服务器那天起，Yahoo 共识全部 429，`data/hk/*.csv` 里根本没有 `pe_ntm` 列。
现在共识已经有了（`data/hk_consensus/`），但**没有重出这批页面**——重出会按今天的共识和最新数据重算，
破坏「每日一份永不覆盖」。`20261130` 是唯一例外（它是最近一期，已单独重出并补上港股点）。

要补的话命令是现成的：`python scripts/fetch_hk.py <day> --recompute-pe` 补 `pe_ntm`，
再 `build_gs50_dashboard.py <day>` 重出——但这是**改写历史**，需要明确同意。

---

## 6. 数据新鲜度怎么读

| 位置 | 内容 | 新鲜度语义 |
|---|---|---|
| `data/mkt/<day>.csv` | 全市场截面（成交额/涨跌停） | 一天一份，缺失 = 那天没有盘后包 |
| `data/quote/<day>.csv` | 54 家快照（市值/换手/PE_TTM） | 腾讯实时优先，日期对不上改走 tushare `daily_basic` |
| `data/kline/daily.csv` | 前复权日线 ~250 根 | 每次 `theme_data.py kline` 覆盖刷新 |
| `data/consensus/<day>.csv` | A 股共识 NTM（41 家） | 由 `.cache/consensus/` 重算；缓存 190 天窗口 |
| `data/hk/<day>.csv` | 港股 13 家（价/量/PE_TTM/PE_NTM） | 只在当天落盘；`pe_ntm` 依赖共识是否拉到 |
| `data/hk_consensus/*.json` | 港股共识快照（13 份，**入库**） | GHA 每天刷；文件里的 `cons_date` 就是口径日 |
| `docs/data/<day>.json` | 每日摘要 <1 KB（温度/中位/超额/层间） | `built` 字段 = 出页时刻 |

页面里凡是「共识快照 YYYYMMDD」的字样，指的都是这份共识的**数据日**，不是页面日期。

### 分源状态 `docs/status.json`（机器可读，随页面发布）

`python scripts/build_status.py`（`build_archive.py` 每次归档时顺带跑）生成
`docs/status.json`：`generated_at`（ISO，`Asia/Shanghai`）、`data_day`、`overall_status`，
以及每个源的 `latest_data_date` / `status` / `reason_code` / `reason`（固定词表脱敏，不带异常原文和路径）。

| 源 | 频率 | 状态口径 |
|---|---|---|
| `tdx_mkt_package` / `a_share_quote` / `a_share_kline` / `hk_quote` | 日频（交易日） | 产物日期 = 数据日 → `success`；只有更早的 → `degraded`（按建页实际退回的那份报日期，不拿页面日期冒充）；无产物 → `missing`；产物存在但不可读/为空 → `failed` |
| `hk_kline` | 日频（港股交易日）+ 30 天全量校正 | 按**港交所日历**（`scripts/hk_calendar.py`，半日市算交易日、A/H 休市分开）核应有交易日：齐至应有交易日且无内部缺口 → `success`（数据日是港股休市日时齐至上一港股交易日即成功）；尾部缺口 → `degraded/lagging`，内部缺口 → `degraded/gaps_present`，全员备用接管 → `degraded/fallback_channel`，日历未覆盖年份 → `degraded/calendar_unknown`。`detail` 透出 `codes_at_expected`/13、`internal_gaps`（码日）、`tail_missing_codes`、`suspended_with_evidence_code_days`（兼容旧名 `suspended_or_no_trade_code_days` 同值）、`suspension_evidence_present`、`channels`/`primary_failed_codes`/`fallback_codes`（源自 `data/hk/kline.meta.json` sidecar，日期口径仍以 `kline.csv` 本身为准）。停牌只认可靠证据文件 `data/hk/suspensions.json`（HKEX 停牌公告记录，格式见脚本注释）：仅凭单股无 bar 不认定停牌、无证据缺 bar 按未核实缺口降级 |
| `a_consensus` | 周刷 + 日常缓存重算 | 齐至数据日也只标 `cached`（不是当日新拉）；覆盖不齐 → `degraded` |
| `hk_consensus` | GHA 日刷仓库快照，3 天新鲜窗 | 窗内 → `cached`；最旧快照超窗 → `degraded` |
| `em_board_baseline` | 静态手动 | 只报可验证的完整性，`latest_data_date` 为 `null`（基线没有日期字段） |

整体状态：关键源（盘后包/快照）缺失或失败 → `failed`；任一日频源滞后/缺失 → `degraded`；查不出数据日 → `unknown`。
生成只读本地产物、不联网、不读 `.env`，关掉网络也能复核。发布门禁：写出后回读校验（可解析、`generated_at` 带时区、`data_day` 与最新页面摘要日一致、八源齐全、success 的日期必须等于数据日——`hk_kline` 例外：按同一本港交所日历复核齐至应有交易日、且 detail 无缺口——无敏感信息形态文本），校验不过删本轮文件并让 `build_archive` 非零退出，本轮不提交发布，不拿旧文件冒充；但校验通过、源内容本身 `degraded`/`failed` 时照常发布（那是对外的异常信号）。手动复核：`python scripts/build_status.py --check`。发布侧无需改调度：`deploy/run_daily.sh`、`run_weekly.sh` 与 GHA 都是 `git add -A docs`，`status.json` 随页面一起提交。

### 港股日线每日增量与周期全量校正（`hk_kline`）

背景：旧逻辑「表尾 5 天内不重拉」让日线停在 12-21 而页面靠当日快照照常出页，12-22/23/24 三个港股交易日（24 日半日市）的缺口一直没人补、状态里也看不出来。现在的口径：

- `run_daily.py` 每天步调用 `build_hk_kline.py <day>`（不再有 STALE 跳过；`--hk-full` 可强制全量）。增量优先复用当天 `fetch_hk` 已落盘的同口径原始日线（`data/hk/raw_daily/<code>.csv`，拼快照之前存的源序列），通过衔接校验才用；否则 tushare `hk_daily` 主源、腾讯兜底拉原始 bar，收益在源序列内计算，**绝不拼当日快照**。按 `(hk_code,date)` 去重幂等合并、原子写表；逐股失败保旧行，一只不剩才非零退出且不写文件；新旧 pct 大面积冲突（口径不一致）整股拒绝合并并留痕。
- 距上次全量 >30 天（或无表/无 meta/显式 `--full`）自动升级为周期全量校正：深拉重算后安全合并（拉不到的股票保留旧行，不丢历史）。
- 每次成功写表同时写 `data/hk/kline.meta.json`：模式、逐股通道（主源失败/备用接管/缓存复用）、缺口前后计数、冲突数，供 `status.json` 透出（meta 不入库、不发布）。
- 缺口判定：内部缺口 = 存量区间内的应有交易日缺 bar；尾部缺口 = 未齐至应有交易日；停牌只有证据文件 `data/hk/suspensions.json` 明示（HKEX 公告记录）时才单列、不算缺口——仅凭「某股无 bar、其余股齐全」或源序列跨越该日**不能**认定停牌，无证据一律按未核实缺口计数降级，防止静默成功；日历未覆盖年份只标未知。证据文件不入库，缺失即空证据（安全方向）。

**生产回补（合并发布后在服务器上一次性执行，本地 clone 没有 `data/hk/kline.csv`，不要拿本机样本顶替）：**

```bash
cd /opt/gs50-dashboard && git pull
cp data/hk/kline.csv data/hk/kline.csv.bak-$(date +%Y%m%d)   # 回滚锚点
python scripts/build_hk_kline.py $(date +%Y%m%d) --full       # 或 run_daily --hk-full 当日那跑自动带全量
python scripts/build_status.py --check                       # 发布校验
curl -s https://jst-well-dan.github.io/gs50-dashboard/status.json | grep -A3 hk_kline
```

预期：日志显示「尾部 39→0（码日），内部 →0」，`status.json` 的 `hk_kline` 为 `success` 且 `codes_at_expected=13/13`（若当日触发备用接管，`channels/fallback_codes` 可见某几家走腾讯）。

**回滚：** 代码回滚 = revert 本次提交并随下一轮 `git pull` 生效（`.gitignore` 未动、`data/` 不入库，服务器数据文件不受 git 回滚影响）；数据回滚 = 用上面的 `.bak` 覆盖 `data/hk/kline.csv`、删 `data/hk/kline.meta.json` 后重跑 `build_status.py`（状态会如实回到补洞前，不冒充）。页面无需重出：`docs/` 是按日快照，回补日线只影响之后生成的归档页港股中位序列。
⚠️ 本地 clone 不含 `data/` 日频产物，在 clone 里生成会如实显示 `missing`——不要把该样本当生产状态发布；
生产机（server/GHA cache）带全量 `data/` 首跑即重生成真实状态。演练：`python -m unittest discover -s tests -v`。
港交所日历内嵌表覆盖 2025–2027 年（`scripts/hk_calendar.py`，源自 HKEX **证券市场**假期官方通告——2025: CT/063/24（17/05/2024）、2026: CT/075/25（02/06/2025）、2027: CT/077/26（01/06/2026），逐项核对无误；不是互联互通开放日口径，南向关闭日（内地节假日）港股仍是交易日）：**2028 年开始前必须按新一年 HKEX 证券市场通告续表**，否则 `hk_kline` 会如实降级为 `calendar_unknown`（不误判缺口，但也不冒充成功）。来源链接见 `hk_calendar.py` 文件头。

---

## 7. 坏了先看哪里

```bash
# 服务器（deploy@117.72.111.211，密钥 jd_qing_liang_yun.pem）
systemctl list-timers 'gs50-*' --all                     # 下一次 / 上一次
journalctl -u gs50-daily -n 200 --no-pager -o cat | grep -E '!!|✗|共识|exit=' 
journalctl -u gs50-weekly --since '14 days ago' | tail -30

# 港股共识到底有没有
ls data/hk_consensus | wc -l && cat data/hk_consensus/00700.json
curl -s -o /dev/null -m 15 -w '%{http_code}\n' https://query1.finance.yahoo.com/v8/finance/chart/0700.HK   # 429 = 被限

# GitHub Actions 那条
gh run list --workflow=hk-consensus.yml --limit 3
gh workflow run hk-consensus.yml                          # 手动补一次
```

| 日志/现象 | 含义 | 处置 |
|---|---|---|
| `最近 5 天都没有待出的页面 → 跳过` | 非交易日，或盘后包没发 | 正常，等下一次心跳 |
| `上一轮还在跑 → 本次跳过` | `flock` 防重入 | 正常 |
| `✗ 共识 00700 Yahoo 限速（出口 IP 429）` | Yahoo 限流 | 正常（有仓库快照兜底）；要最新数据就 dispatch GHA |
| `!! 缓存里算不出共识的 n/41 家` | `.cache/consensus/` 缺片 | `systemctl start gs50-weekly` 全刷（≈41 分钟） |
| `!! 港股共识缺失 13/13 家` | 快照和缓存都没有 | 先跑 `gh workflow run hk-consensus.yml`，再 `git pull` |
| 心跳在 18:30 前后空转、日志 `xxx.zip → 200ERR` | curl 打出 200 后 body 超时退出，`\|\| echo ERR` 把状态码拼成了 `200ERR`，gate 当成「没发布」 | 已在 `run_daily.sh` / `daily.yml` 里 `code=${code%ERR}` 修掉 |
| 一天的心跳全是 `→ 要出 xxx` 但从没 `已 push`，`systemctl status gs50-daily` 显示 `activating` 超过 90 分钟 | 港股日线那步卡住（见上面 `hk_daily` 降频），systemd 到 `TimeoutStartSec=5400` 强杀 | 看 `journalctl -u gs50-daily -o cat \| grep -c "hk_daily"`；修好后单期 ≈ 2.5 分钟 |
| 页面港股一家都没有 | 上面三条中任意一条 | 同上；正文「港股 n/13 家」会先露出来 |

---

## 8. 最近两周改了什么（2026-11-30 ~ 12-01）

| commit | 内容 |
|---|---|
| `4dfe62c` | 分层 PE 图：港股缺 NTM 共识时退到 `PE_TTM` 画点 + 图上注明；`fetch_hk` 共识失败打 `!!` 汇总 |
| `751d240` | 收编 `scripts/reskin_pages.py`（历史页换肤只换样式、不动数字） |
| `cd55f5a` | PEG 图纳入港股（空心点，增速 = 下财年/本财年 EPS） |
| `231da0a` | **砍掉 tushare 镜像端点**，只走官方；日常 A 股共识改 `--offline` 按缓存重算 |
| `e3c8a28` | 港股共识快照进仓库（`data/hk_consensus/`）+ 429 快速失败；新增 `--consensus-only/--publish` |
| `d3a145e` | 新增 `hk-consensus.yml`：港股共识改由 GHA 抓 |
| `04e4a4e` | 新增 `--recompute-pe`：历史日事后补共识、按已落盘的价/市值补算 `pe_ntm` |
| `45bd50c` | 重出 `20261130`（港股 13/13，空心点 9 个；`docs/data/20261130.json` 除 `built` 外逐字不变） |

---

## 9. 文件地图

```
scripts/run_daily.py            唯一入口（抓数 → 出页 → 归档）
scripts/theme_data.py           盘后包 / 快照 / 日线 / 港股行情
scripts/fetch_consensus.py      A 股共识（官方 report_rc，--offline 只按缓存重算）
scripts/fetch_hk.py             港股 13 家（行情/日线/共识；--consensus-only / --publish / --recompute-pe）
scripts/tushare_client.py       tushare 官方端点客户端（限速 + 重试）
scripts/build_gs50_dashboard.py 出单日页面（--out / --summary）
scripts/build_archive.py        归档页 + 首页门厅
scripts/reskin_pages.py         历史页换肤（只换样式，不动数据）
data/hk_consensus/*.json        港股共识快照（入库，GHA 刷新）
deploy/run_daily.sh             每日流水线 + gate + commit/push
deploy/run_weekly.sh            A 股共识周刷
deploy/systemd/                 gs50-daily / gs50-weekly 的 unit 与 timer
.github/workflows/              daily（手动）/ weekly-consensus（手动）/ hk-consensus（每天 03:00）
docs/                           Pages 源目录：<day>.html + data/<day>.json + archive + index
```

服务器上的目录结构、密钥位置、unit 名、排错命令，见 [`deploy/README.md`](deploy/README.md)。
