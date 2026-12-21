# 台北股市分析器 — 給 Claude 的專案速覽

> 這是給任何 Claude 帳號 / 版本進到此專案時**先讀的檔案**。
> 內容不會自動同步 git — 手動維護，更新時記錄 `## 變更紀錄`。

---

## 1. 一句話

Streamlit + Telegram 台股每日推播系統。GitHub Actions 每天 08:30 台北時間跑選股 + 推 TG，13:30 掃 MA10 停損。

---

## 2. 使用者是誰、期待什麼互動風格

- **郭祐均**（tc8@mjauto.com.tw），InkNote AI 台灣區推廣成員
- **繁體中文回答**、產出要**可上呈** / **可帶走**（不是消耗性的對話而已）
- 慣用 **markdown 表格 + 段落 emoji 分區**表達複雜資訊
- 討論改動前**先分析證據**、**列選項 + trade-off**、**給推薦**，取得同意再改
- **不要**擅自加測試 / 建 md 文件 / 過度重構 — 除非明確要求
- 改完必 commit + push（含詳細 commit message）；rebase 衝突用 fetch+rebase 標準流程

---

## 3. 系統架構

```
使用者 → Streamlit Web (app.py, port 8501)   ← 本機開發 + 手動查詢
        │
        ├─ 讀 8 個 SQLite DB (data/*.db)
        ├─ 呼叫 analyzer/* 各模組
        └─ 顯示選股 / 回測 / 診斷 / Track Record

雲端 GH Actions ─┬─ 08:30 daily-tg-report.yml   → scripts/send_daily_report.py → TG
                ├─ 13:30 midday-stop-alert.yml → scripts/midday_stop_alert.py  → TG (私人)
                └─ 每月 1 日 14:30 monthly-ga-review.yml → scripts/monthly_ga_review.py → TG (私人)
                   （月頻用 GH 內建 schedule，延遲無所謂）

觸發源：cron-job.org 打 GH API workflow_dispatch（非 GH 內建 schedule，因後者延遲 4-6 小時）
```

---

## 4. 資料庫（`data/*.db`）

| DB | 用途 | 更新方式 |
|----|-----|--------|
| `ohlcv.db` (92 MB) | 全台股 K 線快取 | `price_cache.bulk_prepare()`, yfinance |
| `realbacktest.db` | 實盤回測 sessions + holdings（Track Record 主表）；`small_position` 表 = 小資 20 萬帳戶 | daily 08:30 auto_lock + midday 13:30 stop |
| `signal_panel.db` | 每日完整評分快照（GA 資料源）+ `ga_runs` 月度提案紀錄 | daily 08:30 寫入、monthly GA 寫 ga_runs；保留 400 天 |
| `etf.db` | 5 檔主動式 ETF holdings（00981A, 00991A, 00982A, 00992A, 00980A）| MoneyDJ 每日抓 |
| `industry.db` | TWSE 產業分類 | 週更 |
| `disposal_history.db` | 處置股歷史（TWSE punish API）| daily snapshot |
| `shareholders.db` | TDCC 籌碼分布（Level 2/3 小散戶）| 週更 |
| `margin_history.db` | 融資融券 | 舊資料 |
| `broker_history.db` | 券商分點（未使用主流程）| 舊資料 |

**持久化**：realbacktest / disposal_history / etf / shareholders / industry / signal_panel 這 6 個 workflow 會 commit 回 repo（`.gitignore` 白名單），其他不進 git。

---

## 5. 核心模組地圖

**入口點**：
- `app.py` — Streamlit UI（今日選股 / 回測 / 診斷 / Track Record 儀表板）
- `scripts/send_daily_report.py` — GH Actions 08:30 daily 入口
- `scripts/midday_stop_alert.py` — GH Actions 13:30 停損入口

**分析核心**（`analyzer/`）：
- `screener.py` — 選股主邏輯（scoring loop, 8-worker 平行）
- `diagnosis.py` — 單檔完整診斷（多維度 score / entry_zone / stop / target / R:R）
- `tiebreaker.py` — 9 維度加分（A-I：爆量突破 / 法人 / 動能 / 不過熱 / 甜蜜起漲 / 融券軋空 / ETF 動向 / 籌碼集中）
- `backtest_filter.py` — 5 層過濾 + regime 偵測（bull / weak_bull / sideways / weak_bear / bear）
- `daily_report.py` — 組 TG 報告（所有 section 拼裝）
- `realbacktest.py` — Track Record + auto_lock + auto_close + MA10 停損
- `signal_panel.py` — 每日評分快照（GA 用）
- `ga_optimizer.py` — 月度遺傳演算法策略檢查（只提案）
- `small_account.py` — 小資零股波段 20 萬帳戶
- `integrity.py` — 每日資料新鮮度守門 + 實盤／模擬選股比對（只回報、不阻擋）

**資料抓取**（`analyzer/`）：
- `price_cache.py` — K 線 yfinance + DB 快取
- `etf.py` / `etf_scraper.py` — 主動式 ETF holdings（MoneyDJ）
- `us_market.py` — 美股指標 + `overnight_gap_risk()`
- `disposal.py` — 處置股（TWSE punish OpenAPI）
- `shareholders.py` — 籌碼分布（TDCC）
- `institutional.py` / `margin.py` — 三大法人 / 融資券

**規則模組**（`analyzer/schools/`）：
- `chu_chia_hung.py` — 朱家泓派（含 `stop_levels` MA10 停損）
- `chip.py` — 籌碼派
- `base.py` — 共用 base class

---

## 6. 重要交易邏輯（近期演進）

### 2026-08-04 起：**Tier1 三層改善**（backtest_filter.py + us_market.py + screener.py）

依 07-04~08-03 近月分析（勝率 30%、累計 -32 萬）診斷出三個結構性問題並修正：

**1C. 弱多頭 / 弱空頭 regime**（原本只有 3 種 regime, 現 5 種）
```
bull:      allow_long=True,  allow_short=False, capital=1.0  (gap>=3 且 close>=ma20)
weak_bull: allow_long=False, allow_short=True,  capital=0.7  (gap>=3 但 close<ma20 - 回檔)
sideways:  allow_long=True,  allow_short=True,  capital=0.5  (|gap|<3)
weak_bear: allow_long=True,  allow_short=False, capital=0.7  (gap<=-3 但 close>ma20 - 反彈)
bear:      allow_long=False, allow_short=True,  capital=1.0  (gap<=-3 且 close<=ma20)
```

**2B. US overnight gap-down 風險** (`us_market.overnight_gap_risk()`)
- SOX ≤ -2% 或 SPX ≤ -2% 或 VIX ≥ 30 → **high** → 完全 skip 做多
- SOX ≤ -1% 或 SPX ≤ -1% 或 VIX ≥ 25 → **medium** → 做多資金 × 0.5

**3. min_score 門檻**（screener.screen）
- `min_score_long=85` / `min_score_short=-85`
- top_n 從 5 → 4（品質優於數量）

### 2026-08-05 起：**Track Record 重置**（realbacktest.py）
- `TRACK_RESET_DATE = "2026-08-05"`
- `TRACK_RESET_CAPITAL = 1_000_000`
- 所有 KPI / 資金配置只算 `lock_date >= TRACK_RESET_DATE` 的 sessions
- 之前的 sessions 保留 DB 但不進計算（見 `performance.py` 各函式的 `since` 參數）

### 2026-08-27：**平行化 scoring loop**（screener.py）
- `ThreadPoolExecutor(max_workers=8)`
- 每檔 `fut.result(timeout=60)` hard timeout
- 300 檔從 3 分 → ~30 秒

### 2026-09-03 起：**出場邏輯改造（A）+ score 解飽和（C）**

依 08-05~09-03 重置後 N=35 檢討（毛勝率 37.1%、毛期望 -0.47%/筆、**含成本淨 -7.63%**）。
關鍵診斷：**勝率不是主症狀** —— 37% 對「突破 + 技術停損」是正常值，病在盈虧比與成本。

