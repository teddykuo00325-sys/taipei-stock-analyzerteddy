"""遺傳演算法月度策略檢查（2026-12-19 新增）.

每月一次：拿過去約 3 個月的每日評分快照（signal_panel），
在「便宜的層」上用遺傳演算法找參數，再用 walk-forward 驗證，
產出「建議調整 / 維持」的提案。★ 只提案，不自動改程式。

兩層拆分：
  貴的層（不調）：每檔評分、R:R、Tiebreak —— 來自 signal_panel，每天實盤存下
  便宜的層（GA 調）：做多/做空門檻、每日檔數、MIN_RR、收緊停利點、持有上限倍數

模擬器盡量重現實盤流程（daily_report._section_picks → lock_session_auto）：
  1. 依 regime 決定可否做多/做空與資金比例；美股跳空風險 high 不做多、medium 減半
  2. 門檻 → 依原始分數/Tiebreak 排序 → 取 max(top_n*3, 15) 候選
  3. Lv2/3/5 過濾（產業上限 2、不追 5 波末、葛蘭碧方向）→ R:R 過濾 → 取 top_n
  4. 同方向已持有的代號不重複進場
  5. 進場 = asof 下一個交易日開盤價；禁空令期間低於平盤的空單擋掉、不佔資金
  6. 出場 = 每日收盤檢查 MA10（獲利 >= 收緊點改 MA5），或持有上限到期收盤
  7. 成本用 realbacktest.estimate_costs（手續費、證交稅、借券費）

防過擬合（3 個月約 120 筆、獲利又高度集中）：
  - 適應度用「拿掉最大單筆後的淨報酬」扣回撤，避免學到「剛好選中冠西電」
  - Walk-forward：前 2/3 期間找參數，後 1/3 驗證，驗證期要贏現行參數才提案
  - 每個參數每月最多移動一格
  - 訓練期現行參數不足 MIN_TRADES_PROPOSE 筆就不提案
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from . import backtest_filter, price_cache, realbacktest, signal_panel

BASE_CAPITAL = 1_000_000

# 參數網格 —— 現行值必須在網格內（current_params 會檢查）
GRID: dict[str, list] = {
    "min_long":  [70, 75, 80, 85, 90, 95],
    "min_short": [-70, -75, -80, -85, -90, -95],
    "top_n":     [2, 3, 4, 5, 6],
    "min_rr":    [1.2, 1.5, 1.8, 2.0, 2.4, 3.0],
    "trail_pct": [5.0, 7.5, 10.0, 15.0, 20.0],
    "hold_mult": [0.5, 0.75, 1.0, 1.5, 2.0],
}
GENES = list(GRID)

GENE_ZH = {
    "min_long":  "做多分數門檻",
    "min_short": "做空分數門檻",
    "top_n":     "每日最多檔數",
    "min_rr":    "R:R 下限",
    "trail_pct": "停利收緊點(%)",
    "hold_mult": "持有上限倍數",
}

DD_PENALTY = 0.5            # 適應度 = 拿掉最大單筆淨報酬% - 0.5 x 最大回撤%
MIN_TRADES_FIT = 30         # 訓練期少於此筆數，適應度逐筆扣分
MIN_TRADES_PROPOSE = 40     # 訓練期現行參數少於此筆數 → 不提案
MIN_TRADES_VAL = 10         # 驗證期建議參數至少要有幾筆
WINDOW_DAYS = 92            # 回看約 3 個月
TRAIN_FRAC = 2 / 3


# ============================================================
# 參數
# ============================================================
def current_params() -> dict:
    from . import daily_report
    p = {
        "min_long": daily_report.MIN_SCORE_LONG,
        "min_short": daily_report.MIN_SCORE_SHORT,
        "top_n": daily_report.DAILY_TOP_N,
        "min_rr": daily_report.MIN_RR,
        "trail_pct": float(backtest_filter.TRAIL_TIGHTEN_PCT),
        "hold_mult": 1.0,
    }
    for k, v in p.items():
        if v not in GRID[k]:
            raise ValueError(f"現行參數 {k}={v} 不在 GA 網格內，請更新 GRID")
    return p


def _to_idx(p: dict) -> tuple:
    return tuple(GRID[g].index(p[g]) for g in GENES)


def _from_idx(ix: tuple) -> dict:
    return {g: GRID[g][i] for g, i in zip(GENES, ix)}


# ============================================================
# 資料準備
# ============================================================
@dataclass
class _Px:
    dates: list[str]
    idx: dict[str, int]
    open: np.ndarray
    close: np.ndarray
    ma5: np.ndarray
    ma10: np.ndarray


@dataclass
class SimData:
    asofs: list[str]
    calendar: list[str]
    next_day: dict[str, str]
    regime: dict[str, tuple]        # asof -> (allow_long, allow_short, scale, hold_days)
    us_risk: dict[str, str | None]
    long_rows: dict[str, list]      # asof -> 依做多排序的 rows
    short_rows: dict[str, list]
    px: dict[str, _Px]
    sources: dict[str, str]
    exit_cache: dict = field(default_factory=dict)


def _load_px(code: str, start: str, end: str, fetch: bool) -> _Px | None:
    df = price_cache._load(code, start=start)
    stale = df.empty or df.index[-1].date().isoformat() < end
    if stale and fetch:
        try:
            price_cache.get(code, period="1y")
            df = price_cache._load(code, start=start)
        except Exception:
            pass
    if df.empty:
        return None
    df = df[~df.index.duplicated(keep="last")]
    close = df["close"].astype(float)
    ds = [d.date().isoformat() for d in df.index]
    return _Px(
        dates=ds, idx={d: i for i, d in enumerate(ds)},
        open=df["open"].astype(float).to_numpy(),
        close=close.to_numpy(),
        ma5=close.rolling(5).mean().to_numpy(),
        ma10=close.rolling(10).mean().to_numpy(),
    )


def prepare(start: str, end: str, fetch: bool = True,
            log=print) -> SimData:
    """載入 [start, end] 的 panel、regime、K 線."""
    panel = signal_panel.load(start, end)
    if panel.empty:
        raise ValueError(f"signal_panel 在 {start}~{end} 沒有資料")
    meta = signal_panel.load_meta()
    meta = meta[(meta["asof"] >= start) & (meta["asof"] <= end)]
    us_risk = dict(zip(meta["asof"], meta["us_risk"]))
    sources = dict(zip(meta["asof"], meta["source"]))
    asofs = sorted(panel["asof"].unique())

    # 交易日曆：用 2330 的 K 線
    px_start = (date.fromisoformat(start) - timedelta(days=45)).isoformat()
    cal_px = _load_px("2330", px_start, end, fetch)
    if cal_px is None:
        raise ValueError("取不到 2330 K 線，無法建立交易日曆")
    # ★ 2026-12-21：排除休市佔位列（颱風假 Yahoo 會給量 0、四價相同的 K 線，
    # 例如 10-23）—— 否則前一天的訊號會在休市日用前一天收盤價「進場」
    cal_df = price_cache._load("2330", start=px_start)
    dead = set(cal_df.index[cal_df["volume"] <= 0].strftime("%Y-%m-%d"))
    calendar = [d for d in cal_px.dates if d >= start and d not in dead]
    asofs = [a for a in asofs if a not in dead]
    next_day = {}
    for a in asofs:
        nxt = [d for d in calendar if d > a]
        if nxt:
            next_day[a] = nxt[0]

    # regime（每個 asof 一次；detect_regime 自帶快取）
    regime = {}
    for a in asofs:
        r = backtest_filter.detect_regime(as_of_date=a)
        hd, _ = backtest_filter.recommended_hold_days(r)
        regime[a] = (bool(r.allow_long), bool(r.allow_short),
                     float(r.capital_scale or 0), int(hd), r.label)

    # 只載入「最寬門檻下可能被選到」的候選股 K 線
    lo_long = min(GRID["min_long"])
    hi_short = max(GRID["min_short"])
    cand = panel[(panel["score"] >= lo_long) | (panel["score"] <= hi_short)]
    codes = sorted(cand["code"].unique())
    log(f"[ga] panel {len(asofs)} 日、{len(panel)} 列；候選 {len(codes)} 檔載入 K 線")
    px = {}
    for i, c in enumerate(codes, 1):
        p = _load_px(c, px_start, end, fetch)
        if p is not None:
            px[c] = p
        if i % 50 == 0:
            log(f"[ga]   K 線 {i}/{len(codes)}")

    long_rows, short_rows = {}, {}
    cols = ["code", "close", "score", "raw_score", "tiebreak", "industry",
            "wave", "granville", "rr", "target", "rr_stop"]
    for a, g in panel.groupby("asof"):
        g = g.copy()
        g["raw_score"] = g["raw_score"].fillna(g["score"])
        gl = g.sort_values(["raw_score", "tiebreak"], ascending=[False, False])
        gs = g.sort_values(["raw_score", "tiebreak"], ascending=[True, True])
        long_rows[a] = list(gl[cols].itertuples(index=False, name=None))
        short_rows[a] = list(gs[cols].itertuples(index=False, name=None))

    return SimData(asofs=asofs, calendar=calendar, next_day=next_day,
                   regime=regime, us_risk=us_risk, long_rows=long_rows,
                   short_rows=short_rows, px=px, sources=sources)


# ============================================================
# 模擬
# ============================================================
_LONG_BAD_WAVE = ("上升 5 波", "第 5 波上漲")
_SHORT_BAD_WAVE = ("下跌 5 波", "下跌第 5 波")
_LONG_BAD_GV = ("賣出", "#5", "#6", "#7", "#8")
_SHORT_BAD_GV = ("買進", "#1", "#2", "#3", "#4")


def _select(rows: list, side: str, p: dict) -> list:
    """重現 screener 門檻 + apply_all_filters(Lv2/3/5) + R:R 過濾."""
    top_n = p["top_n"]
    if side == "long":
        cand = [r for r in rows if r[2] >= p["min_long"]]
    else:
        cand = [r for r in rows if r[2] <= p["min_short"]]
    cand = cand[:max(top_n * 3, 15)]
    accepted, ind_cnt = [], {}
    for r in cand:
        code, close, score, raw, tb, ind, wave, gv, rr = r[:9]
        if side == "long" and score < backtest_filter.SCORE_LONG_MIN:
            continue
        if side == "short" and score > backtest_filter.SCORE_SHORT_MAX:
            continue
        ind = ind or "未知"
        if ind_cnt.get(ind, 0) >= backtest_filter.INDUSTRY_LIMIT:
            continue
        wave = wave or ""
        gv = gv or ""
        if side == "long":
            if any(s in wave for s in _LONG_BAD_WAVE):
                continue
            if gv and gv != "—" and any(s in gv for s in _LONG_BAD_GV):
                continue
        else:
            if any(s in wave for s in _SHORT_BAD_WAVE):
                continue
            if gv and gv != "—" and any(s in gv for s in _SHORT_BAD_GV):
                continue
        accepted.append(r)
        ind_cnt[ind] = ind_cnt.get(ind, 0) + 1
    if "rr_net" in p:
        use_net = p["rr_net"]
    else:                                # 預設：與實盤 daily_report 一致
        from . import daily_report
        use_net = getattr(daily_report, "RR_NET", False)
    out = []
    for r in accepted:
        rr = r[8]
        if rr is None or (isinstance(rr, float) and math.isnan(rr)):
            out.append(r)                # 缺值放行（與實盤一致）
            continue
        if use_net:
            nr = backtest_filter.net_risk_reward(r[9], r[10], side, rr=rr)
            if nr is not None:
                rr = nr
        if rr >= p["min_rr"]:
            out.append(r)
    return out[:top_n]


def _exit(data: SimData, code: str, i0: int, side: str, entry: float,
          trail: float, hd: int) -> tuple[int, float, str]:
    key = (code, i0, side, entry, trail, hd)
    hit = data.exit_cache.get(key)
    if hit is not None:
        return hit
    px = data.px[code]
    n = len(px.close)
    res = None
    for j in range(i0, min(i0 + hd + 1, n)):
        c = px.close[j]
        m10, m5 = px.ma10[j], px.ma5[j]
        if not (c > 0) or np.isnan(m10):
            continue
        gain = ((c / entry - 1) * 100 if side == "long"
                else (entry / c - 1) * 100)
        ref = m5 if (gain >= trail and not np.isnan(m5)) else m10
        if (side == "long" and c < ref) or (side == "short" and c > ref):
            res = (j, float(c), "ma")
            break
        if j == i0 + hd:
            res = (j, float(c), "cap")
            break
    if res is None:
        res = (n - 1, float(px.close[n - 1]), "open")
    data.exit_cache[key] = res
    return res


def simulate(data: SimData, p: dict, asof_from: str, asof_to: str) -> list[dict]:
    """模擬交易；回傳 asof 落在 [asof_from, asof_to] 的交易.

    ★ 2026-12-21 套用資金上限（與 daily_report._capital_plan() 同規則）：
      基準 = BASE_CAPITAL + 已實現淨損益；可用 = 基準 - 在場部位；
      兩方向想要的金額（基準 x scale）超過可用時等比下修，單邊 < 1 萬不開倉。
      舊版每個 session 各配 100 萬 x scale、不設上限，同時在場可達數倍資金。
    帳本一律從第一個 asof 開始跑，驗證期會承接訓練期的在場部位，
    不會以「空手、滿額資金」起跑而偏樂觀。
    """
    held = {"long": {}, "short": {}}     # code -> 出場日
    book: list[dict] = []                # 全部交易（含窗口前）
    hold_mult = p["hold_mult"]
    # ★ 部位大小規則（2026-12-21）：
    #   pos_frac=None → 舊制「當日可用資金 x scale，平分給當日候選」（12-21 前）
    #   pos_frac=f    → 每筆固定 基準 x f x scale，現金不夠一整筆就略過
    base0 = p.get("base", BASE_CAPITAL)
    if "pos_frac" in p:
        pos_frac = p["pos_frac"]
    else:                                # 預設：與實盤 daily_report 一致
        from . import daily_report
        pos_frac = daily_report.POSITION_FRAC
    sides = ("long",) if p.get("long_only") else ("long", "short")
    max_pos = p.get("max_pos")
    min_fee = p.get("min_fee", 0)
    if "bear_long_scale" in p:
        bear_long_scale = p["bear_long_scale"]
    else:                                # 預設：與實盤一致
        bear_long_scale = getattr(backtest_filter, "BEAR_LONG_SCALE", 0.0)
    if "ban_pause" in p:
        ban_pause = p["ban_pause"]
    else:                                # 預設：與實盤 daily_report 一致
        from . import daily_report
        ban_pause = getattr(daily_report, "SHORT_BAN_PAUSE", False)
    for a in data.asofs:
        if a > asof_to:
            break
        e = data.next_day.get(a)
        if e is None:
            continue
        allow_l, allow_s, scale0, hd0 = data.regime[a][:4]
        reg_label = data.regime[a][4] if len(data.regime[a]) > 4 else ""
        risk = data.us_risk.get(a)
        hd = max(3, int(round(hd0 * hold_mult)))

        # --- 1. 兩個方向的候選與想要的金額 ---
        plan = {}
        for side in sides:
            scale_override = None
            if (side == "long" and not allow_l and bear_long_scale
                    and reg_label == "bear"):
                scale_override = bear_long_scale   # 強空頭也允許少量做多
            elif not (allow_l if side == "long" else allow_s):
                continue
            if (side == "short" and ban_pause
                    and realbacktest.short_ban_active(e)):
                continue                     # 禁空令期間暫停做空
            scale = scale0 if scale_override is None else scale_override
            if side == "long":
                if risk == "high":
                    continue
                if risk == "medium":
                    scale *= 0.5
            if scale <= 0:
                continue
            rows = data.long_rows[a] if side == "long" else data.short_rows[a]
            picks = _select(rows, side, p)
            if picks:
                plan[side] = (scale, picks)
        if not plan:
            continue

        # --- 2. 資金上限：可用 = 基準 - 在場部位（09:08 時仍未出場者）---
        realized = sum(t["pnl_net"] for t in book if t["exit_date"] < e)
        base = base0 + realized
        live_pos = [t for t in book if t["exit_date"] >= e]
        open_amt = sum(t["size"] for t in live_pos)
        available = max(0.0, base - open_amt)
        n_open = len(live_pos)
        want = {s_: base * sc for s_, (sc, _) in plan.items()}
        total = sum(want.values())
        shrink = min(1.0, available / total) if total else 0.0

        # --- 3. 去重、禁空令、建倉 ---
        for side, (scale, picks) in plan.items():
            side_cap = want[side] * shrink
            if pos_frac is None and side_cap < 10_000:
                continue
            resolved = []
            for r in picks:
                code, flat = r[0], r[1]
                if held[side].get(code, "") >= e:
                    continue                     # 同方向仍持有 → 不重複進場
                px = data.px.get(code)
                if px is None or e not in px.idx:
                    continue
                i0 = px.idx[e]
                entry = float(px.open[i0])
                if not (entry > 0):
                    continue
                if (side == "short" and flat
                        and realbacktest.short_ban_active(e)
                        and (flat - entry) > realbacktest.tick_size(flat) * 0.5):
                    continue                     # 禁空令：低於平盤下不了單
                resolved.append((code, i0, entry, r))
            if not resolved:
                continue
            if pos_frac is None:
                sizes = [side_cap / len(resolved)] * len(resolved)
            else:
                sizes = []
                for _ in resolved:
                    tgt = base * pos_frac * scale
                    # 與實盤鎖單一致：現金不夠一整筆就不下、到檔數上限也不下
                    if (max_pos and n_open >= max_pos) or available < tgt:
                        amt = 0.0
                    else:
                        amt = tgt
                    sizes.append(amt)
                    if amt:
                        available -= amt
                        n_open += 1
            for (code, i0, entry, r), per in zip(resolved, sizes):
                if per <= 0:
                    continue
                j, xp, why = _exit(data, code, i0, side, entry,
                                   p["trail_pct"], hd)
                xd = data.px[code].dates[j]
                ret = (xp / entry - 1) if side == "long" else (entry / xp - 1)
                cost = realbacktest.estimate_costs(
                    side, entry, xp, per, j - i0 + 1)["total"]
                if min_fee:                     # 手續費低消（小資零股）
                    cost += 2 * max(0.0, min_fee - per * realbacktest.COMMISSION_RATE)
                pnl = per * ret
                book.append({
                    "asof": a, "entry_date": e, "exit_date": xd,
                    "side": side, "code": code, "entry": entry, "exit": xp,
                    "why": why, "size": per, "pnl": pnl, "cost": cost,
                    "pnl_net": pnl - cost, "days": j - i0 + 1,
                })
                held[side][code] = xd
    return [t for t in book if t["asof"] >= asof_from]


def metrics(trades: list[dict], base: float = BASE_CAPITAL) -> dict:
    n = len(trades)
    if n == 0:
        return {"n": 0, "net": 0.0, "net_pct": 0.0, "net_ex_top": 0.0,
                "net_ex_top_pct": 0.0, "dd_pct": 0.0, "win": 0.0,
                "pf": 0.0, "cost": 0.0, "fitness": -999.0, "n_open": 0}
    df = pd.DataFrame(trades)
    net = float(df["pnl_net"].sum())
    top = float(df["pnl_net"].max())
    net_ex = net - top if top > 0 else net
    daily = df.groupby("exit_date")["pnl_net"].sum().sort_index().cumsum()
    eq = base + daily
    peak = np.maximum.accumulate(np.concatenate([[base], eq.to_numpy()]))
    eqa = np.concatenate([[base], eq.to_numpy()])
    dd = float(((peak - eqa) / peak).max() * 100)
    wins = df.loc[df["pnl_net"] > 0, "pnl_net"].sum()
    losses = -df.loc[df["pnl_net"] < 0, "pnl_net"].sum()
    m = {
        "n": n,
        "net": net, "net_pct": net / base * 100,
        "net_ex_top": net_ex, "net_ex_top_pct": net_ex / base * 100,
        "dd_pct": dd,
        "win": float((df["pnl_net"] > 0).mean() * 100),
        "pf": float(wins / losses) if losses > 0 else float("inf"),
        "cost": float(df["cost"].sum()),
        "n_open": int((df["why"] == "open").sum()),
    }
    m["fitness"] = fitness(m)
    return m


def fitness(m: dict, min_trades: int = MIN_TRADES_FIT) -> float:
    f = m["net_ex_top_pct"] - DD_PENALTY * m["dd_pct"]
    if m["n"] < min_trades:
        f -= (min_trades - m["n"]) * 0.5
    return f


def evaluate(data: SimData, p: dict, window: tuple[str, str],
             min_trades: int = MIN_TRADES_FIT) -> dict:
    m = metrics(simulate(data, p, *window), p.get("base", BASE_CAPITAL))
    m["fitness"] = fitness(m, min_trades) if m["n"] else -999.0
    return m


# ============================================================
# 遺傳演算法
# ============================================================
def run_ga(data: SimData, window: tuple[str, str], seed_params: dict,
           pop_size: int = 30, generations: int = 25, seed: int = 0,
           log=print) -> tuple[dict, dict]:
    rng = random.Random(seed)
    sizes = [len(GRID[g]) for g in GENES]
    cache: dict[tuple, float] = {}

    def fit(ix: tuple) -> float:
        if ix not in cache:
            cache[ix] = evaluate(data, _from_idx(ix), window)["fitness"]
        return cache[ix]

    def rand_ind() -> tuple:
        return tuple(rng.randrange(s) for s in sizes)

    def mutate(ix: tuple) -> tuple:
        out = list(ix)
        for k, s in enumerate(sizes):
            if rng.random() < 0.25:
                if rng.random() < 0.7:
                    out[k] = min(s - 1, max(0, out[k] + rng.choice((-1, 1))))
                else:
                    out[k] = rng.randrange(s)
        return tuple(out)

    def tournament(pop: list) -> tuple:
        return max(rng.sample(pop, 3), key=fit)

    seed_ix = _to_idx(seed_params)
    pop = [seed_ix] + [mutate(seed_ix) for _ in range(pop_size // 3)]
    while len(pop) < pop_size:
        pop.append(rand_ind())

    best = max(pop, key=fit)
    for g in range(generations):
        ranked = sorted(pop, key=fit, reverse=True)
        nxt = ranked[:2]                                    # 菁英保留
        while len(nxt) < pop_size:
            a, b = tournament(pop), tournament(pop)
            child = tuple(x if rng.random() < 0.5 else y for x, y in zip(a, b))
            nxt.append(mutate(child))
        pop = nxt
        gbest = max(pop, key=fit)
        if fit(gbest) > fit(best):
            best = gbest
        if (g + 1) % 5 == 0:
            log(f"[ga] 第 {g + 1:>2} 代 最佳適應度 {fit(best):+.2f}"
                f"（已評估 {len(cache)} 組）")
    info = {"evaluated": len(cache), "best_fitness": fit(best)}
    return _from_idx(best), info


def step_toward(current: dict, target: dict) -> dict:
    """每個參數最多往 GA 最佳值移動一格."""
    out = {}
    for g in GENES:
        ci, ti = GRID[g].index(current[g]), GRID[g].index(target[g])
        ni = ci + (1 if ti > ci else -1 if ti < ci else 0)
        out[g] = GRID[g][ni]
    return out


# ============================================================
# 月度檢查
# ============================================================
def monthly_review(end: str | None = None, fetch: bool = True,
                   seed: int | None = None, log=print) -> dict:
    meta = signal_panel.load_meta()
    if meta.empty:
        raise ValueError("signal_panel 尚無資料")
    end = end or meta["asof"].max()
    start = (date.fromisoformat(end) - timedelta(days=WINDOW_DAYS)).isoformat()
    data = prepare(start, end, fetch=fetch, log=log)
    asofs = data.asofs
    # 最後一個 asof 沒有下一個交易日 → 不能進場
    usable = [a for a in asofs if a in data.next_day]
    cut = int(len(usable) * TRAIN_FRAC)
    train = (usable[0], usable[cut - 1])
    val = (usable[cut], usable[-1])
    n_live = sum(1 for a in asofs if data.sources.get(a) == "live")

    cur = current_params()
    seed = seed if seed is not None else int(end.replace("-", ""))
    log(f"[ga] 訓練期 {train[0]}~{train[1]}，驗證期 {val[0]}~{val[1]}")
    best, info = run_ga(data, train, cur, seed=seed, log=log)
    prop = step_toward(cur, best)

    m = {
        "cur_train": evaluate(data, cur, train),
        "cur_val": evaluate(data, cur, val, MIN_TRADES_VAL),
        "best_train": evaluate(data, best, train),
        "best_val": evaluate(data, best, val, MIN_TRADES_VAL),
        "prop_train": evaluate(data, prop, train),
        "prop_val": evaluate(data, prop, val, MIN_TRADES_VAL),
        "ga": info,
        "n_days": len(asofs), "n_live_days": n_live,
    }

    if m["cur_train"]["n"] < MIN_TRADES_PROPOSE:
        verdict = "insufficient"
    elif prop == cur:
        verdict = "keep"
    elif (m["prop_val"]["fitness"] > m["cur_val"]["fitness"]
          and m["prop_val"]["net_ex_top"] > m["cur_val"]["net_ex_top"]
          and m["prop_val"]["n"] >= MIN_TRADES_VAL):
        verdict = "adjust"
    else:
        verdict = "keep_val_failed"

    run = {
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "train": train, "val": val, "verdict": verdict,
        "current": cur, "ga_best": best, "proposal": prop, "metrics": m,
    }
    return run


# ============================================================
# TG 訊息
# ============================================================
_VERDICT_ZH = {
    "adjust": "建議調整（驗證期勝過現行參數）",
    "keep": "維持現行參數（GA 結果與現行一致）",
    "keep_val_failed": "維持現行參數（GA 建議在驗證期沒有勝出）",
    "insufficient": "樣本不足，本月不提案",
}


def _fmt_v(g: str, v) -> str:
    if g in ("min_rr", "hold_mult"):
        return f"{v:g}"
    if g == "trail_pct":
        return f"{v:g}"
    return str(v)


def format_tg(run: dict) -> str:
    m = run["metrics"]
    cur, best, prop = run["current"], run["ga_best"], run["proposal"]
    # 結論不是「調整」時，候選參數只是 GA 的試算，不該被讀成建議
    lbl = "建議" if run["verdict"] == "adjust" else "候選"
    lines = [
        f"<b>【月度策略檢查】{run['run_at'][:10]}（遺傳演算法）</b>",
        "━━━━━━━━━━━━━━━━━━━",
        f"資料：{m['n_days']} 個交易日（實盤快照 {m['n_live_days']} 日，"
        f"其餘為回補）",
        f"訓練期 {run['train'][0]} ~ {run['train'][1]}",
        f"驗證期 {run['val'][0]} ~ {run['val'][1]}",
        "",
        f"<b>結論：{_VERDICT_ZH[run['verdict']]}</b>",
        "",
        f"<b>參數</b>（現行 → {lbl}；括號為 GA 最佳）",
    ]
    for g in GENES:
        mark = " *" if prop[g] != cur[g] else ""
        lines.append(f"・{GENE_ZH[g]}：{_fmt_v(g, cur[g])} → "
                     f"<b>{_fmt_v(g, prop[g])}</b>（{_fmt_v(g, best[g])}）{mark}")

    def blk(title, a, b):
        out = [f"\n<b>{title}</b>（現行 ／ {lbl}）"]
        out.append(f"・筆數：{a['n']} ／ {b['n']}")
        out.append(f"・含成本淨報酬：{a['net_pct']:+.2f}% ／ {b['net_pct']:+.2f}%")
        out.append(f"・拿掉最大單筆：{a['net_ex_top_pct']:+.2f}% ／ "
                   f"{b['net_ex_top_pct']:+.2f}%")
        out.append(f"・最大回撤：{a['dd_pct']:.2f}% ／ {b['dd_pct']:.2f}%")
        out.append(f"・淨勝率：{a['win']:.1f}% ／ {b['win']:.1f}%")
        out.append(f"・交易成本：{a['cost']:,.0f} ／ {b['cost']:,.0f}")
        return out

    lines += blk("訓練期", m["cur_train"], m["prop_train"])
    lines += blk("驗證期", m["cur_val"], m["prop_val"])
    open_n = m["cur_val"]["n_open"]
    lines += [
        "",
        f"<i>驗證期有 {open_n} 筆尚未出場，以最後收盤估值。</i>" if open_n else "",
        "<i>規則：每個參數每月最多動一格；適應度用「拿掉最大單筆」的淨報酬"
        "扣回撤。這是提案，回覆同意後才會改程式。</i>",
        f"<i>GA 共評估 {m['ga']['evaluated']} 組參數。</i>",
    ]
    return "\n".join(l for l in lines if l is not None)
