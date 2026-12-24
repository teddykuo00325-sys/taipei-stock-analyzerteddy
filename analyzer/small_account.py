"""小資＆零股波段（20 萬虛擬帳戶）— 2026-12-19 新增.

定位：跟隨主系統的「做多」訊號，用零股依風險算股數，獨立追蹤績效。
  - 只做多：零股不能信用交易（不能融券放空）
  - 主系統當日不允許做多（regime / 美股跳空高風險）→ 不買，維持現金
  - 每筆最多虧總資金 RISK_PCT（以操作停損 rr_stop 距離換算股數）
  - 最多 MAX_POSITIONS 檔、單檔上限 MAX_PER_POSITION，剩下留現金
  - 出場規則與主系統相同：收盤跌破 MA10（獲利 >= 收緊點改 MA5），或持有上限

資料存在 realbacktest.db 的 small_position 表（該 DB 已由兩支 workflow commit 回 repo）。

時序：
  08:30  plan()        → 公開報告顯示「今日可買」（以前一日收盤為參考價）
  09:08  lock_today()  → 用即時價建立部位（跟主系統鎖單同一時點）
  08:30 / 13:30 check_exits() → MA 停損 / 持有上限出場
"""
from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd

from . import backtest_filter, price_cache, realbacktest

CAPITAL = 200_000
RISK_PCT = 0.015            # 每筆最多虧總資金 1.5%（= 3,000 元）
# ★ 2026-12-21：3 檔 x 7 萬 → 10 檔 x 2 萬。最多 3 檔時大部分訊號跟不到、
# 結果最靠運氣；walk-forward 訓練 +2.39% → +5.23%、驗證 -0.52% → -0.16%，
# 拿掉最大單筆與回撤也較佳。2 萬的手續費 28 元 > 低消 20，不被低消吃成本。
MAX_POSITIONS = 10
MAX_PER_POSITION = 20_000
MIN_ORDER = 5_000           # 單筆低於此金額不下（手續費低消占比過高）
FEE_RATE = 0.001425
MIN_FEE = 20                # 保守值；許多券商零股低消 1 元，實際成本會更低
TAX_RATE = 0.003
FALLBACK_STOP_PCT = 0.07    # 取不到操作停損時的預設停損距離


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(realbacktest.DB_PATH)
    c.execute("""
        CREATE TABLE IF NOT EXISTS small_position (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            open_date TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT,
            shares INTEGER NOT NULL,
            entry_price REAL NOT NULL,
            stop_ref REAL,
            target REAL,
            hold_cap_date TEXT,
            exit_date TEXT,
            exit_price REAL,
            exit_reason TEXT,
            cost REAL,
            pnl_net REAL,
            note TEXT
        )""")
    return c


def fee(amount: float) -> int:
    return max(MIN_FEE, int(amount * FEE_RATE))


def round_trip_cost(entry_amt: float, exit_amt: float) -> int:
    return fee(entry_amt) + fee(exit_amt) + int(exit_amt * TAX_RATE)


# ============================================================
# 帳戶狀態
# ============================================================
def positions(open_only: bool | None = None) -> pd.DataFrame:
    q = "SELECT * FROM small_position"
    if open_only is True:
        q += " WHERE exit_date IS NULL"
    elif open_only is False:
        q += " WHERE exit_date IS NOT NULL"
    q += " ORDER BY id"
    with realbacktest._lock, _conn() as c:
        return pd.read_sql_query(q, c)


def account() -> dict:
    allp = positions()
    op = allp[allp["exit_date"].isna()]
    cl = allp[allp["exit_date"].notna()]
    realized = float(cl["pnl_net"].sum()) if not cl.empty else 0.0
    invested = 0.0
    for r in op.itertuples():
        amt = r.shares * r.entry_price
        invested += amt + fee(amt)
    equity = CAPITAL + realized
    return {
        "equity": equity, "realized": realized,
        "cash": equity - invested, "invested": invested,
        "n_open": len(op), "n_closed": len(cl),
        "start": allp["open_date"].min() if not allp.empty else None,
    }