| 診斷 | 數據 |
|-----|-----|
| 盈虧比 R | 1.354（毛）/ 1.163（淨）｜打平需 1.692 / 1.916 |
| 損益兩平勝率 | 42.5%（毛）/ **46.2%（淨）** vs 實際 34.3% → 缺口 -11.9 pp |
| 交易成本 | **0.62%/筆**，總計 -62,095 = 毛虧損的 **4.4 倍**；年化拖累 ≈ 31% |
| 獲利單撞天花板 | 13 筆中 8 筆（62%）；前 4 大贏家 3 筆是被行事曆殺掉的 |
| score 觸頂 | \|score\|=100 佔 **51%**，期望 -1.07%；85-94 那群 +0.64% |

**A. 出場：MA 移動停利為主，日曆降為安全網**
- `backtest_filter.recommended_hold_days` 語意改為「**最長持有上限**」：3/7/10 → **10/20/30** 交易日
- `backtest_filter.check_technical_stop` 加**獲利分層收緊**（新增 `TRAIL_TIGHTEN_PCT = 10.0`）
  ```
  未實現獲利 <  10% → 跌破/突破 MA10 出場（寬，容忍拉回，讓贏家跑）
  未實現獲利 >= 10% → 改用 MA5（緊，鎖住趨勢末端利潤）
  ```
- `realbacktest._close_if_fully_exited()` 新增：持股全出場即標記 session `closed`
  → **必要**，因 `track_record()` 只算 closed sessions，否則 P&L 卡在 open 不進 KPI
- `auto_close_expired()` 降為「清殭屍部位」，並在迴圈開頭先呼叫 `_close_if_fully_exited`

**C. score 解飽和（僅影響排序，門檻語意不變）**
- `diagnosis.Diagnosis` 新增 `raw_score`（未截斷，可超 ±100）；`score` 仍截斷在 ±100
- `screener` records 加 `原始分數` 欄；4 處排序改 `by=["原始分數","Tiebreak"]`
- **`min_score_long/short` 門檻仍用截斷後的 `分數`** → 85 還是 85，不必重新校準

⚠️ **尚未處理**（檢討時列出但當時決定不動）：
- 交易成本未進入任何決策（**最大單一問題**，A 只間接降低換手）
  → 12-21 實測：成本已降到毛利的 25%，扣成本 R:R 驗證未通過，見 12-21 段落
- 做空淨虧損（long +0.24% vs short -0.55% 單位資金報酬，N=13 太小）
  → 12-21 拆解：已反轉（09-22 起空 +3.54% / 多 +2.18%），但禁空令期間空單失效，見 12-21 段落
- 集中度：`per_stock = capital / top_n`，當日僅 1 檔時 all-in 100%

### 2026-09-17 起：**鎖單延到 09:08**（盤前試撮價防護）

**問題**：workflow 08:30 觸發時台股尚未開盤（09:00 開），`_live_entry_price()`
拿 MIS `current` 得到的是**盤前試撮參考價** —— 早盤委託未撮合時會被推到
漲跌停上限，並非真實成交價。

實測（08-05~09-03，N=38）：15 筆進出場價落在當日 OHLC 區間外，3 筆恰為
「前一日收盤 × 1.0999」= 漲停價。以當日開盤價修正後，淨績效
**-14.09% → -18.26%**（空單進場價虛高 → 虛增獲利，修正後三筆最大「獲利」
空單全變虧損）。

**修法**：
- `realbacktest.LIVE_PRICE_SAFE_TIME = 09:08`、`live_price_trustworthy()`
- `_live_entry_price()` 在 09:08 前**完全不呼叫** `live.quotes()`，改走
  price_cache / fallback
- `daily_report._wait_until_market_open()`：鎖單前 sleep 到 09:08
  （上限 `_MAX_LOCK_WAIT_MIN = 45` 分，超過則不等但明確警告）
- **報告本身仍 08:30 正常推出**，只有「鎖單」動作往後挪；私人 addendum
  因排在鎖單之後，會在 09:08 後才送達

**連動**：`daily-tg-report.yml` 的 timeout 必須放寬，否則會被誤砍
- job `timeout-minutes` 60 → **90**
- 「Run daily report sender」step 20 → **50**（近 10 次實測平均僅 2.2 分，
  但要容納最多 38 分鐘等待）
- retry step 維持 20（觸發時已過 09:08，不需再等）

### 2026-09-17：**TG 推送前健檢 + 資金曲線方法論修正**

**丁. `telegram_notify.preflight()`** — 唯讀，不發訊息。兩支 script 的
main() 在跑 screener（數分鐘）之前先呼叫，失敗即中止，避免白跑。
驗兩關（缺一不可 —— 09-17 的兩種失敗態各中一關）：
1. `getMe` → token 是否有效（401 = 已被 Telegram 撤銷）
2. `getChatAdministrators` → bot 是否為頻道管理員且 `can_post_messages`
   （token 有效但非管理員時，要到送出才會 403）

網路暫時性錯誤**不阻擋**（回 True + 警告），只有確定的憑證/權限問題才中止。

**乙. `performance.equity_curve()` 改日頻組合淨值**

舊做法用 session 報酬率逐筆 `cumprod()`，等同假設「全額押第 1 個 session
→ 結清 → 全額押第 2 個 → …」。但 session 是**並行**的（08-05~09-17 期間
平均 4.8 個同時在場、最高 10 個），依序複利把虧損放大約 2 倍：

| | 累積淨報酬 | 資金配置基準 |
|---|---:|---:|
| 舊（逐筆複利）| **-66.63%** | 33.4 萬 |
| 新（固定基準 + 逐日已實現損益）| **-28.22%** | **71.8 萬** |

新算法：把帳戶視為固定 `TRACK_RESET_CAPITAL` 的現金帳戶，每筆持股出場時
把該筆淨損益記入 → 真正的組合淨值曲線。

連動修正：`summary_kpis()` 的 `total_return_*` / `max_dd_*`，以及
`daily_report._section_capital_allocation()` 用 `total_return_net_pct`
推算的「當前基準資金」—— 那是每日建議部位大小的分母，先前被系統性低估。

⚠️ **Sharpe / Sortino / Profit Factor 不受此修正影響** —— 那些走
`risk_metrics()`，以逐筆持股報酬計算，不經過 `equity_curve()`。

### 2026-09-22：**R:R 分母改用「操作停損」（丙 的第一步）**

**問題**：`risk_reward` 的分母取 `stop_levels` 算出的**結構支撐**，
但 realbacktest 實際是用 **MA10 移動停利**出場
（`check_technical_stop()`，獲利 >=10% 收緊到 MA5）。兩者是不同的東西 ——
TG 上顯示的 R:R 不描述系統真正會做的事。

2454 實例（2026-09-21，收 5010）：

| 角色 | 價位 |
|---|---:|
| 進場區 | 4644~4648（MA5/MA10）|
| R:R 舊分母（結構支撐）| **3655**，風險 -21.3% |
| 系統實際出場 | MA10 ≈ **4644** |

**連帶效應**：目標價走「機械式 +5%」分支者（40 檔實測佔 **35%**，只在
創新高、上方無壓力時觸發）通過 R:R >= 1.5 的比率僅 **29%**，
而型態頸線分支是 **75%** —— 系統在結構性地丟棄自己最強的突破股。

**實測排除了「只換目標價」這條路**：把機械式那 14 檔改用 3xATR 投射，
通過數只從 4/14 變 5/14。分子調再高也救不回 21% 的分母。

**修法**（`diagnosis.py`）：
- 新增 `RR_ATR_FLOOR_MULT = 1.5`、`_rr_stop()`、欄位 `rr_stop` / `rr_stop_note`
- 操作停損 = `entry_ref -/+ max(MA10 距離, 1.5 x ATR14)`
  （進場區本身常就是 MA5/MA10，距離趨近 0 會讓 R:R 爆成無限大，故設下限）
- `risk_reward` 分母改用 `rr_stop`；中立 stance 或無 ATR 時退回結構停損
- `daily_report` 顯示的「停損」同步改用 `rr_stop`

**門檻重新校準**：`MIN_RR` **1.5 → 1.8**（`daily_report.py`，硬過濾與文案
都改吃這個常數）。分母變小後 R:R 中位數由 ~1.56 升到 2.38，沿用 1.5 會讓
通過率衝到 80%、等於沒過濾。40 檔實測：

