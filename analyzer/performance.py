"""系統累積績效計算 — 用於 Web 端「📊 系統績效儀表板」.

資料來源：realbacktest.db 的 closed sessions，過濾 note 含 'TG_auto'。

對外 API：
    holdings_df()         — 全部 closed holdings flat dataframe（含 side, regime）
    sessions_df()         — session 層級 aggregate
    equity_curve()        — 系統資金曲線（固定基準 + 逐日已實現損益）
    twii_benchmark()      — 同期 TWII 漲跌幅，normalize 到起始 1.0
    win_rate_by()         — 依 side / regime 分群勝率
    max_drawdown()        — 最大回撤金額 / %
    summary_kpis()        — 頂部 4 個關鍵指標
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

import pandas as pd

from . import realbacktest


# ============================================================
# 資料載入
# ============================================================
def _regime_label_at(d: str) -> str:
    """retroactive regime lookup.

    可能回傳：'bull' | 'bear' | 'sideways' | 'weak_bull' | 'weak_bear'
    （2026-08 起新增 weak_bull/weak_bear 中間層）
    """
    try:
        from . import backtest_filter
        # ★ 2026-12-21：鎖單在 08:30~09:08，當下只看得到「前一交易日」收盤。
        # 舊版用 as_of=鎖單日 → 把鎖單當天收盤也算進去，標籤往後錯一天
        # （例：11-13 的多單當下是整理盤，卻被標成強空頭）。
        prev = (pd.Timestamp(d) - pd.Timedelta(days=1)).date().isoformat()
        r = backtest_filter.detect_regime(as_of_date=prev)
        return r.label
    except Exception:
        return "unknown"


def holdings_df(auto_only: bool = True,
                 since: str | None = None) -> pd.DataFrame:
    """全部 closed holdings → flat dataframe.

    Args:
        since: 只納入 lock_date >= 此日期 (YYYY-MM-DD) 的 sessions；
               用於 TRACK_RESET_DATE 之後重新起算.

    每列一檔持股，欄位：
        session_id, lock_date, exit_date, side, regime,
        code, name, entry_price, exit_price, position_size,
        return_pct, pnl,           # 毛利 (gross)
        cost, return_net_pct, pnl_net   # 淨利 (扣手續費/稅/借券費)
        hold_days
    """
    sessions = realbacktest.list_sessions(status="closed")
    if auto_only:
        sessions = [
            s for s in sessions
            if s.note and realbacktest.AUTO_NOTE_PREFIX in s.note
        ]
    if since:
        sessions = [s for s in sessions if s.lock_date >= since]
    if not sessions:
        return pd.DataFrame(columns=[
            "session_id", "lock_date", "exit_date", "side", "regime",
            "code", "name", "entry_price", "exit_price", "position_size",
            "return_pct", "pnl", "cost", "return_net_pct", "pnl_net",
            "hold_days",
        ])
    # 預先批次 regime lookup（同一 lock_date 多 session 共用）
    unique_dates = {s.lock_date for s in sessions}
    regime_map = {d: _regime_label_at(d) for d in unique_dates}

    rows = []
    for sess in sessions:
        for h in realbacktest.list_holdings(sess.id):
            if (h.exit_price is None or h.entry_price is None
                    or h.entry_price <= 0):
                continue
            if sess.side == "long":
                pct = (h.exit_price / h.entry_price - 1) * 100
            else:
                pct = (h.entry_price / h.exit_price - 1) * 100
            pnl = h.position_size * pct / 100
            # 持有天數（用日曆日近似；做空借券費要用日曆日）
            try:
                hd = (pd.Timestamp(h.exit_date or sess.target_exit_date)
                      - pd.Timestamp(h.entry_date)).days
                hd = max(1, hd)
            except Exception:
                hd = 5
            # 交易成本（手續費 + 證交稅 + 借券費）
            costs = realbacktest.estimate_costs(
                sess.side, h.entry_price, h.exit_price,
                h.position_size, hd)
            cost_total = costs["total"]
            pnl_net = pnl - cost_total
            # 淨報酬率 = 淨損益 / 本金
            net_pct = pnl_net / h.position_size * 100
            rows.append({
                "session_id": sess.id,
                "lock_date": sess.lock_date,
                "exit_date": h.exit_date or sess.target_exit_date,
                "side": sess.side,
                "regime": regime_map.get(sess.lock_date, "unknown"),
                "code": h.code,
                "name": h.name,
                "entry_price": h.entry_price,
                "exit_price": h.exit_price,
                "position_size": h.position_size,
                "return_pct": pct,
                "pnl": pnl,
                "cost": cost_total,
                "return_net_pct": net_pct,
                "pnl_net": pnl_net,
                "hold_days": hd,
            })
    df = pd.DataFrame(rows)
    if not df.empty:
        df["lock_date"] = pd.to_datetime(df["lock_date"])
        df["exit_date"] = pd.to_datetime(df["exit_date"])
    return df


def sessions_df(auto_only: bool = True,
                 since: str | None = None) -> pd.DataFrame:
    """session 層級 aggregate：每筆 session 平均報酬 / 總 P&L (毛/淨) / 命中率."""
    h = holdings_df(auto_only=auto_only, since=since)
    if h.empty:
        return pd.DataFrame()
    g = h.groupby(["session_id", "lock_date", "exit_date", "side", "regime"])
    sess = g.agg(
        n_holdings=("code", "count"),
        avg_return_pct=("return_pct", "mean"),
        avg_return_net_pct=("return_net_pct", "mean"),
        total_pnl=("pnl", "sum"),
        total_pnl_net=("pnl_net", "sum"),
        total_cost=("cost", "sum"),
        capital=("position_size", "sum"),
        win=("return_net_pct", lambda s: int((s > 0).sum())),
        lose=("return_net_pct", lambda s: int((s <= 0).sum())),
    ).reset_index()
    sess["session_return_pct"] = sess["total_pnl"] / sess["capital"] * 100
    sess["session_return_net_pct"] = sess["total_pnl_net"] / sess["capital"] * 100
    sess = sess.sort_values("exit_date").reset_index(drop=True)
    return sess


# ============================================================
# 累積績效曲線
# ============================================================
def equity_curve(initial_capital: float = 1.0,
                  auto_only: bool = True,
                  use_net: bool = True,
                  since: str | None = None) -> pd.DataFrame:
    """系統資金曲線 — 固定資金基準 + 逐日累積已實現損益.

    ★ 2026-09-17 方法論修正
    ------------------------------------------------------------------
    舊做法：取 sessions_df 的 session 報酬率逐筆 `cumprod()` 複利。
    這等同假設「全額押第 1 個 session → 結清 → 全額押第 2 個 → …」，
    但實際上 session 是**並行**的（08-05~09-17 期間平均 4.8 個同時在場、
    最高 10 個），每個只用一部分資金。依序複利會把虧損放大約 2 倍：
        逐筆複利  -66.63%
        實際加總  -32.11%   （淨 P&L -321,059 / 基準 100 萬）

    受影響的不只是這個百分比 —— `summary_kpis()` 的 total_return_* 與
    max_dd_*，以及 daily_report 用 total_return_net_pct 推算的「當前
    基準資金」（資金配置建議的分母）全都連動偏誤。

    新做法：把帳戶視為固定 TRACK_RESET_CAPITAL 的現金帳戶，每筆持股
    出場時把該筆淨損益記入，得到真正的組合淨值曲線。

    注意：Sharpe / Sortino / Profit Factor 走的是 `risk_metrics()`，
    以**逐筆持股報酬**計算，不經過本函式，故不受此次修正影響。

    use_net=True 用淨損益（扣手續費/稅/借券費）；False 用毛損益。
    since='YYYY-MM-DD' 只納入 lock_date >= 該日期的 sessions。
    回傳 columns: date, equity, equity_gross, session_return_pct
        （session_return_pct 現為「當日組合報酬 %」）
    """
    h = holdings_df(auto_only=auto_only, since=since)
    if h.empty:
        return pd.DataFrame(columns=[
            "date", "equity", "equity_gross", "session_return_pct"])

    base = float(realbacktest.TRACK_RESET_CAPITAL)
    d = (h.groupby("exit_date")[["pnl", "pnl_net"]]
         .sum().sort_index().cumsum().reset_index())

    d["equity_gross"] = initial_capital * (1 + d["pnl"] / base)
    d["equity_net"] = initial_capital * (1 + d["pnl_net"] / base)
    d["equity"] = d["equity_net"] if use_net else d["equity_gross"]

    # 當日組合報酬 %（相對前一日淨值）
    d["session_return_pct"] = d["equity"].pct_change().fillna(
        d["equity"] / initial_capital - 1) * 100

    out = d[["exit_date", "equity", "equity_gross",
             "session_return_pct"]].rename(columns={"exit_date": "date"})
    return out.reset_index(drop=True)


def twii_benchmark(start: str, end: str,
                   normalize_to: float = 1.0) -> pd.DataFrame:
    """同期間 ^TWII 漲跌幅，normalize 到 normalize_to 為基準.

    Returns df with columns: date, twii_close, twii_norm
    """
    try:
        import yfinance as yf
        # end +1 day for inclusive
        end_plus = (pd.Timestamp(end) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        df = yf.Ticker("^TWII").history(start=start, end=end_plus)
        if df.empty:
            return pd.DataFrame()
        df = df.reset_index()
        if df["Date"].dt.tz is not None:
            df["Date"] = df["Date"].dt.tz_localize(None)
        first_close = float(df["Close"].iloc[0])
        df["twii_norm"] = df["Close"] / first_close * normalize_to
        return df[["Date", "Close", "twii_norm"]].rename(
            columns={"Date": "date", "Close": "twii_close"})
    except Exception:
        return pd.DataFrame()


def twii_matched_return(auto_only: bool = True,
                          since: str | None = None) -> float | None:
    """「同金額、同進出日、同方向改做加權指數」的累積報酬 %（固定本金加總）.

    ★ 2026-12-21 方法論修正（與 09-17 equity_curve 同一類錯誤）：
      舊版把每個 session 期間的 TWII 漲跌「逐筆連乘」，但 session 是並行的
      （平均約 5 個同時在場），同一段大盤跌幅被重複複利 → 08-05~12-18
      算出 TWII -92.83%、Alpha +189.50%，明顯不合理。舊版也不分多空，
      大盤下跌對空單其實是有利的。

    新算法與 summary_kpis().total_return_net_pct 同口徑：
      每筆已出場持股 → position_size × 方向 × TWII(進場日開盤 → 出場日收盤)
      全部加總 ÷ TRACK_RESET_CAPITAL。
    兩邊差額 = 選股本身的貢獻（大盤對照未扣成本，對系統是保守的比法）。
    """
    h = holdings_df(auto_only=auto_only, since=since)
    if h.empty:
        return None
    h = h[h["exit_date"].notna() & h["position_size"].notna()]
    if h.empty:
        return None
    try:
        import yfinance as yf
        first = pd.Timestamp(h["lock_date"].min())
        last = pd.Timestamp(h["exit_date"].max()) + pd.Timedelta(days=3)
        df = yf.Ticker("^TWII").history(start=first.strftime("%Y-%m-%d"),
                                        end=last.strftime("%Y-%m-%d"))
        if df.empty:
            return None
        if df.index.tz is not None:
            df.index = df.index.tz_localize(None)
        df.index = pd.to_datetime(df.index).normalize()
    except Exception:
        return None
    from .realbacktest import TRACK_RESET_CAPITAL
    pnl = 0.0
    for r in h.itertuples():
        e_dt = pd.Timestamp(r.lock_date).normalize()
        x_dt = pd.Timestamp(r.exit_date).normalize()
        seg = df[(df.index >= e_dt) & (df.index <= x_dt)]
        if seg.empty:
            continue
        o = float(seg["Open"].iloc[0]) or float(seg["Close"].iloc[0])
        ret = float(seg["Close"].iloc[-1]) / o - 1
        sign = 1 if r.side == "long" else -1
        pnl += float(r.position_size) * sign * ret
    return pnl / TRACK_RESET_CAPITAL * 100


def open_exposure(auto_only: bool = True) -> tuple[float, int]:
    """目前仍在場的部位總額（以進場金額計）與檔數."""
    total, n = 0.0, 0
    for sess in realbacktest.list_sessions(status="open"):
        if auto_only and not (sess.note or "").startswith(
                realbacktest.AUTO_NOTE_PREFIX):
            continue
        for h in realbacktest.list_holdings(sess.id):
            if h.exit_price is None and h.position_size:
                total += float(h.position_size)
                n += 1
    return total, n


def capital_usage(auto_only: bool = True,
                  since: str | None = None) -> dict | None:
    """系統實際同時動用的資金，以及「以實際用量計」的報酬率.

    ★ 2026-12-21 新增：total_return_net_pct 以 TRACK_RESET_CAPITAL（100 萬）
      為分母，但每天鎖單都各自配 100 萬 x capital_scale，session 並行時
      同時在場的部位會遠超過 100 萬（08-05~12-18 平均 338 萬、最高 703 萬）。
      照字面跟單需要準備的是「最高同時在場金額」，報酬率應以它為分母。
    """
    spans = []   # (進場日, 出場日或今天, 金額)
    today = pd.Timestamp(date.today())
    for status in ("closed", "open"):
        for sess in realbacktest.list_sessions(status=status):
            if auto_only and not (sess.note or "").startswith(
                    realbacktest.AUTO_NOTE_PREFIX):
                continue
            if since and sess.lock_date < since:
                continue
            for h in realbacktest.list_holdings(sess.id):
                if not h.position_size:
                    continue
                x = pd.Timestamp(h.exit_date) if h.exit_date else today
                spans.append((pd.Timestamp(h.entry_date or sess.lock_date),
                              x, float(h.position_size)))
    if not spans:
        return None
    start = min(s[0] for s in spans)
    days = pd.bdate_range(start, today)
    exp = pd.Series(0.0, index=days)
    for e, x, size in spans:
        exp[(exp.index >= e) & (exp.index <= x)] += size
    hd = holdings_df(auto_only=auto_only, since=since)
    net = float(hd["pnl_net"].sum()) if not hd.empty else 0.0
    peak = float(exp.max())
    avg = float(exp[exp > 0].mean()) if (exp > 0).any() else 0.0
    return {
        "avg_exposure": avg, "peak_exposure": peak,
        "peak_date": exp.idxmax().date().isoformat(),
        "net_pnl": net,
        "ret_on_peak_pct": net / peak * 100 if peak else 0.0,
        "ret_on_avg_pct": net / avg * 100 if avg else 0.0,
    }


# ============================================================
# 分群勝率
# ============================================================
def win_rate_by(dim: Literal["side", "regime"],
                 auto_only: bool = True) -> pd.DataFrame:
    """依 side ('long'|'short') 或 regime ('bull'|'bear'|'sideways') 分群."""
    h = holdings_df(auto_only=auto_only)
    if h.empty:
        return pd.DataFrame()
    g = h.groupby(dim)
    out = g.agg(
        n_holdings=("code", "count"),
        win=("return_pct", lambda s: int((s > 0).sum())),
        lose=("return_pct", lambda s: int((s <= 0).sum())),
        avg_return_pct=("return_pct", "mean"),
        median_return_pct=("return_pct", "median"),
        std_return_pct=("return_pct", "std"),
        best_pct=("return_pct", "max"),
        worst_pct=("return_pct", "min"),
    ).reset_index()
    out["win_rate"] = out["win"] / out["n_holdings"] * 100
    return out


# ============================================================
# 最大回撤
# ============================================================
@dataclass
class Drawdown:
    max_dd_pct: float       # 負數，如 -12.5
    peak_date: str          # 高點日期
    trough_date: str        # 谷底日期
    recovery_date: str | None  # 復原至 peak 的日期；None=尚未復原


def max_drawdown(equity: pd.Series, dates: pd.Series) -> Drawdown:
    """從 equity 序列計算最大回撤.

    equity / dates 須對齊，長度相同。
    """
    if equity.empty or len(equity) < 2:
        return Drawdown(0.0, "", "", None)
    running_max = equity.cummax()
    dd = (equity - running_max) / running_max * 100
    idx_min = int(dd.idxmin())
    max_dd = float(dd.iloc[idx_min])
    trough_date = pd.Timestamp(dates.iloc[idx_min]).strftime("%Y-%m-%d")
    # peak 為 trough 之前 running_max 等於該點 max 的最早日
    peak_val = float(running_max.iloc[idx_min])
    peak_idx = int(equity.iloc[:idx_min + 1].eq(peak_val).idxmax())
    peak_date = pd.Timestamp(dates.iloc[peak_idx]).strftime("%Y-%m-%d")
    # recovery: 從 trough 開始之後，何時 equity 重回 peak_val
    after = equity.iloc[idx_min + 1:]
    rec_match = after[after >= peak_val]
    recovery_date = (pd.Timestamp(dates.iloc[rec_match.index[0]])
                     .strftime("%Y-%m-%d")) if not rec_match.empty else None
    return Drawdown(max_dd, peak_date, trough_date, recovery_date)


# ============================================================
# 風險調整指標 (Sharpe / Sortino / Profit Factor)
# ============================================================
RISK_FREE_ANNUAL = 0.02   # 台灣 1 年期定存約 1.5-2%
TRADES_PER_YEAR_BASE = 50  # 5 日持有平均 ≈ 50 趟/年（用於年化）


def risk_metrics(initial_capital: float = 1.0,
                  auto_only: bool = True,
                  use_net: bool = True,
                  since: str | None = None) -> dict:
    """計算風險調整指標.

    use_net=True 用淨報酬（扣交易成本，反映真實風險回報）

    Returns dict:
      sharpe: Sharpe Ratio（年化，越大越好；> 1.0 算好；> 2.0 優秀）
      sortino: Sortino Ratio（只懲罰下行波動；> 1.5 算好）
      profit_factor: 毛利 / 毛損（> 1.5 算好；> 2.0 很好）
      max_consec_loss: 最長連續虧損次數
      avg_hold_days: 平均持有天數（用於年化）
      n_trades: 樣本數（< 30 統計上無意義）
    """
    h = holdings_df(auto_only=auto_only, since=since)
    if h.empty:
        return {
            "sharpe": 0.0, "sortino": 0.0,
            "profit_factor": 0.0,
            "max_consec_loss": 0, "avg_hold_days": 0,
            "n_trades": 0,
        }
    col = "return_net_pct" if use_net else "return_pct"
    returns = h[col].astype(float)
    avg_hold = float(h["hold_days"].mean()) if "hold_days" in h.columns else 5.0
    # 年化趟數：250 交易日 / 平均持有日數
    trades_per_year = 250 / max(avg_hold, 1)
    rf_per_trade = RISK_FREE_ANNUAL / trades_per_year * 100  # %
    excess = returns - rf_per_trade

    # Sharpe（年化）
    std_ret = float(returns.std()) if len(returns) > 1 else 0
    sharpe = (
        float(excess.mean()) / std_ret * (trades_per_year ** 0.5)
        if std_ret > 0 else 0.0
    )
    # Sortino — 只用下行波動
    downside = returns[returns < rf_per_trade]
    downside_std = float(downside.std()) if len(downside) > 1 else 0
    sortino = (
        float(excess.mean()) / downside_std * (trades_per_year ** 0.5)
        if downside_std > 0 else 0.0
    )
    # Profit Factor
    wins = returns[returns > 0].sum()
    losses = abs(returns[returns < 0].sum())
    profit_factor = float(wins / losses) if losses > 0 else float("inf")

    # 最長連續虧損
    is_loss = (returns <= 0).astype(int).tolist()
    max_consec = 0
    cur = 0
    for x in is_loss:
        cur = cur + 1 if x else 0
        max_consec = max(max_consec, cur)

    return {
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "profit_factor": round(profit_factor, 2)
                          if profit_factor != float("inf") else float("inf"),
        "max_consec_loss": max_consec,
        "avg_hold_days": round(avg_hold, 1),
        "n_trades": len(returns),
        "trades_per_year": round(trades_per_year, 1),
    }


# ============================================================
# 頂部 KPIs
# ============================================================
def summary_kpis(initial_capital: float = 1.0,
                  auto_only: bool = True,
                  since: str | None = None) -> dict:
    """4 個關鍵指標：總報酬（毛/淨）/ 勝率 / 平均單檔報酬 / 最大回撤."""
    h = holdings_df(auto_only=auto_only, since=since)
    if h.empty:
        return {
            "n_sessions": 0,
            "n_holdings": 0,
            "total_return_pct": 0.0,
            "total_return_net_pct": 0.0,
            "win_rate": 0.0,
            "win_rate_net": 0.0,
            "avg_return_pct": 0.0,
            "avg_return_net_pct": 0.0,
            "max_dd_pct": 0.0,
            "max_dd_pct_gross": 0.0,
            "max_dd_peak": "",
            "max_dd_trough": "",
            "first_date": None,
            "last_date": None,
        }
    eq_net = equity_curve(initial_capital=initial_capital,
                          auto_only=auto_only, use_net=True, since=since)
    dd_net = max_drawdown(eq_net["equity"], eq_net["date"])
    dd_gross = max_drawdown(eq_net["equity_gross"], eq_net["date"])
    total_return_net = (float(eq_net["equity"].iloc[-1])
                        - initial_capital) / initial_capital * 100
    total_return_gross = (float(eq_net["equity_gross"].iloc[-1])
                          - initial_capital) / initial_capital * 100
    win_gross = int((h["return_pct"] > 0).sum())
    win_net = int((h["return_net_pct"] > 0).sum())
    risk = risk_metrics(initial_capital=initial_capital,
                        auto_only=auto_only, use_net=True, since=since)
    return {
        "n_sessions": h["session_id"].nunique(),
        "n_holdings": len(h),
        "total_return_pct": total_return_gross,
        "total_return_net_pct": total_return_net,
        "win_rate": win_gross / len(h) * 100,
        "win_rate_net": win_net / len(h) * 100,
        "avg_return_pct": float(h["return_pct"].mean()),
        "avg_return_net_pct": float(h["return_net_pct"].mean()),
        "max_dd_pct": dd_net.max_dd_pct,
        "max_dd_pct_gross": dd_gross.max_dd_pct,
        "max_dd_peak": dd_net.peak_date,
        "max_dd_trough": dd_net.trough_date,
        "first_date": pd.Timestamp(h["lock_date"].min()).strftime("%Y-%m-%d"),
        "last_date": pd.Timestamp(h["exit_date"].max()).strftime("%Y-%m-%d"),
        # Risk-adjusted（淨）
        "sharpe": risk["sharpe"],
        "sortino": risk["sortino"],
        "profit_factor": risk["profit_factor"],
        "max_consec_loss": risk["max_consec_loss"],
        "avg_hold_days": risk["avg_hold_days"],
    }