def _last_bar(code: str) -> tuple[pd.DataFrame | None, float | None]:
    """前一交易日收盤與指標；K 線不是前一交易日（過期）就回 (None, None).

    2026-12-24：原本直接 _load()，GH 上不在選股範圍的持股會讀到 06-18 的快照
    （3227 報昨收 225.00，實際 209.50）。改用 price_cache.settled()。
    """
    try:
        from . import indicators
        df, fresh = price_cache.settled(code)
        if df is None or not fresh:
            return None, None
        df = indicators.add_all(df)
        return df, float(df["close"].iloc[-1])
    except Exception:
        return None, None


# ============================================================
# 08:30 計畫
# ============================================================
@dataclass
class PlanItem:
    code: str
    name: str
    shares: int
    ref_price: float
    amount: float
    stop: float
    stop_is_fallback: bool
    target: float | None
    max_loss: float


def plan(long_picks: list[dict], proceed: bool, capital_scale: float,
         skip_reason: str = "") -> dict:
    """依主系統做多推薦算出今日零股買進計畫."""
    acct = account()
    op = positions(open_only=True)
    held = set(op["code"].astype(str)) if not op.empty else set()
    out = {"items": [], "skipped": [], "reason": "", "account": acct}

    if not proceed or (capital_scale or 0) <= 0:
        out["reason"] = skip_reason or "主系統今日不做多"
        return out
    slots = MAX_POSITIONS - len(op)
    if slots <= 0:
        out["reason"] = f"持股已滿 {MAX_POSITIONS} 檔，今日不加碼"
        return out
    cands = [p for p in long_picks if str(p.get("代號")) not in held]
    if not cands:
        out["reason"] = ("今日推薦都已持有" if long_picks
                         else "今日沒有合格的做多標的")
        return out

    cash_left = acct["cash"]
    budget = acct["equity"] * RISK_PCT * capital_scale
    for p in cands:
        if len(out["items"]) >= slots:
            break
        code = str(p.get("代號"))
        name = str(p.get("名稱", code))
        ref = float(p.get("收盤") or 0)
        if ref <= 0:
            continue
        diag = p.get("_diag")
        stop = getattr(diag, "rr_stop", None) if diag else None
        if stop is None:
            stop = p.get("操作停損")
        fb = False
        if not stop or not (0 < stop < ref):
            stop, fb = ref * (1 - FALLBACK_STOP_PCT), True
        target = getattr(diag, "target_price", None) if diag else None
        risk_ps = ref - stop
        shares = int(budget // risk_ps)
        cap_amt = min(MAX_PER_POSITION, cash_left)
        shares = min(shares, int(cap_amt // (ref * (1 + FEE_RATE))))
        amt = shares * ref
        if shares < 1:
            out["skipped"].append(f"{code} {name}：一股 {ref:,.0f} 元超過可用額度")
            continue
        if amt < MIN_ORDER:
            out["skipped"].append(f"{code} {name}：算出金額 {amt:,.0f} 元太小")
            continue
        out["items"].append(PlanItem(
            code=code, name=name, shares=shares, ref_price=ref, amount=amt,
            stop=float(stop), stop_is_fallback=fb,
            target=float(target) if target else None,
            max_loss=shares * risk_ps + round_trip_cost(amt, shares * stop)))
        cash_left -= amt + fee(amt)
    if not out["items"] and not out["reason"]:
        out["reason"] = "資金或價格條件不符，今日不買"
    return out


# ============================================================
# 09:08 建倉
# ============================================================
def lock_today(plan_result: dict, hold_days: int) -> list[str]:
    msgs = []
    items: list[PlanItem] = plan_result.get("items") or []
    if not items:
        return msgs
    today = date.today().isoformat()
    cap_date = (pd.Timestamp(date.today())
                + pd.tseries.offsets.BDay(hold_days)).date().isoformat()
    cash = account()["cash"]
    with realbacktest._lock, _conn() as c:
        for it in items:
            dup = c.execute(
                "SELECT 1 FROM small_position WHERE open_date=? AND code=?",
                (today, it.code)).fetchone()
            if dup:
                continue
            px, src = realbacktest._live_entry_price(it.code, it.ref_price)
            if px is None:               # 09:08 後仍無今日成交／開盤價
                msgs.append(f"small {it.code} 無今日價格略過")
                continue
            shares = it.shares
            while shares > 0 and shares * px + fee(shares * px) > cash:
                shares -= 1
            if shares < 1:
                msgs.append(f"small {it.code} 現金不足略過")
                continue
            c.execute(
                "INSERT INTO small_position (open_date, code, name, shares, "
                "entry_price, stop_ref, target, hold_cap_date, note) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (today, it.code, it.name, shares, px, it.stop, it.target,
                 cap_date, f"entry_src={src}"))
            cash -= shares * px + fee(shares * px)
            msgs.append(f"small {it.code} {shares}股@{px:.2f}")
    return msgs


# ============================================================
# 出場
# ============================================================
def check_exits(force_update: bool = False) -> list[tuple]:
    """MA 移動停利 / 持有上限. 回傳 [(code, name, reason, exit_price, ret_pct)]."""
    from . import indicators
    op = positions(open_only=True)
    out = []
    today = date.today().isoformat()
    # 09:08 前（08:30 報告）：用前一交易日定稿收盤判斷，K 線過期就不判斷。
    # 2026-12-24 前這裡直接 _load()，GH 上不在選股範圍的持股只讀到 06-18 快照
    # → 被「建倉日之後沒有 K 線」擋掉，08:30 的出場檢查等於沒做。
    pre_open = not realbacktest.live_price_trustworthy()
    for r in op.itertuples():
        try:
            if pre_open:
                df, fresh = price_cache.settled(r.code)
                if df is None or not fresh:
                    continue
            elif force_update:
                try:
                    df = price_cache.get(r.code, period="6mo")
                except Exception:
                    df = price_cache._load(r.code)
            else:
                df = price_cache._load(r.code)
            if df is None or df.empty:
                continue
            last_d = df.index[-1].date().isoformat()
            if last_d < r.open_date:
                continue            # 還沒有建倉日之後的 K 線
            df = indicators.add_all(df)
            stop, why = backtest_filter.check_technical_stop(
                df, "long", r.entry_price)
            if not stop and r.hold_cap_date and today > r.hold_cap_date:
                stop, why = True, f"持有上限 {r.hold_cap_date} 到期"
            if not stop:
                continue
            xp = float(df["close"].iloc[-1])
            entry_amt = r.shares * r.entry_price
            exit_amt = r.shares * xp
            cost = round_trip_cost(entry_amt, exit_amt)
            pnl = exit_amt - entry_amt - cost
            with realbacktest._lock, _conn() as c:
                c.execute(
                    "UPDATE small_position SET exit_date=?, exit_price=?, "
                    "exit_reason=?, cost=?, pnl_net=? WHERE id=?",
                    (last_d, xp, why, cost, pnl, r.id))   # 出場日 = 用來判斷的那根 K 線
            out.append((r.code, r.name, why, xp,
                        (xp / r.entry_price - 1) * 100))
        except Exception:
            continue
    return out


# ============================================================
# TG 區塊
# ============================================================
def _shares_txt(n: int) -> str:
    if n >= 1000:
        lots, odd = divmod(n, 1000)
        return (f"{n:,} 股（{lots} 張整股" + (f" + {odd} 股零股）" if odd else "）"))
    return f"{n:,} 股"


def section_public(plan_result: dict, regime_zh: str = "") -> str:
    acct = plan_result.get("account") or account()
    lines = ["\n<b>【小資零股波段】20 萬帳戶</b>（只做多，零股不能放空）"]
    items: list[PlanItem] = plan_result.get("items") or []
    if items:
        lines.append(f"今日可買（09:08 後以盤中零股限價單分批掛）")
        for i, it in enumerate(items, 1):
            stop_pct = (it.stop / it.ref_price - 1) * 100
            tgt = (f"｜目標 {it.target:,.2f}" if it.target else "")
            fb = "（預設 7%）" if it.stop_is_fallback else ""
            lines.append(
                f" {i}. <b>{it.code} {it.name}</b> 買 {_shares_txt(it.shares)}，"
                f"參考價 {it.ref_price:,.2f}，約 {it.amount:,.0f} 元")
            lines.append(
                f"    停損 {it.stop:,.2f}（{stop_pct:+.1f}%）{fb}{tgt}"
                f"｜最多虧約 {it.max_loss:,.0f} 元")
    else:
        why = plan_result.get("reason") or "今日不買"
        pre = f"大盤 {regime_zh}：" if regime_zh else ""
        lines.append(f"今日不買：{pre}{why}")
    for s in plan_result.get("skipped") or []:
        lines.append(f" ・略過 {s}")

    op = positions(open_only=True)
    if not op.empty:
        lines.append(f"持有中 {len(op)} 檔")
        for r in op.itertuples():
            df, last = _last_bar(r.code)
            if last is None:
                lines.append(f" ・{r.code} {r.name} {r.shares:,} 股，成本 {r.entry_price:,.2f}"
                             f"（K 線未更新，暫不顯示出場線）")
                continue
            lv = backtest_filter.exit_levels(df, "long", r.entry_price)
            if not lv:
                lines.append(f" ・{r.code} {r.name} {r.shares:,} 股，成本 {r.entry_price:,.2f}")
                continue
            lines.append(
                f" ・{r.code} {r.name} {r.shares:,} 股，成本 {r.entry_price:,.2f}，"
                f"昨收 {last:,.2f}（{lv['gain_pct']:+.1f}%）")
            lines.append(
                f"    {lv['role']}：收盤跌破 {lv['ref_name']} {lv['ref']:,.2f} 出場"
                f"（約 {lv['line_gain_pct']:+.1f}%）"
                + ("" if lv["tightened"] else
                   f"；漲到 {lv['tighten_price']:,.2f} 後改用 MA5 收緊"))

    cl = positions(open_only=False)
    if not cl.empty:
        since = (date.today() - timedelta(days=4)).isoformat()
        recent = cl[cl["exit_date"] >= since]
        if not recent.empty:
            lines.append("近日出場")
            for r in recent.itertuples():
                ret = (r.exit_price / r.entry_price - 1) * 100
                why = "持有到期" if "持有上限" in (r.exit_reason or "") else "跌破均線"
                lines.append(f" ・{r.exit_date[5:]} {r.code} {r.name} {why}，{ret:+.1f}%")

    lines.append(f"可用現金約 {acct['cash']:,.0f} 元")
    lines.append(f"<i>規則：每筆最多虧總資金 {RISK_PCT*100:.1f}%；最多 "
                 f"{MAX_POSITIONS} 檔、單檔上限 {MAX_PER_POSITION/10000:.0f} 萬；"
                 f"出場與主系統相同（MA10，獲利 10% 後改 MA5）</i>")
    return "\n".join(lines)


def section_private() -> str:
    acct = account()
    if acct["n_open"] == 0 and acct["n_closed"] == 0:
        return (f"\n<b>【小資帳戶績效】</b>起始 {CAPITAL/10000:.0f} 萬，"
                f"尚未有交易")
    op = positions(open_only=True)
    unreal = 0.0
    for r in op.itertuples():
        _, last = _last_bar(r.code)
        if last is not None:
            ea, xa = r.shares * r.entry_price, r.shares * last
            unreal += xa - ea - round_trip_cost(ea, xa)
    cl = positions(open_only=False)
    nav = acct["equity"] + unreal
    lines = [f"\n<b>【小資帳戶績效】</b>起始 {CAPITAL/10000:.0f} 萬"
             f"（{acct['start']} 開始）",
             f"   淨值 <b>{nav:,.0f}</b>（{(nav/CAPITAL-1)*100:+.2f}%）"
             f"｜已實現 {acct['realized']:+,.0f}｜未實現 {unreal:+,.0f}（扣出場成本）"]
    if not cl.empty:
        win = (cl["pnl_net"] > 0).mean() * 100
        lines.append(f"   已出場 {len(cl)} 筆，淨勝率 {win:.1f}%，"
                     f"成本合計 {cl['cost'].sum():,.0f}")
    lines.append(f"   持有 {acct['n_open']} 檔，現金 {acct['cash']:,.0f}")
    return "\n".join(lines)