| 門檻 | 整體 | 機械式分支 | 其他分支 | 分支落差 |
|---:|---:|---:|---:|---:|
| 1.5 | 80% | 86% | 77% | -9pp |
| **1.8** | **62%** | **57%** | **65%** | **8pp** |
| 2.0 | 55% | 36% | 65% | 29pp |
| 舊制 | 55% | 29% | 75% | **46pp** |

選 1.8：選擇性回到跟舊制相當，同時把分支歧視從 46pp 壓到 8pp。

**下一步（丙 的第二步，尚未做）**：目標價算法改 ATR / 前波漲幅投射。
分母修好後才量得出分子換算法的真實效果。

### 2026-09-22：**目標價改前波漲幅投射（丙 的第二步，完成）**

**問題**：目標價在「創新高、上方無壓力」時會退回機械式
「當日高點 x 1.05」—— 40 檔實測佔 **35%**，而且正好是動能最強那批。

**為什麼沒有用純 ATR 倍數投射**（原本考慮的方案之一）：
R:R 的分母已經是 `max(MA10 距離, 1.5 x ATR)`，實測 **65%** 的標的由
ATR 下限決定。若分子也用 `k x ATR`，R:R 會退化成接近固定的 `k/1.5`，
**過濾器變成常數、完全失去鑑別力**。分子必須用與波動度無關的結構量。

**採用量測波幅（measured move）**，也是朱家泓派量波幅的標準作法：
- `_normalize_pivots()` — `wave._find_pivots()` 是高低點各自獨立找再合併，
  會出現連續同型（2454 就有 H4345 → H3875）。先壓成 H/L 交替，
  連續同型取極值。
- `_measured_move()` — 由後往前找最後一組相鄰 (L,H)，波幅 `amp = H - L`；
  若該 H 之後有回檔低點 L2，以 L2 為投射基準，`target = base + amp`。空方對稱。
- 插在「型態頸線」之後、「機械式壓力」之前。
- `TARGET_ATR_MIN_MULT = 2.0` — 目標價最小距離 2xATR（只當下限，很少觸發；
  上限仍由 `diagnose()` 的 ±20% cap 控制）。

**2454 實例**（2026-09-21 收 5010）：

| | 舊 | 新 |
|---|---:|---:|
| 目標價 | 5286.8（= 當日高 5035 x 1.05）| **5490.0** |
| 依據 | 機械式 | 波幅 1060（4760-3700）自回檔低 4430 投射 |
| R:R | 1.98 | **2.62** |

（隔日 09-22 盤中高點 5480，與投射值 5490 幾乎重合。）

**40 檔實測效果**：

| 目標價來源 | 舊 | 新 |
|---|---:|---:|
| 型態頸線 | 20 | 20 |
| **前波幅度投射** | 0 | **6** |
| 機械式 +5%/fallback | **14** | **8** |
| 壓力/支撐價 | 6 | 6 |

`MIN_RR` 維持 **1.8**（2.0 的結果完全相同，無需再動）：

| 階段 | 整體通過 | 機械式分支 | 其他分支 | 分支落差 |
|---|---:|---:|---:|---:|
| 原始（1.5，結構停損）| 55% | 29% | 75% | **-46pp** |
| 乙之後（1.8，操作停損）| 62% | 57% | 65% | -8pp |
| **丙完成（1.8 + 前波投射）** | **70%** | **62%** | **72%** | **-9pp** |

鑑別力未退化：R:R 標準差 2.36、範圍 0.19~4.64、20 檔全部相異值。

### 2026-09-22：**上櫃股即時報價全壞 + 過期價格防護**

使用者回報「TG 長期持股價格似乎錯誤」查出來的，兩個獨立 bug。

**Bug 1 — `live.quotes()` 批次只查上市**（`live.py`）
```python
ex_ch = "|".join(f"tse_{c}.tw_" for c in chunk)   # 只有 tse_
```
上櫃股永遠拿不到即時價，呼叫端靜默退回 `price_cache` 最後一根 K 線。

**Bug 2 — `live.quote()` 的空殼 row 誤判**（`live.py`）
MIS 對「代號存在但市場錯」會回一個欄位全空的 row
（`tse_4714.tw` → `[{c:'', z:None, ...}]`）。原本判斷 `if rows:`（list 非空）
為真就 return，**永遠不會往下試 `otc_`** —— 所以連單檔查詢也壞了。

**實測損害**：4714 永捷進場日 09-21 @12.10，系統拿 **09-17 的收盤 11.50**
當「現價」→ 報酬算成 -4.96%，實際 +2.48%。
**用比進場日還早 4 天的價格算進場後的損益。**

| 路徑 | 影響 |
|---|---|
| TG「進行中實盤回測」P&L | 受影響 |
| `close_session()` 結算 | **受影響** — 也用 `live.quotes()`，退回 cache 且原本無日期檢查 → 把過期價寫進 `exit_price` |
| `_live_entry_price()` | 部分 — 上櫃股退回 fallback（前一日收盤）|
| **MA10 停損檢查** | **不受影響** — 走 `price_cache.get(force_update=True)`，上櫃抓得到 |

**修法**：
- `_has_data()` 新增，檢查 row 真的有 `c` 欄位；`quote()` 改用它（Bug 2）
- `quotes()` 改兩段式：先整批 `tse_`，沒回資料的再補一輪 `otc_`（Bug 1）。
  比「每 chunk 同送兩種前綴」省一半請求 —— MIS 限 100 key/請求，同送會讓
  chunk 砍半、呼叫次數加倍，而上櫃只佔 7%。
- `_current_price()` 的 cache fallback 加「必須是今日」檢查（獨立第二道防線）
- `close_session()` 同樣加今日檢查，且**拿不到今日價就 skip 該檔並保持
  session `open`**，等下一輪再結 —— 寧可晚一天，不要記錯出場價

**歷史稽核**（重置後上櫃標的 5/71 = 7%，持股 5/77 = 6%）：

| 標的 | 記錄 | 用 `.TWO` 重算 |
|---|---:|---:|
| 6547 高端疫苗 | **-13.24%** | **-2.88%** |
| 4123 晟德（空）| **-5.98%** | **+0.24%** |
| 6907 雅特力-KY | -8.52% | -8.52%（無異常）|
| 3 筆合計 P&L | **-62,254** | **-22,485**（差 +39,770）|

⚠️ 09-03 那次進場價稽核裡「無 K 線無法驗證」的兩檔就是 6547 與 4123 ——
原因是當時只查 `.TW`。而 **高端疫苗 -13.24% 是那次樣本最大單筆虧損，
實際只有 -2.88%**。

**2026-09-22 已回溯校正**（被修的 session 在 `note` 加 `[價格校正 2026-09-22]` 標記）：
- 掃描重置後 77 筆持股，修正 **20 筆 / 22 個價格點**。entry 改當日開盤、
  exit 改當日收盤；偏離 < 1% 的 21 個點保留不動（避免把 yfinance 自身的
  四捨五入差異當成錯誤）。
- ★ **關鍵前置步驟：排除 split 假警報**。yfinance 即使 `auto_adjust=False`
  仍套用 split 調整，而台股的「股票股利」在 yfinance 就是 Stock Splits，
  除權日前的 OHLC 會被除以配股率。首次掃到 27 個「異常」，加上配股還原
  係數後降到 22 個 —— **神達（配股 1.10）、元大金（1.04）的正確價格若
  沒排除就會被改壞**。做這類稽核務必先查 Stock Splits。
- 損益：淨 P&L **-389,743 → -234,015**（+155,728）；
  `total_return_net_pct` **-38.97% → -23.01%**；最差單筆 -20.5% → -13.2%；
  資金配置基準 71.8 萬 → **77.0 萬**。
- 寫入前自動備份至 `data/realbacktest.backup_<timestamp>.db`
  （`.gitignore` 的 `data/*.db` 會排除，白名單只有 `realbacktest.db` 本身）。

### 2026-10-13：**美股 NaN 佔位列防護（含風控閘門靜默失效）**

使用者回報「美股抓不到」。查出是 yfinance 偶發對**個別 symbol** 回一列
**全 NaN 的佔位資料** —— 同一天其他 symbol 都正常，就那檔是 NaN。
2026-10-12 中招的是 META 與 SPCX（13 檔裡的 2 檔）。

`_fetch_one()` 直接取 `.iloc[-1]`，NaN 一路流到 TG：
```
🟢 📺 Meta　$nan　(+nan%)　⭐⭐⭐
🟢 🚀 SpaceX　$nan　(+nan%)　⭐⭐
```
而且 `NaN >= 0` 為 False，漲跌箭頭固定顯示綠燈。

**⚠️ 更嚴重的是風控閘門**：`overnight_gap_risk()` 原本寫
```python
sox_pct = indices.get("^SOX").change_pct if indices.get("^SOX") else 0
if sox_pct is not None and sox_pct <= -2.0:   # NaN <= -2.0 → False
elif sox_pct is not None and sox_pct <= -1.0:  # NaN <= -1.0 → False
```
`is not None` **擋不住 NaN**，而 NaN 的任何比較都是 False → 直接落到
low risk。若哪天 `^SOX` 也中這招，**跳空保護會靜默消失且無任何錯誤訊息**。
缺值時給 `0` 也有同樣問題（`0 <= -2.0` 也是 False）。

**修法**：
- 甲 `_fetch_one()`：先 `dropna(subset=["Close"])` 再取最後兩筆；算完用
  `math.isfinite()` 再確認一次，仍非有限數就回 `None`
  （`_build()` 的 `if not r: continue` 會自動略過該檔，不再印 nan）
- 乙 `daily_report._section_us_market()`：個別 symbol 的 `last_date` 若
  落後於區塊標題日期，加註 `(10-09 資料)`，避免把 3 天前的價格當昨收看
- 丁 `overnight_gap_risk()`：新增 `_val()` helper，缺值或 NaN 一律回
  `None`（不是 0）。**SOX/SPX 皆不可用 → 視為 medium（做多資金 x0.5）**，
  reason 標明「美股資料不可用」。單一缺失也會加 medium 旗標。
  選 medium 的理由：資料缺失不等於市場崩盤，停掉做多太重；當沒事又太輕。

**注意**：這次的 NaN 在約 15 分鐘後由 Yahoo 自行補上（META 742.96、
SPCX 163.42 都回到 10-12）。**症狀是暫時的，修的是韌性** ——
尤其是丁那個靜默失效的路徑。

### 2026-11-03：**三週體檢 — 績效轉正 + 修 3 個資料問題**

**運作狀態**：GH Actions 近 20 次全 success；交易日 37.7 分（含 09:08 等待）、
週末 0.6 分正確跳過；8 個 TG 區塊零例外。

**績效首次翻正**（A 的「讓贏家跑」生效，平均持有 4.3 → 7.6 日）：

| 指標 | 09-22 | **11-03** |
|---|---:|---:|
| 持股筆數 | 61 | 128 |
| 毛勝率 | 34.43% | 39.84% |
| 累積毛 | -13.03% | +26.78% |
| **累積淨** | **-23.01%** | **+7.62%** |
| Sharpe | -2.58 | 0.21 |
| Profit Factor | 0.43 | **1.17** |
| 資金配置基準 | 77.0 萬 | 107.6 萬 |

⚠️ 樣本僅 128 筆 / 3 個月，且 +80.7%（6672 騰輝）與 +52.2%（2030 彰源）
兩筆佔比很大，拿掉就翻盤。**不可當成已驗證**。

`scripts/audit_prices.py` 全量稽核結果：**0 個價格點需要修正**（門檻 1%），
代表 09-17 / 09-22 兩次修正確實止住了污染源。

---

**甲. 非交易日不鎖單**（`daily_report._market_open_today()`）

2026-09-25 是颱風假（所有股票從 09-24 跳到 09-29），但系統照樣鎖了
session #95，5 檔全部用 09-24 收盤價當進場價 —— 建出一筆從未發生的交易。
根因：`send_daily_report.py` 只擋週末（`weekday >= 5`），沒有休市日概念。
實測 59 個 session 中 1 個中招（5/144 持股 = 3%）。

**不自己維護休市日曆** —— 颱風假無法預先排程，日曆一定會過時。
改成直接問市場：MIS 在休市日回的是「上一個交易日」的資料，
比對 `live.quote("2330").date` 與今日即可判定。MIS 完全無回應時
**fail-open 放行**，避免短暫故障讓當天 Track Record 缺一筆。

**乙. 美股個股每天慢一場**（`us_market._patch_last_close()`）

Yahoo 對美股**個股**的當日 bar 比指數晚定稿。TG 在 19:30 EST 跑
（收盤後 3.5 小時）剛好卡在空窗 → 10 檔巨頭天天顯示前一場價格
（10-13 加的 `(10-30 資料)` 標記正常運作，只是誠實地揭露了這件事）。

兩個 API 行為不同，這是解法的關鍵：
```
Ticker.history()  -> 整列 Close/High/Low 都是 NaN，但 Volume 有值
yf.download()     -> Open/High/Low/Volume 都有，只有 Close 是 NaN
```
所以：`history()` 給空白列時，用 `download()` 取當日 High/Low，
再用 `fast_info["lastPrice"]` 補 Close，**且必須落在當日 High/Low 內**
才採用（實測 10/10 通過）。修正後 10/10 巨頭追上指數日期。

⚠️ 踩過的坑：`history()` 的 index 帶時區（America/New_York），
`download()` 不帶。不先 `tz_localize(None)` 就比對，日期永遠對不上。

**丙. ETF 區塊過濾停更基金**（`_ETF_STALE_DAYS = 10`）

`etf.top_n()` 依 AUM 排序，會把「規模大但持股資料早就停更」的 ETF
擠進前 5。00985A Nomura 只有 2 個日期快照、最新停在 2026-09-16，
卻在報告裡顯示 7 週前的比較（00993A / 00994A / 00995A 同類）。
改成多撈 3 倍候選，再依「最新持股日是否在 10 天內」過濾。
主力 5 檔（00980A/00981A/00982A/00991A/00992A）都是最新的，不受影響。

**丁. `scripts/audit_prices.py` 入庫**

09-22 寫的稽核腳本放在暫存目錄，三週後要用時已被清掉得重寫。
正式收進 repo，預設唯讀、`--apply` 才寫入且先自動備份。
檔頭寫明「先還原 split」這個最容易踩的坑。

### 2026-12-15：**平盤以下禁空令**（法規限制進入交易邏輯）

金管會 2026 年 11 月三波限空令：

| 期間 | 規則 |
|---|---|
| 11-20 ~ 11-22 | 有條件 — 個股前一交易日收盤跌幅 >= 3.5%，隔日不得低於平盤放空 |
| **11-23 起** | **全面** — 所有上市櫃與 TDR 一律不得低於平盤放空；融券保證金 130% -> 150% |

★ **「不得低於」= 等於平盤合法**，只有嚴格低於才下不了單。判定務必留
半個檔位容差，否則 yfinance／MIS 的浮點誤差會把「58.40 vs 58.40」
誤判成違規（實測 2885 元大金就是這樣差點被誤刪）。

**問題**：`_live_entry_price()` 在 09:08 取即時價就寫入，完全沒有平盤概念。
稽核發現禁空令期間 14 筆空單中有 5 筆（全面期）+ 4 筆（有條件期）
記在平盤以下 —— **帳上有、實際下不了的單**。

**修法**（`realbacktest.py`）：
- `SHORT_BAN_SINCE = "2026-11-23"` / `SHORT_BAN_UNTIL = None`（解除時填日期即可）
- `tick_size()` — 台股升降單位，容差基準
- `short_ban_active(d)` / `flat_price(code)` / `short_blocked_by_ban(...)`
- 平盤來源優先用 MIS 報價的 `yesterday` 欄位，取不到才退回 price_cache
- `lock_session()` **先解析進場價再算 `per_stock`** —— 被擋下的檔不該佔用
  資金額度，否則剩下的部位會被系統性低估。全數被擋時拋明確例外、
  不建立空 session；擋下檔數記入 session note
- 取不到平盤時 **fail-open 放行**，不因資料缺失停止交易

**TG 顯示**（`daily_report._pick_trade_details`）：
- 禁空期間空單的進場區下緣抬到平盤，顯示的就是掛得到的範圍
- 附註「禁空令：不得低於平盤 XX.XX」
- 整個進場區都在平盤以下 → 直接說明今日無法放空

**歷史清理**（2026-12-15，session note 加 `[禁空令移除 2026-12-15]`）：
刪除 9 筆不可成交的空單（5 筆已出場、4 筆持有中），
其中 session #132 因此清空一併刪除。
已出場那 5 筆合計淨 **-40,978** —— 移除後 Track Record 回升約 **+4.1pp**。
備份於 `data/realbacktest.backup_20261215_110434.db`（gitignore 排除）。

工具：`scripts/audit_prices.py` 之外另有稽核腳本邏輯已納入本節說明；
禁空令稽核為一次性，未入庫。

### 2026-12-19：**月度遺傳演算法策略檢查 + 小資零股波段（20 萬）**

**甲. 遺傳演算法（`ga_optimizer.py`）— 只提案，不自動改參數**

照字面做跑不動：單日歷史選股實測 83 秒（876 檔），回放 3 個月 ≈ 80 分鐘，
GA 600 組參數 ≈ 800 小時。所以拆兩層：

| 層 | 內容 | 來源 | GA 調 |
|---|---|---|---|
| 貴的層 | 每檔評分、R:R、Tiebreak | `signal_panel.db`（每天 08:30 實盤存下）| 否 |
| 便宜的層 | 做多/做空門檻、每日檔數、MIN_RR、停利收緊點、持有上限倍數 | GA 基因 | 是 |

拆開後整輪 GA（30 個體 × 25 代，約 460 組）只要幾十秒。

- **資料來源採「每日實盤快照」**（`_section_picks` 在 us_risk 算完後呼叫
  `signal_panel.record()`）：零成本、沒有前視偏差。第一次部署用
  `scripts/backfill_signal_panel.py` 回補 2026-09-01~12-18（75 日 × 300 檔，
  本機 30 分鐘，`source='backfill'`）。⚠️ 回補模式 Tiebreak 的 H/I 與法人/
  融資券都是 0，跟實盤評分有差；實盤快照會逐日覆蓋（backfill 不覆蓋 live）。
- 模擬器重現實盤流程：regime 允許方向 + 資金比例、美股跳空 high/medium、
  門檻 → 原始分數排序 → `max(top_n*3,15)` 候選 → Lv2/3/5 → R:R → top_n、
  同方向持有中不重複進場、禁空令、隔日開盤進場、收盤 MA10/MA5 出場、
  持有上限、`estimate_costs()` 含成本。
  **出場引擎驗證**：拿 09-22 後 105 筆實盤已出場持股重跑，75% 同日、
  21% 差 1 日（實盤 13:30 用盤中價，模擬用收盤）、4 筆差更多。
- 現行參數集中在 `daily_report.MIN_SCORE_LONG / MIN_SCORE_SHORT /
  DAILY_TOP_N / MIN_RR` 與 `backtest_filter.TRAIL_TIGHTEN_PCT`，
  `current_params()` 從這裡讀。**改這些值時，GRID 必須包含新值**，否則月度檢查會報錯。
- **防過擬合**（3 個月約 100 筆、獲利高度集中）：
  1. 適應度 = **拿掉最大單筆**的淨報酬% − 0.5 × 最大回撤%（交易成本第一次進入決策）
  2. Walk-forward：前 2/3 期間訓練、後 1/3 驗證，驗證期要勝過現行參數
  3. 每個參數每月最多動一格（`step_toward`）
  4. 訓練期現行參數 < 40 筆不提案
- **首次實跑（2026-12-19，全回補資料）**：GA 建議 6 個參數各動一格
  （門檻 85→90、-85→-80、檔數 5→4、R:R 1.8→2.0、收緊 10→15、持有 ×1.5），
  訓練期淨報酬 +64.8% → +120.4%，**驗證期反而 -11.0% → -19.0%** →
  判定「維持」。過擬合防護按設計擋下了一次典型的訓練期幻覺。
  驗證期只有 11 筆（bear + 禁空令），樣本很小。
- 模擬 vs 實盤：訓練期模擬 81 筆 +64.8% / 實盤 110 筆 +108.7%；驗證期模擬
  11 筆 -11.0% / 實盤 6 筆 -14.5%。方向一致、幅度有差（回補評分缺籌碼維度）。

**乙. 小資零股波段（`small_account.py`）— 20 萬獨立虛擬帳戶**

| 規則 | 值 |
|---|---|
| 方向 | 只做多（零股不能信用交易）；跟隨主系統做多推薦 |
| 部位 | 每筆最多虧淨值 1.5%，以 `rr_stop` 距離換算股數（取不到用 7%）|
| 上限 | 最多 3 檔、單檔 7 萬；低於 5,000 元不下 |
| 主系統不做多 | 不買，維持現金（過去 62 交易日只有 35 天允許做多）|
| 出場 | 同主系統：收盤破 MA10（獲利 >=10% 改 MA5）或持有上限 |
| 成本 | 手續費 0.1425%、低消 20（保守）、證交稅 0.3% |

- 時序：08:30 `_section_small_account()` 先結算出場再算計畫 → 公開報告
  「今日可買」；09:08 `_auto_lock_today_picks()` 用即時價建倉；
  13:30 midday 也檢查出場，出場通知推**私人**
- 公開頻道：操作建議（可買、持有中、近日出場）；私人 addendum：帳戶淨值/勝率
- 存在 `realbacktest.db` 的 `small_position` 表（沿用既有 commit 流程）
- 測試：暫存 DB 16 項全過（股數、上限、資金比例、預設停損、去重、現金、出場成本）

**順手修**：`_section_picks` 的文案寫死「R:R ≥ 1.5」（9-22 已調成 1.8），改讀 `MIN_RR`。

### 2026-12-21：**資金不再超額動用（建議 = 鎖單）+ 以實際動用資金計報酬**

使用者跟單華泰虧損後問「跟著做真的能賺嗎」，誠實盤點時發現：
`total_return_net_pct`（+96.66%）以 100 萬為分母，但每天鎖單都各自配
`100 萬 x capital_scale`，session 並行時**同時在場平均 342 萬、最高 703 萬**
（10-08）。照私人報告的資金配置建議字面跟，實際投入是自有資金的好幾倍。

| 口徑 | 08-05~12-18 報酬 |
|---|---:|
| 以 100 萬為分母（舊顯示）| +96.66% |
| 以平均同時在場 342 萬 | +28.26% |
| **以最高同時在場 703 萬** | **+13.74%** |

另：190 筆拿掉最賺的 5 筆（美時、冠西電、台新新光金、新日興、力新）→ -1.42 萬；
淨勝率 40%，賺單中位 +5.34%、賠單中位 -3.08%；自助抽樣平均 <= 0 機率 3.3%。

**修法**（`daily_report._capital_plan()`，配置建議與 09:08 鎖單共用）：
- 基準資金 = 100 萬 x (1 + **以最高動用資金計**的報酬) ≈ 113.7 萬
  （舊版用 +96.66% 換算成 196.7 萬）
- 可用 = 基準 - 在場部位（`performance.open_exposure()`）；兩方向想要的金額
  超過可用時等比下修；可用 < 1 萬就不開新倉
- **鎖單金額 = 建議金額** → 從 12-21 起 Track Record 不再動用超過基準的資金，
  描述的是真實可跟的帳戶（之前的紀錄保留，口徑不同）
- Track Record 區塊新增「實際動用資金」一行（`performance.capital_usage()`）

**GA 模擬器同步套用資金上限**（`ga_optimizer.simulate`）：基準 = 100 萬 +
已實現淨損益、可用 = 基準 - 在場部位、超過等比下修、單邊 < 1 萬不開倉。
帳本一律從第一個 asof 起跑，驗證期承接訓練期在場部位（不再空手滿額起跑）。
驗證：63 個進場日 0 次超額，最高在場 104 萬。

套上限後 09-17~12-18 現行參數只剩 **63 筆、淨 +0.67%**（訓練期 +4.07%、
拿掉最大單筆 -3.91%；驗證期 -3.41%）—— 與「以最高動用資金計 +13.74%」同方向：
**優勢很薄，獲利靠少數大單**。12-21 重跑 GA：候選參數訓練期 +27.74%、
驗證期 -17.47%（現行 -3.41%）→ 仍判定維持。

### 2026-12-21：**部位改固定比例（主系統每筆 10%、小資 2 萬 x 10 檔）**

「系統是不是根本不賺錢」盤點：100 萬照順序跟、錢不夠就等比縮（= 12-21 上午的
做法），08-05 起 **-11.53%**、09-22 起 **+2.60%**。同一批訊號改每筆固定 5~10%，
08-05 起 +2.85~+8.09%、09-22 起 +10.47~+11.28% —— **訊號有正優勢，
病在部位分配**：先出現的單把錢佔滿，後面的大贏家跟不到。

**事先定的採用規則**：訓練期、驗證期、兩期「拿掉最大單筆」共四項都要贏現行。
walk-forward（訓練 09-17~11-18 / 驗證 11-19~12-17，GA 模擬器）：

| 方案 | 訓練 | 拿掉最大 | 驗證 | 拿掉最大 | 判定 |
|---|---:|---:|---:|---:|---|
| 主系統 現行（當日可用平分）| +4.07% | -3.91% | -3.41% | -3.53% | |
| 每筆 5% | +2.64% | -0.92% | -0.56% | -0.83% | 訓練輸，不採用 |
| **每筆 10%** | **+11.41%** | **+4.29%** | **-1.21%** | **-1.78%** | **採用** |
| 小資 現行（3 檔 x 7 萬）| +2.39% | -4.88% | -0.52% | -2.33% | |
| **小資 10 檔 x 2 萬** | **+5.23%** | **-1.89%** | **-0.16%** | **-0.72%** | **採用** |

⚠️ 驗證期只有 9 筆（小資 2 筆），而且 10% 是跟 5% 一起比出來的 —— 屬於
「比現行好」的證據，不是「10% 是最佳值」。驗證期仍是負的。

**實作**（建議 = 鎖單 = GA 模擬，三處同規則）：
- `daily_report.POSITION_FRAC = 0.10`；每筆 = 基準 x 10% x regime 資金比例
  （美股 medium 再 x0.5）。依做多→做空、分數順序逐檔扣可用資金，
  **不夠一整筆就停、不平分**；同方向已持有的代號不計（`realbacktest.held_codes()`）
- `realbacktest.lock_session(per_stock=...)`：給定時每檔固定金額、
  最多 `capital // per_stock` 檔（禁空令擋下的檔不會讓其他檔變大）
- `ga_optimizer.simulate`：`pos_frac` 預設讀 `POSITION_FRAC`；
  `pos_frac=None` 為 12-21 前舊制（回歸：63 筆 +0.67% 不變）
- `small_account.MAX_POSITIONS 3 → 10`、`MAX_PER_POSITION 7 萬 → 2 萬`
  （2 萬手續費 28 元 > 低消 20，不被低消吃成本）

### 2026-12-21：**交易成本納入選股 —— 驗證未通過，實盤不採用**

09-03 檢討列為「最大單一問題」的交易成本，這次實測：

**事先定的唯一候選**：R:R 改扣來回成本後再比門檻 1.8，
`淨 R:R = (目標距離 - 成本) / (停損距離 + 成本)`；成本做多 0.585%
（手續費 x2 + 證交稅）、做空約 0.75%（再加 10 天借券費）。
採用規則同部位比例那次：訓練、驗證、兩期拿掉最大單筆，四項都要贏現行。

| 方案（每筆 10%）| 訓練 | 拿掉最大 | 驗證 | 拿掉最大 |
|---|---:|---:|---:|---:|
| 現行 毛 R:R >= 1.8 | +11.41% | +4.29% | -1.21% | -1.78% |
| 淨 R:R >= 1.8 | +9.92% | +2.80% | -1.78% | -1.80% |
| （參考）淨 R:R >= 1.5 | +13.03% | +5.91% | -1.22% | -1.81% |

**四項全輸 → 不採用**。（1.5 是事後參考、驗證期也沒贏，不採用。）

**為什麼沒用**：被淨 R:R 濾掉的 13 筆平均淨 **+2.68%**、勝率 54%，
留下的 58 筆 +1.64%、勝率 33% —— 濾掉的反而比較好。目標距離中位 16~18%，
0.65% 的成本相對之下太小，扣掉只是整體抬門檻，沒有鑑別力。

**成本問題已大致被「出場改造 A」解決**：09-03 時成本 = 毛虧損的 4.4 倍；
現在 3 個月 71 筆成本 3.3 萬、佔毛利 13.5 萬的 25%，平均持有 7.3 日
（換手降低）。第 6 節 09-03 的「⚠️ 尚未處理：交易成本」可視為已處理。

**保留**：`backtest_filter.round_trip_cost_pct()` / `net_risk_reward()`，
`ga_optimizer._select` 支援 `rr_net`（預設讀 `daily_report.RR_NET`，
未定義即 False）—— 之後月度檢查可再測。實盤選股未改。

### 2026-12-21：**多空拆解分析（只分析、未改規則）**

09-03 的「做空淨虧損（N=13）」結論**已反轉**。已出場持股，每筆淨報酬：

| 期間 | 方向 | 筆 | 勝率 | 平均 | 盈虧比 | 去前 3 大 | 大盤同向 | 超額 | 平均 <= 0 機率 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 09-22 起 | 多 | 63 | 46% | +2.18% | 2.22 | -0.16% | -2.93% | **+5.11%** | 8.8% |
| 09-22 起 | 空 | 51 | 43% | **+3.54%** | 3.08 | **+1.51%** | +2.58% | +0.97% | 1.2% |
| 09-22~11-22 | 空 | 43 | 49% | +4.86% | 3.41 | +2.44% | +4.06% | +0.80% | 0.2% |
| **11-23 起（禁空令）** | 空 | **8** | **12%** | **-3.53%** | | -4.62% | +1.88% | **-5.41%** | 91% |

- 空單絕對報酬較高，但大半來自大盤下跌（同向 +2.58%）；**多單的選股超額
  （+5.11%）才是系統真正的選股能力**
- 模擬（每筆 10%）：只做多 訓練 +5.18% / 驗證 -0.16%，輸給多空都做
  （+11.41% / -1.21%）→ **不支持拿掉做空**
- **禁空令期間空單失效，有明確機制**：只准在平盤以上放空 → 實際空到的
  87.5% 是**開盤走高**的股票（進場平均高於昨收 +2.02%；禁空令前 42%、-0.21%），
  等於專挑當天走強的股票放空，62% 在 2 日內停損。N=8 很小，但機制清楚。
- 11-23 起 regime 偏空，主系統沒有任何做多出場紀錄 → 這段時間績效全看空單

**採取的行動：禁空令期間暫停主系統做空**（`daily_report.SHORT_BAN_PAUSE = True`）
- `_section_picks` 在 `realbacktest.short_ban_active()` 時把 `rep_s.proceed` 設 False，
  公開報告顯示「禁空令期間暫停做空」；鎖單、資金配置自動跟著不做空
- `ga_optimizer.simulate` 同步（`ban_pause` 預設讀 `SHORT_BAN_PAUSE`）
- 禁空令解除時只要填 `realbacktest.SHORT_BAN_UNTIL`，做空自動恢復
- ⚠️ **依機制決定，不是依 walk-forward 驗證**：禁空令期間樣本太少。
  模擬驗證期 9 筆 -1.21% → 3 筆 -0.15%，方向一致但不足以當證據
- 已在場的空單照常依 MA10 出場，不受影響

### 2026-12-21：**大盤 regime 一直晚一天（已修）+ 強空頭做多驗證（不採用）**

**Bug：Yahoo 的 ^TWII 日 K 要到隔天 08:30 之後才出現** → 週二到週五 08:30 的
regime 一直用「兩個交易日前」的收盤判斷；週五 K 線到週一早上已補上，只有週一正確。
證據：公開頻道 09-28 起每週一、週二報告的 MA20 完全相同；12-02 報告「收盤 41120」
= 11-30 收盤（應為 12-01 的 41540）。
- 08-05~12-18 共 93 個交易日，**5 天允許的多空方向判錯**：
  09-29、10-16、10-30、12-01、12-08（12-01 應為弱空頭允多，實際判強空頭禁多）
- **個股 K 線不受影響**：58 筆報告收盤 57 筆 = 前一交易日（1 筆兩日同價）
- 修法：`backtest_filter._patch_twii_official()` 用證交所「市場成交資訊」(FMTQIK)
  補 yfinance 缺的加權指數收盤；即時模式 13:30 前不用今天盤中 K 線；
  regime note 加註「依 MM-DD 收盤」
- GA 模擬器的 regime 本來就用歷史完整資料（沒有落後），修完後實盤與模擬一致

**順帶修：Track Record 的 regime 標籤往後錯一天**：`performance._regime_label_at()`
用 as_of=鎖單日，把鎖單當天收盤算進去（11-13 多單當下是整理盤卻標強空頭）。
改用前一天。只影響依 regime 分組的統計，不影響交易。

**強空頭時允許少量做多 —— 驗證未通過**（事先定候選：強空頭做多、資金比例 0.3）

| 方案 | 訓練 | 拿掉最大 | 驗證 | 拿掉最大 |
|---|---:|---:|---:|---:|
| 現行（強空頭不做多）| +11.41% | +4.29% | -0.15% | -0.73% |
| 強空頭做多 x0.3 | +10.82% | +3.70% | -0.50% | -1.07% |
| （參考）x0.5 | +10.42% | +3.30% | -0.73% | -1.30% |

四項全輸。強空頭時的多單 6 筆**勝率 0%、平均 -4.94%**，多在 1~3 日內停損；
強空頭 21 天裡分數 >= 85 的做多候選平均每天只有 1.2 檔。**regime 擋做多是對的**。
模擬器保留 `bear_long_scale` 選項（預設讀 `backtest_filter.BEAR_LONG_SCALE`，未定義 = 0）。

### 2026-12-21：**資料新鮮度守門 + 實盤／模擬比對**（`integrity.py`）

過去 4 次嚴重問題都是「資料悄悄過期、系統照常推送」（09-17 試撮價、09-22 上櫃
過期價、10-13 美股 NaN、12-21 regime 晚一天三個月沒人發現）。改成每天自動檢查。

`daily_report.send_daily_report()` 在私人 addendum 之後呼叫 `integrity.run(_LAST_PICKS)`：
**只回報、不阻擋**（守門本身出錯不該讓報告推不出去）；有異常才推私人 chat，
正常只寫 GH Actions log（`守門 9 項全部正常`）。

| 檢查 | 標準 |
|---|---|
| 加權指數（regime）| `MarketRegime.data_date`（新欄位）= 前一交易日 |
| 個股 K 線 | 抽查 2330（上市）、6488（上櫃）= 前一交易日 |
| 美股 費半 / S&P 500 / 10 檔個股 | = 台北昨天對應的美國交易日（美國假日會誤報，訊息有註明）|
| 主動式 ETF 持股（主力 5 檔）| 落後前一交易日 <= 2 個交易日 |
| regime：即時 vs 回算 | 08:30 判斷 = 以前一交易日收盤回算（12-21 的 bug 用這個就抓得到）|
| 選股：實盤 vs 模擬 | 08:30 實際推薦 = `ga_optimizer._select` 對同日 `signal_panel` 的選擇 |
| 選股快照 | `signal_panel` 最新實盤 asof = 前一交易日 |

- 交易日曆用證交所 FMTQIK（颱風假、國定假日正確），抓不到退回平日推算
- 實測：12-21 全部 9 項正常；注入「regime 晚一天」「實盤選股與模擬不同」都有抓到
- ⚠️ 實盤 vs 模擬只驗過 1 個實盤日（12-21 做空 2329 兩邊一致）。若日後常誤報，
  先查兩邊過濾條件差在哪，不要直接關掉

### GH Actions Workflow 可靠性
- `daily-tg-report.yml`: send step **50 min timeout**（2026-09-17 由 20 放寬，容納等到 09:08 鎖單）+ retry step 20 min（with `/tmp/tg_sent_ok` marker 防雙推）
- 兩支 workflow 都有 dedup（`_check_gh_runs_today` 用 run_number tiebreaker 避免並行 dispatch 死鎖）

---

## 7. 修過的重要 bug（歷史）

| 日期 | Bug | 修法 |
|-----|-----|-----|
| 07-16 | HTML `<` 未 escape → TG 400 整封推不出 | 各處 `<` → `&lt;`, `str(e)` → `html.escape()` |
| 07-16 | ETF holdings DB 沒 commit 回 repo → 22 天沒更新 | `.gitignore` 白名單 + workflow commit 5 個 DB |
| 07-16 | `is_taiwan_focused` filter 過嚴 → 只抓 3/5 檔 | 改成 exclusion-based（排除 global/us/japan 等）|
| 07-21 | Sideways note 寫死「在 ±3% 內」但 gap +5% 矛盾 | note 動態化 |
| 07-21 | 停損距離 <1% → R:R 灌水 13-18 | `MIN_STOP_PCT = 2%` sanity check |
| 07-21 | Short target -21.68% 超過 20% cap | cap 基準改用 entry midpoint |
| 08-03 | screener `str(e)` 進 TG 未 escape | `html.escape()` |
| 08-03 | `telegram_notify` 硬切在 `<b>` 中間 | `_safe_truncate()` 補閉合 tag |
| 08-03 | `disposal.py` 6-char ETF 誤過濾 | 加 `not code.startswith("00")` |
| 08-03 | `auto_close_expired` 早關 1 天（用昨日收盤結算）| `today > target_dt` |
| 08-03 | Alpha vs TWII 對比 buy-and-hold 不公平 | 新增 `twii_matched_return()` 用 session 期間複利 |
| 08-03 | dedup 死鎖：並行 dispatch 互看 in_progress 都 skip | 用 `run_number` tiebreaker |
| 08-04 | `_section_capital_allocation` else 落入「強空頭」文案 | 改 dict lookup, 5 個 label 都有對應 |
| 08-27 | Scoring loop sequential，單檔卡住 hang 全部 | 8-worker 平行 + 60s per-task timeout |
| 09-17 | bot token 明文寫進 public repo 的 `SETUP.md:109` → Telegram 撤銷 token，08:30 推送全失敗 | 清除明文改 placeholder；換發新 bot 並重設頻道管理員權限 |
| 09-17 | 08:30 鎖單抓到盤前試撮價（漲跌停），15/38 筆進出場價落在當日 OHLC 區間外 | 鎖單延到 09:08 + `live_price_trustworthy()` 守門 |
| 09-17 | `equity_curve()` 對並行 session 逐筆複利 → 累積虧損誇大 2 倍（-28.22% 報成 -66.63%），連帶資金配置基準由 71.8 萬縮成 33.4 萬 | 改固定基準 + 逐日已實現損益 |
| 09-22 | R:R 分母用結構支撐、但實際出場是 MA10 → R:R 不描述系統行為；機械式目標價分支通過率僅 29% vs 其他 75% | 分母改 `_rr_stop()`（MA10 + 1.5xATR 下限），MIN_RR 校準到 1.8 |
| 09-22 | 目標價在創新高時退回「當日高點 x1.05」（佔 35%），無結構依據 | 新增 `_measured_move()` 前波幅度投射，機械式分支 14→8 檔 |
| 09-22 | `live.quotes()` 批次只查 tse_、`live.quote()` 被 MIS 空殼 row 誤導 → 上櫃股全部拿不到即時價，退回過期 cache（4714 用了進場日前 4 天的收盤）| 兩段式 tse_→otc_ 補查、`_has_data()` 判斷、cache fallback 加今日檢查 |
| 10-13 | yfinance 偶發回「全 NaN 佔位列」→ TG 印出 `$nan`；更嚴重的是 `overnight_gap_risk()` 的 `is not None` 擋不住 NaN，`NaN <= -2.0` 為 False → **跳空保護靜默失效** | `_fetch_one()` dropna + `math.isfinite()`；`overnight_gap_risk()` 缺值/NaN 視為 medium 而非 low |
| 11-03 | 颱風假（09-25）照樣鎖單，5 檔用前一交易日收盤當進場價 | `_market_open_today()` 用 MIS 報價日期判斷是否開盤 |
| 11-03 | 美股個股當日 bar 比指數晚定稿 → 10 檔巨頭天天顯示前一場價格 | `_patch_last_close()`：`download()` 取當日 High/Low + `fast_info` 補 Close，需落在區間內 |
| 11-03 | `etf.top_n()` 依 AUM 排序，停更的 00985A 擠進前 5，顯示 7 週前的比較 | 加 `_ETF_STALE_DAYS = 10` 新鮮度過濾 |
| 12-21 | 13:30 出場通知一律標「停損」，但 48% 出場是獲利（移動停利）；公開報告看不到持有哪幾檔與出場價位 | `backtest_filter.exit_levels()` 標停利／保本／停損；`_holdings_exit_lines()` 逐檔列出場線、收緊價、參考目標 |
| 12-21 | `twii_matched_return()` 對並行 session 的大盤漲跌逐筆連乘、且不分多空 → TWII -92.83%、Alpha +189.50% | 改「同金額同進出同方向」固定本金加總，與 `total_return_net_pct` 同口徑：大盤 +2.90%、Alpha +93.76% |
| 12-21 | 鎖單每天各配 100 萬、不扣在場部位 → 同時在場最高 703 萬，報酬卻以 100 萬為分母（+96.66%，以實際用量計 +13.74%）；配置建議照字面跟會超額投入 | `_capital_plan()`：基準改以實際動用資金計、可用 = 基準 - 在場，建議與鎖單共用 |
| 12-21 | Yahoo ^TWII 日 K 隔天 08:30 後才出現 → 週二~週五 regime 用兩日前收盤，93 天中 5 天多空方向判錯 | `_patch_twii_official()` 用證交所 FMTQIK 補收盤；note 加註資料日期 |
| 12-21 | `_regime_label_at()` 用鎖單日收盤回推 regime（前視一天）→ Track Record 標籤錯 | 改用鎖單前一天 |
| 12-15 | 平盤以下禁空令（11-23 起）未進入交易邏輯 → 9 筆空單記在平盤以下，實際下不了單 | 新增 `short_blocked_by_ban()`，鎖單前擋下並重算 per_stock；TG 進場區以平盤為底 |

---

## 8. 環境 / secrets

- **Python 3.11.x** + `requirements.txt`
- **`.venv/`** 本機 venv（Windows binary）
- **`.streamlit/secrets.toml`** — 含 Telegram bot token（`chat_id` 公開 channel + `chat_id_private` 私人 Track Record）
- **`每日推送TG.bat`** — 本機備援推送用（含 token, 不進 git）
- **GH Actions Secrets** — 已在 GitHub 設定：`TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` / `TELEGRAM_CHAT_ID_PRIVATE`
- **cron-job.org** — 兩個 webhook 已設好（08:30 daily-tg + 13:30 midday-stop）

---

## 9. 常用開發指令

```bash
# 本機開 Web
streamlit run app.py

# 手動 force 觸發 daily 推送（跳過 dedup）
curl -X POST -H "Authorization: Bearer <PAT>" \
  https://api.github.com/repos/teddykuo00325-sys/taipei-stock-analyzerteddy/actions/workflows/daily-tg-report.yml/dispatches \
  -d '{"ref":"main","inputs":{"force":"true"}}'

# 看今天 GH Actions 狀態
gh run list --workflow=daily-tg-report.yml --limit 5

# 查 Track Record（本機 python）
python -c "from analyzer import realbacktest; print(realbacktest.track_record(since='2026-08-05'))"
```

---

## 10. 待處理 / 觀察中

- Tier1 效果驗證：需 N=30 樣本（約 4-6 週）才能統計顯著
- 若 08-05 後推播數過少（>50% 天數「無標的」）→ 考慮 min_score 從 85 降到 80
- 若仍有「1 日內停損」發生 → 考慮 US risk threshold 從 -2% 降到 -1.5%
- 週一進場勝率 10%（N=10 尚小）→ 等累積驗證是否加 filter
- 月度 GA：前 3 個月仍含回補資料（評分缺籌碼維度），約 2027-03 起才是全實盤快照
- GA 只調主系統參數；小資帳戶的風險比例 / 檔數上限之後可納入
- 12-21 起鎖單受資金上限約束 → 開倉次數會變少，觀察 Track Record 樣本累積速度
- 每筆 10% 的驗證期只有 9 筆；`POSITION_FRAC` 之後可納入 GA 基因（需加進 GRID）

---

## 變更紀錄

- 2026-09-02 建立此檔（Claude 帳號轉換用）
- 2026-12-21 新增資料新鮮度守門 + 實盤／模擬選股比對（`integrity.py`），有異常推私人。
- 2026-12-21 修大盤 regime 晚一天（Yahoo ^TWII 延遲，改由證交所補）與 Track Record regime 標籤前視；
  強空頭做多驗證四項全輸（6 筆勝率 0%），不採用。
- 2026-12-21 禁空令期間暫停主系統做空（`SHORT_BAN_PAUSE`），解除禁空令自動恢復。
- 2026-12-21 多空拆解：做空並未較差（結論反轉），但禁空令期間只空得到高開股、8 筆勝率 12%。
- 2026-12-21 交易成本納入選股（扣成本 R:R）驗證四項全輸，實盤不採用；成本已降到毛利 25%。
- 2026-12-21 部位改固定比例：主系統每筆 10%、小資 10 檔 x 2 萬（walk-forward 四項皆勝現行）。
- 2026-12-21 GA 模擬器套用資金上限、驗證期承接訓練期帳本；重跑仍判定維持
  （現行參數 3 個月淨 +0.67%）。
- 2026-12-21 資金配置建議扣除在場部位、鎖單金額與建議一致；報酬改列以實際動用資金計
  （+96.66% → 以最高用量 +13.74%）；基準資金 196.7 萬 → 113.7 萬。
- 2026-12-21 持股逐檔列出場價位（停利／保本／停損）、13:30 通知區分停利停損；
  修正大盤對照的並行複利錯誤（Alpha +189.50% → +93.76%）。
- 2026-12-19 新增月度遺傳演算法策略檢查（只提案）與小資零股波段 20 萬帳戶；
  回補 75 日評分快照；首次 GA 判定維持現行參數（建議值訓練期勝、驗證期敗）。
- 2026-12-15 平盤以下禁空令納入鎖單與 TG 顯示；回溯刪除 9 筆不可成交空單。
- 2026-11-03 三週體檢：績效首次轉正（淨 -23.01% → +7.62%，PF 1.17）；
  修非交易日鎖單、美股個股慢一場、ETF 停更基金；稽核腳本入庫。
- 2026-10-13 美股 NaN 佔位列防護；修正 `overnight_gap_risk()` 遇 NaN 會
  靜默退回 low risk 的風控漏洞。
- 2026-09-22 修上櫃股即時報價全壞（tse_/otc_ 前綴）＋ 過期價格防護；歷史稽核發現
  高端疫苗 -13.24% 實際只有 -2.88%。
- 2026-09-22 目標價改前波漲幅投射（丙 第二步完成）；機械式分支由 35% 降到 20%。
- 2026-09-22 R:R 分母改用操作停損（MA10 + 1.5xATR），MIN_RR 校準 1.5 → 1.8。
- 2026-09-17 新增 TG 推送前健檢（`telegram_notify.preflight()`）；修正
  `equity_curve()` 對並行 session 逐筆複利的方法論錯誤。
- 2026-09-17 TG 推送中斷事故：bot token 因寫在 public repo 的 SETUP.md 被 Telegram
  撤銷。已清除明文、換發新 bot（id 8638236811 @TeddyKuo_TEST_bot，舊 bot 帳號已刪除）、
  重設頻道管理員權限。同日修正盤前試撮價 bug（鎖單延到 09:08）。
- 2026-09-03 專案轉到 Claude Desktop（Code tab）；`.venv` 為空殼已重建（49 套件，
  pandas 3.0.5 / numpy 2.4.6 / streamlit 1.63.0 / yfinance 1.7.0 — 均為大版本跳躍，
  analyzer 全模組 import 通過）。新增第 6 節「2026-09-03 出場邏輯改造 + score 解飽和」。
