"""實盤回測 (Forward Backtest) — 鎖定當下系統推薦，追蹤未來 N 日表現.

設計：
  1. lock_today() — 跑當前選股器，鎖定 top_n 做多 + top_n 做空，存入 SQLite
  2. tracking() — 取所有 open 的回測組合，計算當下 P&L
  3. close_position() — 手動結算（或到期自動結算）

資料表：
  realbt_session (id, lock_date, side, top_n, capital, status, note)
  realbt_holding (session_id, code, name, entry_date, entry_price,
                  exit_date, exit_price, score, position_size)
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Literal

import pandas as pd

from . import live, price_cache, backtest_filter

DB_PATH = Path(__file__).parent.parent / "data" / "realbacktest.db"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
_lock = Lock()

# ============================================================
# 盤前試撮價防護（2026-09-17）
# ============================================================
# 台股 08:30-09:00 為盤前試撮期，MIS API 回的 current 是「試撮參考價」，
# 在早盤委託尚未撮合時會被推到漲跌停上限，並非真實成交價。
#
# 實測損害（08-05~09-03，N=38）：15 筆進場/出場價落在當日 OHLC 區間外，
# 其中 3 筆恰為「前一日收盤 × 1.0999」= 漲停價：
#     佳凌 4976   記錄 45.70  當日實際 37.80-42.00
#     長榮鋼 2211 記錄 88.50  當日實際 80.10-81.20
#     新保 9925   記錄 43.20  當日實際 39.60-40.05
# 以當日開盤價修正後，淨績效由 -14.09% 變成 -18.26%（空單虛胖最嚴重）。
#
# 對策：09:00 開盤後給 8 分鐘讓真實成交價穩定，09:08 之前一律不採信
# MIS 即時價，改走 price_cache / fallback。
TPE_TZ = timezone(timedelta(hours=8))
LIVE_PRICE_SAFE_TIME = dtime(9, 8)


def now_tpe() -> datetime:
    """當前台北時間（GH Actions 跑在 UTC 也正確）."""
    return datetime.now(TPE_TZ)


def live_price_trustworthy(now: datetime | None = None) -> bool:
    """現在是否已過 09:08（= MIS 即時價可信）."""
    n = now or now_tpe()
    return n.time() >= LIVE_PRICE_SAFE_TIME


# ============================================================
# Track Record 重置基準（用戶 2026-08-05 決定重新起算）
# ============================================================
# 系統累積 -96% 之後（多為 07-04~08-04 熊市期間），用戶決定用「Tier1 改善
# 上線後」為新的評估起點，從 100 萬重新起算。之前的 sessions 保留在 DB
# 供歷史參考，但 KPI/資金配置只算 lock_date >= TRACK_RESET_DATE 的。
TRACK_RESET_DATE = "2026-08-05"
TRACK_RESET_CAPITAL = 1_000_000


# ============================================================
# 平盤以下禁空令（2026-11）
# ============================================================
# 金管會三波限空令：
#   2026-11-20 ~ 11-22  有條件 — 個股前一交易日收盤跌幅 >= 3.5%，
#                        隔日不得以低於平盤之價格融券/借券賣出
#   2026-11-23 起        全面 — 所有上市櫃與 TDR 一律不得低於平盤放空
#                        （同時融券保證金 130% -> 150%）
#
# 「不得**低於**前一營業日收盤價」→ **等於平盤是合法的**，只有嚴格低於
# 才下不了單。判定時要留半個檔位的容差，否則 yfinance / MIS 的浮點誤差
# 會把「58.40 vs 58.40」誤判成違規。
#
# 解除時把 SHORT_BAN_UNTIL 設成最後一個適用日即可，不必改邏輯。
SHORT_BAN_SINCE = "2026-11-23"   # None = 未實施
SHORT_BAN_UNTIL = None           # 最後適用日（含）；None = 仍在實施


def tick_size(px: float) -> float:
    """台股升降單位。價格按檔位跳動，差距不足半檔不可能是真實價差。"""
    if px < 10:
        return 0.01
    if px < 50:
        return 0.05
    if px < 100:
        return 0.1
    if px < 500:
        return 0.5
    if px < 1000:
        return 1.0
    return 5.0


def short_ban_active(d: str | None = None) -> bool:
    """指定日（預設今日，台北）是否適用全面平盤以下禁空。"""
    day = d or now_tpe().date().isoformat()
    if not SHORT_BAN_SINCE or day < SHORT_BAN_SINCE:
        return False
    if SHORT_BAN_UNTIL and day > SHORT_BAN_UNTIL:
        return False
    return True


def flat_price(code: str, fallback: float | None = None) -> float | None:
    """平盤 = 前一營業日收盤價。

    優先用 MIS 報價的 yesterday 欄位（交易所原始值）；
    取不到才退回 price_cache 裡「今日之前」的最後一根收盤。
    """
    try:
        q = live.quote(code)
        if q and getattr(q, "yesterday", None):
            y = float(q.yesterday)
            if y > 0:
                return y
    except Exception:
        pass
    try:
        df = price_cache._load(code)
        if df is not None and not df.empty:
            today = now_tpe().date()
            before = df[df.index.date < today]
            prev = _prev_trading_day()
            # 必須是前一交易日的 K 線（2026-12-24：GH 快取可能停在 06-18）
            if not before.empty and (prev is None
                                     or before.index[-1].date() == prev):
                return float(before["close"].iloc[-1])
    except Exception:
        pass
    return float(fallback) if fallback else None


def short_blocked_by_ban(code: str, entry_price: float,
                         fallback: float | None = None,
                         d: str | None = None) -> tuple[bool, str]:
    """這筆空單在禁空令下是否下不了單；回傳 (是否擋下, 說明)."""
    if not short_ban_active(d):
        return False, ""
    flat = flat_price(code, fallback)
    if flat is None:
        return False, ""
    if (flat - entry_price) > tick_size(flat) * 0.5:
        return True, (f"{code} 進場 {entry_price:.2f} < 平盤 {flat:.2f}"
                      f"（{(entry_price / flat - 1) * 100:+.2f}%）")
    return False, ""


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH)
    c.execute("""
        CREATE TABLE IF NOT EXISTS realbt_session (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lock_date TEXT NOT NULL,
            side TEXT NOT NULL,           -- 'long' | 'short'
            top_n INTEGER NOT NULL,
            capital REAL NOT NULL,
            target_exit_date TEXT,        -- 預計結算日
            status TEXT DEFAULT 'open',   -- 'open' | 'closed'
            note TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS realbt_holding (
            session_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            score INTEGER,
            entry_date TEXT NOT NULL,
            entry_price REAL NOT NULL,
            exit_date TEXT,
            exit_price REAL,
            position_size REAL NOT NULL,
            PRIMARY KEY (session_id, code),
            FOREIGN KEY (session_id) REFERENCES realbt_session(id)
        )
    """)
    return c


def _prev_trading_day() -> date | None:
    try:
        days = price_cache._trading_days(date.today())
        return days[-1] if days else None
    except Exception:
        return None


def _quote_last_close(q, prev: date | None) -> float | None:
    """由 MIS 報價取「前一交易日收盤」，依報價日期判斷要用哪個欄位.

    - 報價日期 = 今天（交易日盤前／盤中）→ yesterday 欄位就是前一交易日收盤
    - 報價日期 = 前一交易日（休市日、或今天尚未有報價）→ 那天的成交價就是收盤；
      這時 yesterday 是「再前一天」。2026-12-25 行憲紀念日休市，08:30 報告的 P&L
      因此用了 12-23 收盤（3227 206.0、2329 27.46，應為 12-24 的 204.00 / 27.20）
    - 其他日期 → 不採用
    """
    if not q:
        return None
    qd = getattr(q, "date", None)
    if qd == date.today().isoformat():
        y = q.yesterday
        return float(y) if y and y > 0 else None
    if prev and qd == prev.isoformat():
        c = q.current
        return float(c) if c and c > 0 else None
    return None


def _prev_close(code: str, quote=None) -> tuple[float | None, str | None]:
    """前一交易日官方收盤與日期（MIS 報價，退回快取中該日 K 線）."""
    prev = _prev_trading_day()
    prev_s = prev.isoformat() if prev else None
    try:
        q = quote if quote is not None else live.quotes([code]).get(code)
        px = _quote_last_close(q, prev)
        if px:
            return px, prev_s
    except Exception:
        pass
    try:
        df = price_cache._load(code)
        if not df.empty and prev and df.index[-1].date() == prev:
            return float(df["close"].iloc[-1]), prev_s
    except Exception:
        pass
    return None, None


def _current_price(code: str) -> tuple[float | None, str]:
    """取得即時當前價（用於 P&L 計算）.

    優先順序：
      1. live MIS 即時（盤中或剛收盤後最準確）
      2. price_cache 最新收盤 —— ★ 但必須是「今日」的 K 線

    ★ 2026-09-22：原本 cache fallback 沒有日期檢查，拿到什麼就用什麼。
    配合 live.quotes() 當時漏查上櫃股的 bug，實測 4714 永捷（進場日
    09-21）被拿 09-17 的收盤 11.50 當現價 —— 用比進場日更早的價格算
    進場後的損益。live 的 bug 已修，但這裡的日期檢查是獨立的第二道防線：
    寧可回 None（呼叫端 skip），也不要用過期價格。

    ★ 2026-12-22：09:08 前（盤前試撮期）改用前一交易日官方收盤 ——
    原本 08:30 報告的「進行中實盤回測」P&L 用試撮價算，與同一份報告
    持股段的昨收對不上（12-22 華泰 -0.78% vs -1.7%）。

    回傳 (price, source)，source ∈ {'live', 'cache', 'prev_close'} or (None, 'none').
    """
    if not live_price_trustworthy():
        p, _ = _prev_close(code)
        return (p, "prev_close") if p else (None, "none")
    try:
        qs = live.quotes([code])
        q = qs.get(code)
        if q and q.current and q.current > 0:
            return float(q.current), "live"
    except Exception:
        pass
    try:
        df = price_cache._load(code)
        if not df.empty:
            last_date = df.index[-1].date().isoformat()
            if last_date == date.today().isoformat():
                return float(df["close"].iloc[-1]), "cache"
    except Exception:
        pass
    return None, "none"


@dataclass
class Holding:
    session_id: int
    code: str
    name: str
    score: int
    entry_date: str
    entry_price: float
    exit_date: str | None
    exit_price: float | None
    position_size: float

    def current_price(self) -> float | None:
        """取得即時當前價：優先 live MIS，其次 price_cache 最新收盤."""
        p, _ = _current_price(self.code)
        return p

    def expected_exit_price(self,
                             target_exit_date: str | None) -> float | None:
        """取「持有期到期 vs 今日」較早日期的收盤價（為歷史回測核心邏輯）.

        - target_exit_date 為 None / 未來 → 回最新收盤
        - target_exit_date 已過期 → 回該日（或之前最近交易日）的收盤
        - 防衛：cutoff 早於 entry_date 時回 current_price（避免回未來的負時點價）
        """
        if target_exit_date is None:
            return self.current_price()
        try:
            target_dt = date.fromisoformat(target_exit_date)
        except Exception:
            return self.current_price()
        cutoff = min(target_dt, date.today())
        # 防衛：cutoff 比進場日還早（時鐘異常 / 手動建立的怪資料）→ 回現價
        try:
            entry_dt = date.fromisoformat(self.entry_date)
            if cutoff < entry_dt:
                return self.current_price()
        except Exception:
            pass
        try:
            df = price_cache._load(self.code)
            if df.empty:
                return None
            sub = df[df.index <= pd.Timestamp(cutoff)]
            if sub.empty:
                return None
            # 快取過期（最後一根早於 cutoff 與前一交易日）→ 不回舊價
            last = df.index[-1].date()
            prev = _prev_trading_day()
            floor = min(cutoff, prev) if prev else cutoff
            if last < floor:
                return None
            return float(sub["close"].iloc[-1])
        except Exception:
            return None

    def pnl(self, side: str, ref_price: float | None = None) -> float | None:
        """回傳 P&L (TWD)；ref_price 沒給則用即時價."""
        price = ref_price or self.exit_price or self.current_price()
        if price is None:
            return None
        if side == "long":
            return self.position_size * (price / self.entry_price - 1)
        else:  # short
            return self.position_size * (self.entry_price / price - 1)

    def pnl_pct(self, side: str, ref_price: float | None = None) -> float | None:
        price = ref_price or self.exit_price or self.current_price()
        if price is None:
            return None
        if side == "long":
            return (price / self.entry_price - 1) * 100
        return (self.entry_price / price - 1) * 100


@dataclass
class Session:
    id: int
    lock_date: str
    side: str
    top_n: int
    capital: float
    target_exit_date: str | None
    status: str
    note: str | None


def _live_entry_price(code: str, fallback: float) -> tuple[float | None, str]:
    """取得最真實的進場參考價.

    優先順序：
      1. 今日 MIS 即時 current（盤中或剛收盤）
      2. price_cache 最新收盤（若已是今日）
      3. fallback（screener 報的價，通常是前一交易日收盤）

    ★ 2026-09-17：09:08 之前（盤前試撮期）不採信 MIS 即時價，
      避免把漲跌停試撮參考價記成進場價。
    ★ 2026-12-22：09:08 之後 MIS 沒有成交價（漲跌停鎖死常見）時，原本會一路
      退回「前一交易日收盤」—— 一個當天不可能成交的價格（5202 / 4916 / 2885
      三筆，與實際差約 10%）。改為：成交價 → 今日開盤 → 今日 K 線 → 回 None，
      呼叫端不鎖這檔。fallback 只在 09:08 前（等待逾時）才會用到。

    回傳 (price, source)，source ∈ {'live', 'open', 'eod', 'fallback'}，
    或 (None, 'none')（09:08 後仍拿不到今日價格）.
    """
    trusted = live_price_trustworthy()
    if trusted:
        try:
            quotes = live.quotes([code])
            q = quotes.get(code)
            if q and q.current and q.current > 0:
                return float(q.current), "live"
            if q and q.open and q.open > 0 and q.date == date.today().isoformat():
                return float(q.open), "open"
        except Exception:
            pass
    try:
        df = price_cache._load(code)
        if not df.empty:
            last_date = df.index[-1].date().isoformat()
            if last_date == date.today().isoformat():
                return float(df["close"].iloc[-1]), "eod"
    except Exception:
        pass
    if trusted:
        return None, "none"
    return float(fallback), "fallback"


def lock_session(side: Literal["long", "short"],
                 picks: list[dict],
                 capital: float = 1_000_000,
                 hold_days: int = 5,
                 note: str | None = None,
                 use_live_entry: bool = True,
                 per_stock: float | None = None) -> int:
    """鎖定一個回測 session.

    per_stock: 給定時每檔固定這個金額，最多建 int(capital // per_stock) 檔
      （2026-12-21 起的固定比例部位）；None 時沿用 capital 平分。

    picks: [{'代號': '2330', '名稱': '台積電', '收盤': 2185, '分數': 96}, ...]
    use_live_entry: True 時用今日 MIS 即時價當進場價（避免拿到上一交易日收盤）。
    回傳 session_id.
    """
    today = date.today().isoformat()
    # 用交易日（business day）計算結算日，避免落到週末
    target_exit = (pd.Timestamp(date.today())
                   + pd.tseries.offsets.BDay(hold_days)).date().isoformat()
    if not picks:
        raise ValueError("picks 不可為空")

    # ★ 2026-12-15：先把每檔的進場價解析出來，順便套用平盤以下禁空令。
    # 必須在算 per_stock 之前做 —— 被擋下的檔不該佔用資金額度，
    # 否則剩下的部位會被系統性低估。
    resolved: list[tuple[str, dict, float]] = []
    banned: list[str] = []
    no_price: list[str] = []
    for p in picks:
        code = str(p["代號"])
        ref_price = float(p["收盤"])
        if use_live_entry:
            entry_price, _src = _live_entry_price(code, ref_price)
            if entry_price is None:          # 09:08 後仍無今日成交／開盤價
                no_price.append(code)
                continue
        else:
            entry_price = ref_price
        if side == "short":
            blocked, why = short_blocked_by_ban(code, entry_price, ref_price)
            if blocked:
                banned.append(why)
                continue
        resolved.append((code, p, entry_price))

    if banned:
        print(f"[禁空令] 擋下 {len(banned)} 檔：" + "；".join(banned))
    if no_price:
        print(f"[進場價] 無今日成交／開盤價，不鎖：{'、'.join(no_price)}")
    if not resolved:
        raise ValueError(
            f"今日無可建立之部位（禁空令擋下 {len(banned)} 檔、"
            f"無今日價格 {len(no_price)} 檔）")

    if per_stock:
        resolved = resolved[:max(1, int(capital // per_stock + 1e-9))]
    else:
        per_stock = capital / len(resolved)
    top_n = len(resolved)
    if banned:
        note = ((note or "") +
                f" (禁空令擋下 {len(banned)} 檔)").strip()
    if no_price:
        note = ((note or "") +
                f" (無今日價格不鎖 {'、'.join(no_price)})").strip()

    with _lock, _conn() as c:
        # 同一天同方向只允許一個 open session（防止重複鎖定）
        existing = c.execute(
            "SELECT id FROM realbt_session "
            "WHERE lock_date=? AND side=? AND status='open'",
            (today, side),
        ).fetchone()
        if existing:
            raise ValueError(f"今日已有 {side} session（id={existing[0]}），"
                             f"請先結算舊的或選擇隔日鎖定")

        cur = c.execute(
            "INSERT INTO realbt_session "
            "(lock_date, side, top_n, capital, target_exit_date, "
            " status, note) VALUES (?,?,?,?,?,?,?)",
            (today, side, top_n, capital, target_exit, "open", note),
        )
        sid = cur.lastrowid

        for code, p, entry_price in resolved:
            c.execute(
                "INSERT INTO realbt_holding "
                "(session_id, code, name, score, entry_date, entry_price, "
                " position_size) VALUES (?,?,?,?,?,?,?)",
                (sid, code, str(p["名稱"]),
                 int(p.get("分數", 0)), today,
                 entry_price, per_stock),
            )
    return sid


def check_stop_loss_open_sessions(force_update: bool = False) -> dict:
    """掃描所有 open sessions 的持股，觸發 MA10 技術停損.

    Lv4 自動執行：
      - 多單跌破 MA10 → 立即結算該檔（保留其他持股）
      - 空單突破 MA10 → 立即回補

    force_update=True 時，每檔用 price_cache.get() 強制 fetch 最新 K 線
    （盤中停損 alert 專用；預設 False 用 _load 讀既有 cache）.

    回傳 {session_id: [(code, side, reason, exit_price), ...]}
    """
    from . import indicators
    sessions = list_sessions(status="open")
    triggered: dict = {}
    today = date.today().isoformat()
    for sess in sessions:
        holdings = list_holdings(sess.id)
        for h in holdings:
            if h.exit_price is not None:
                continue
            try:
                if force_update:
                    # 強制取最新 K 線（用於盤中停損 workflow）
                    try:
                        df = price_cache.get(h.code, period="6mo")
                    except Exception:
                        df = price_cache._load(h.code)
                else:
                    df = price_cache._load(h.code)
                if df is None or df.empty:
                    continue
                df = indicators.add_all(df)
                stop, reason = backtest_filter.check_technical_stop(
                    df, sess.side, h.entry_price)
                if stop:
                    cur_price = float(df["close"].iloc[-1])
                    with _lock, _conn() as c:
                        c.execute(
                            "UPDATE realbt_holding SET exit_date=?, "
                            "exit_price=? WHERE session_id=? AND code=?",
                            (today, cur_price, sess.id, h.code),
                        )
                    triggered.setdefault(sess.id, []).append(
                        (h.code, h.name, sess.side, reason, cur_price))
            except Exception:
                continue
        # ★ 2026-09-03：出場改以 MA 移動停利為主後，session 不再靠
        # target_exit_date 到期關閉。若所有持股都已停損出場，必須即時把
        # session 標記 closed —— track_record() 只算 closed sessions，
        # 少這一刀 Track Record 會漏帳（P&L 卡在 open 裡不進 KPI）。
        _close_if_fully_exited(sess.id)
    return triggered


def _close_if_fully_exited(session_id: int) -> bool:
    """所有持股都已出場 → 把 session 標記 closed；回傳是否有變更.

    注意：呼叫端不可持有 _lock（Lock() 非可重入）。
    """
    with _lock, _conn() as c:
        row = c.execute(
            "SELECT COUNT(*) FROM realbt_holding "
            "WHERE session_id=? AND exit_price IS NULL",
            (session_id,),
        ).fetchone()
        if row is None or row[0] != 0:
            return False
        cur = c.execute(
            "UPDATE realbt_session SET status='closed' "
            "WHERE id=? AND status='open'",
            (session_id,),
        )
        return cur.rowcount > 0


def lock_session_historical(side: Literal["long", "short"],
                             as_of_date: str,
                             picks: list[dict],
                             capital: float = 1_000_000,
                             hold_days: int = 5,
                             note: str | None = None) -> int:
    """歷史日期回測：以指定日期當進場日鎖定 session.

    picks: 來自 screener.screen_historical(as_of_date) 的結果
    entry_date 設為 as_of_date；entry_price 為 as_of_date 的收盤價。
    target_exit_date = as_of_date + hold_days。
    """
    try:
        as_of = date.fromisoformat(as_of_date)
    except Exception:
        raise ValueError(f"as_of_date 格式錯誤：{as_of_date}（需 YYYY-MM-DD）")
    # ★ 用交易日（business day）計算 target_exit_date，跟 lock_session 一致
    # 否則 hold_days=5 歷史回測得日曆 5 天 ≠ 實盤回測得交易 5 天
    target_exit = (pd.Timestamp(as_of)
                   + pd.tseries.offsets.BDay(hold_days)).date().isoformat()
    top_n = len(picks)
    if top_n == 0:
        raise ValueError("picks 不可為空")
    per_stock = capital / top_n

    with _lock, _conn() as c:
        # 同一天同方向同 capital 已有 session → 拒絕
        existing = c.execute(
            "SELECT id FROM realbt_session "
            "WHERE lock_date=? AND side=? AND status='open' AND note LIKE ?",
            (as_of_date, side, "%歷史回測%"),
        ).fetchone()
        if existing:
            raise ValueError(
                f"{as_of_date} 已有 {side} 歷史回測 session（id={existing[0]}），"
                f"請先刪除舊的或選擇不同 hold_days")

        full_note = f"歷史回測 ({as_of_date} → {target_exit}) " \
                    + (note or f"持有 {hold_days} 日")
        cur = c.execute(
            "INSERT INTO realbt_session "
            "(lock_date, side, top_n, capital, target_exit_date, "
            " status, note) VALUES (?,?,?,?,?,?,?)",
            (as_of_date, side, top_n, capital, target_exit, "open", full_note),
        )
        sid = cur.lastrowid

        for p in picks:
            c.execute(
                "INSERT INTO realbt_holding "
                "(session_id, code, name, score, entry_date, entry_price, "
                " position_size) VALUES (?,?,?,?,?,?,?)",
                (sid, str(p["代號"]), str(p["名稱"]),
                 int(p.get("分數", 0)),
                 as_of_date,                  # 進場日 = 歷史日期
                 float(p["收盤"]),             # 進場價 = 該日收盤
                 per_stock),
            )
    return sid


# ---------------------------------------------------------------
# TG 自動化：lock / auto-close / track-record
# ---------------------------------------------------------------
AUTO_NOTE_PREFIX = "TG_auto"


def lock_session_auto(side: Literal["long", "short"],
                       picks: list[dict],
                       capital: float = 1_000_000,
                       hold_days: int = 5,
                       note: str | None = None,
                       per_stock: float | None = None) -> int | None:
    """TG 自動 lock — 同日同方向已存在 auto session 則靜默 skip（回傳 None）.

    ★ 防重複部位：先過濾掉「已在其他 open session 有部位」的 code —
    避免系統連續多天推同股 → 各自 lock 進不同 session → 部位變 N 倍集中.
    若過濾後 picks 為空 → 全數已有部位，靜默 skip.

    用於每日 08:30 TG 推送後自動把推薦 picks 紙上交易，後續結算累積 track record.
    """
    today = date.today().isoformat()
    with _lock, _conn() as c:
        existing = c.execute(
            "SELECT id FROM realbt_session "
            "WHERE lock_date=? AND side=? AND note LIKE ?",
            (today, side, f"{AUTO_NOTE_PREFIX}%"),
        ).fetchone()
        if existing:
            return None

        # 收集所有 open TG_auto session 中已有部位的 (code, side)
        # 只擋同 side 的（做多 A 股 + 做空 A 股仍可並存作對沖）
        rows = c.execute("""
            SELECT DISTINCT h.code FROM realbt_holding h
            JOIN realbt_session s ON s.id = h.session_id
            WHERE s.status = 'open'
              AND s.side = ?
              AND s.note LIKE ?
              AND (h.exit_price IS NULL)
        """, (side, f"{AUTO_NOTE_PREFIX}%")).fetchall()
        already_held = {r[0] for r in rows}

    # 過濾 picks
    original_n = len(picks)
    picks_filtered = [p for p in picks
                      if str(p.get('代號', '')).strip() not in already_held]
    skipped_n = original_n - len(picks_filtered)

    if not picks_filtered:
        # 全數已有部位 → 靜默 skip（附錄 log 用）
        return None

    full_note = f"{AUTO_NOTE_PREFIX} {note or ''}".strip()
    if skipped_n > 0:
        full_note += f" (skipped {skipped_n} dup codes)"

    return lock_session(side, picks_filtered, capital=capital,
                         hold_days=hold_days, note=full_note,
                         use_live_entry=True, per_stock=per_stock)


def held_codes(side: str) -> set[str]:
    """open TG_auto session 中同方向仍持有的代號（鎖單去重用）."""
    with _lock, _conn() as c:
        rows = c.execute("""
            SELECT DISTINCT h.code FROM realbt_holding h
            JOIN realbt_session s ON s.id = h.session_id
            WHERE s.status = 'open' AND s.side = ? AND s.note LIKE ?
              AND (h.exit_price IS NULL)
        """, (side, f"{AUTO_NOTE_PREFIX}%")).fetchall()
    return {r[0] for r in rows}


def auto_close_expired() -> list[tuple[int, int, float]]:
    """結算所有已達持有上限（target_exit_date < today）的 open sessions.

    ★ 2026-09-03：target_exit_date 語意改為「最長持有上限」的安全網，
      正常出場應由 check_stop_loss_open_sessions 的 MA 移動停利負責。
      這裡只負責清掉「趨勢一直沒轉、掛到上限」的殭屍部位。

    回傳 [(session_id, n_closed, total_pnl_gross), ...]
    """
    today = date.today()
    closed = []
    for sess in list_sessions(status="open"):
        # 持股已全部出場（MA 停損砍完）→ 直接標記 closed，不必等上限
        if _close_if_fully_exited(sess.id):
            continue
        if not sess.target_exit_date:
            continue
        try:
            target_dt = date.fromisoformat(sess.target_exit_date)
        except Exception:
            continue
        # ★ B1 修：改成 today > target_dt（不含當日）
        # 原本 today >= target_dt 會在 target 當日 08:30 就結算，
        # 此時台股未開盤 → close_session 掉回 price_cache 拿「昨日收盤」
        # → 每筆少算 1 天 P&L，Track Record 系統性偏低。
        # 改成 target_dt+1 天再結，那時 target 當日 K 線已入庫。
        if today <= target_dt:
            continue
        try:
            n, pnl = close_session(sess.id)
            closed.append((sess.id, n, pnl))
        except Exception:
            continue
    return closed


def track_record(days: int | None = None,
                  auto_only: bool = True,
                  since: str | None = None) -> dict | None:
    """彙整系統累積績效（僅 closed sessions）.

    Args:
        days: 取最近 N 日 lock_date 的 sessions；None = 全部
        auto_only: True 只算 TG 自動 lock 的（排除手動回測）
        since: 只算 lock_date >= 此日期（'YYYY-MM-DD'）；配合 TRACK_RESET_DATE
               達成「重置起算」效果

    回傳：
        {
            "n_sessions": int,
            "n_holdings": int,         # 展開到單檔
            "win": int, "lose": int,
            "win_rate": float,         # 0-100
            "avg_return_pct": float,   # 單檔平均報酬 %
            "best": float, "worst": float,
            "period_days": int | None,
        }
        若無資料回傳 None.
    """
    sessions = list_sessions(status="closed")
    if auto_only:
        sessions = [s for s in sessions
                    if s.note and AUTO_NOTE_PREFIX in s.note]
    if days:
        cutoff = (date.today() - timedelta(days=days)).isoformat()
        sessions = [s for s in sessions if s.lock_date >= cutoff]
    if since:
        sessions = [s for s in sessions if s.lock_date >= since]

    win = lose = 0
    pcts: list[float] = []
    for sess in sessions:
        for h in list_holdings(sess.id):
            if h.exit_price is None or h.entry_price <= 0:
                continue
            if sess.side == "long":
                pct = (h.exit_price / h.entry_price - 1) * 100
            else:
                pct = (h.entry_price / h.exit_price - 1) * 100
            pcts.append(pct)
            if pct > 0:
                win += 1
            else:
                lose += 1

    if not pcts:
        return None
    return {
        "n_sessions": len(sessions),
        "n_holdings": len(pcts),
        "win": win, "lose": lose,
        "win_rate": win / len(pcts) * 100,
        "avg_return_pct": sum(pcts) / len(pcts),
        "best": max(pcts),
        "worst": min(pcts),
        "period_days": days,
    }


def reanchor_entry_prices(session_id: int) -> dict:
    """以最新 MIS 即時價（或今日收盤）重置 session 的進場價.

    用於：第一次鎖定時拿到的是前一交易日收盤，需校正為今日真實成交價。
    回傳 {code: (old_price, new_price, source)}.
    """
    sess = get_session(session_id)
    if not sess:
        raise ValueError(f"找不到 session {session_id}")
    if sess.status == "closed":
        raise ValueError(f"session {session_id} 已結算，不可校正")

    today = date.today().isoformat()
    holdings = list_holdings(session_id)
    changes: dict = {}
    with _lock, _conn() as c:
        for h in holdings:
            new_price, src = _live_entry_price(h.code, h.entry_price)
            if new_price is None or src == "fallback":
                # 沒有更新的資料源，跳過
                changes[h.code] = (h.entry_price, h.entry_price, src)
                continue
            if abs(new_price - h.entry_price) < 0.001:
                changes[h.code] = (h.entry_price, h.entry_price, src)
                continue
            c.execute(
                "UPDATE realbt_holding SET entry_price=?, entry_date=? "
                "WHERE session_id=? AND code=?",
                (new_price, today, session_id, h.code),
            )
            changes[h.code] = (h.entry_price, new_price, src)
    return changes


def list_sessions(status: str | None = None) -> list[Session]:
    q = "SELECT id, lock_date, side, top_n, capital, target_exit_date, status, note FROM realbt_session"
    params: tuple = ()
    if status:
        q += " WHERE status=?"
        params = (status,)
    q += " ORDER BY lock_date DESC, id DESC"
    with _lock, _conn() as c:
        rows = c.execute(q, params).fetchall()
    return [Session(*r) for r in rows]


def get_session(session_id: int) -> Session | None:
    with _lock, _conn() as c:
        r = c.execute(
            "SELECT id, lock_date, side, top_n, capital, target_exit_date, "
            "status, note FROM realbt_session WHERE id=?",
            (session_id,),
        ).fetchone()
    return Session(*r) if r else None


def list_holdings(session_id: int) -> list[Holding]:
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT session_id, code, name, score, entry_date, entry_price, "
            "exit_date, exit_price, position_size "
            "FROM realbt_holding WHERE session_id=? ORDER BY score DESC",
            (session_id,),
        ).fetchall()
    return [Holding(*r) for r in rows]


def close_session(session_id: int) -> tuple[int, float]:
    """以即時 live MIS（盤中或剛收盤）結算所有持股；回傳 (結算檔數, 總 P&L 毛利).

    與 session_summary 同樣使用 live → cache fallback 策略，避免結算時拿到
    過期的 EOD 收盤而誤算 P&L。
    """
    sess = get_session(session_id)
    if not sess:
        raise ValueError(f"找不到 session {session_id}")
    if sess.status == "closed":
        return 0, 0.0
    today = date.today().isoformat()
    holdings = list_holdings(session_id)
    open_codes = [h.code for h in holdings if h.exit_price is None]
    # ★ 2026-12-22：到期結算在 08:30（09:08 前）執行時，MIS current 是盤前
    # 試撮價（8422 11-24 記成 21.65，前日收 21.00、當日 22.25~22.95 都不是）。
    # 09:08 前改用前一交易日（= 持有上限當天）的官方收盤，出場日記成該日。
    pre_open = not live_price_trustworthy()
    exit_day: dict = {}
    live_map: dict = {}
    if open_codes:
        try:
            qs = live.quotes(open_codes)
        except Exception:
            qs = {}
        for code in open_codes:
            q = qs.get(code)
            if pre_open:
                px, d = _prev_close(code, quote=q)
                if px:
                    live_map[code], exit_day[code] = px, d or today
            elif q and q.current and q.current > 0:
                live_map[code] = float(q.current)

    total_pnl = 0.0
    closed = 0
    skipped: list[str] = []
    with _lock, _conn() as c:
        for h in holdings:
            if h.exit_price is not None:
                continue
            cur = live_map.get(h.code)
            if cur is None and not pre_open:
                # fallback: price_cache 最新收盤 —— ★ 必須是今日
                # 2026-09-22：原本沒有日期檢查，會把數日前的收盤寫成
                # exit_price。改為「拿不到今日價就 skip，保持 open」
                # （寧可晚一天結算，不要記錯出場價）。
                try:
                    df = price_cache._load(h.code)
                    if not df.empty:
                        last_date = df.index[-1].date().isoformat()
                        if last_date == today:
                            cur = float(df["close"].iloc[-1])
                except Exception:
                    pass
            if cur is None:
                skipped.append(h.code)
                continue
            c.execute(
                "UPDATE realbt_holding SET exit_date=?, exit_price=? "
                "WHERE session_id=? AND code=?",
                (exit_day.get(h.code, today), cur, session_id, h.code),
            )
            pnl = h.pnl(sess.side, ref_price=cur)
            if pnl is not None:
                total_pnl += pnl
            closed += 1
        # ★ 2026-09-22：仍有持股拿不到「今日」價格 → 保持 open，
        # 等下一輪（08:30 / 13:30）再結，避免用過期價格記錯出場價。
        if not skipped:
            c.execute(
                "UPDATE realbt_session SET status='closed' WHERE id=?",
                (session_id,),
            )
    if skipped:
        print(f"[close_session #{session_id}] {len(skipped)} 檔無今日價格，"
              f"保持 open 待下輪結算：{', '.join(skipped)}")
    return closed, total_pnl


def session_summary(session_id: int) -> dict:
    """單一 session 的彙整：總 P&L、勝率、最佳/最差檔.

    批次抓 live 報價（一次 API 取所有 holdings），再退到 price_cache。
    """
    sess = get_session(session_id)
    if not sess:
        return {}
    holdings = list_holdings(session_id)
    if not holdings:
        return {}

    # 批次抓 live MIS（10 檔以內一次 API 解決，比 holding-by-holding 快數倍）
    # ★ 2026-12-24：09:08 前 MIS 的 current 是盤前試撮價（12-23、12-24 公開報告的
    # P&L 都用了它，3227 記 210.0 / 208.0，官方收盤 209.5 / 206.0）。
    # 12-22 只修了 _current_price()，這裡是另一條路徑 → 09:08 前改用昨收。
    open_codes = [h.code for h in holdings if h.exit_price is None]
    trusted = live_price_trustworthy()
    prev_day = _prev_trading_day()
    live_map: dict = {}
    if open_codes:
        try:
            qs = live.quotes(open_codes)
            for code, q in qs.items():
                if not q:
                    continue
                px = (q.current if trusted
                      else _quote_last_close(q, prev_day))   # 休市日也正確
                if px and px > 0:
                    live_map[code] = float(px)
        except Exception:
            pass

    # 持有期到期判斷：歷史回測 / 普通回測共用
    target_exit_passed = False
    if sess.target_exit_date:
        try:
            target_dt = date.fromisoformat(sess.target_exit_date)
            target_exit_passed = date.today() >= target_dt
        except Exception:
            pass

    def _ref_price(h: Holding) -> tuple[float | None, str]:
        if h.exit_price is not None:
            return h.exit_price, "exit"
        # 若持有期已到期 → 用 target_exit_date 那日收盤（鎖定 P&L）
        # 否則 → 用 live MIS 或 price_cache 最新（追蹤中）
        if target_exit_passed:
            p = h.expected_exit_price(sess.target_exit_date)
            if p is not None:
                return p, "expired"
        if h.code in live_map:
            return live_map[h.code], ("live" if trusted else "prev_close")
        # 快取退路必須是正確日期：09:08 後要今日、09:08 前要前一交易日
        # （GH 快取從 06-18 快照起跑，沒有日期檢查會拿到半年前的收盤）
        try:
            df = price_cache._load(h.code)
            if not df.empty:
                want = date.today() if trusted else prev_day
                if want and df.index[-1].date() == want:
                    return float(df["close"].iloc[-1]), "cache"
                if not trusted and want:
                    sub = df[df.index.date <= want]
                    if not sub.empty and sub.index[-1].date() == want:
                        return float(sub["close"].iloc[-1]), "cache"
        except Exception:
            pass
        return None, "none"

    # 計算實際持有天數（用交易日）
    today_dt = pd.Timestamp(date.today())
    lock_dt = pd.Timestamp(sess.lock_date)
    actual_hold_days = max(0, (today_dt - lock_dt).days)

    rows = []
    total_pnl_gross = 0.0
    total_costs = 0.0
    win = 0
    flat = 0
    miss = 0
    for h in holdings:
        cur, src = _ref_price(h)
        if cur is None:
            miss += 1
            rows.append({
                "code": h.code, "name": h.name, "score": h.score,
                "entry": h.entry_price, "now": None,
                "pct": None, "pnl": None, "cost": 0,
                "net": None, "source": "no_data",
            })
            continue
        pct = h.pnl_pct(sess.side, ref_price=cur)
        pnl_gross = h.pnl(sess.side, ref_price=cur) or 0
        # 估算進出場成本
        costs = estimate_costs(sess.side, h.entry_price, cur,
                                h.position_size, actual_hold_days)
        cost_total = costs["total"]
        pnl_net = pnl_gross - cost_total
        if pnl_net > 1:
            win += 1
        elif pnl_net > -1:
            flat += 1
        total_pnl_gross += pnl_gross
        total_costs += cost_total
        rows.append({
            "code": h.code, "name": h.name, "score": h.score,
            "entry": h.entry_price, "now": cur,
            "pct": pct, "pnl": pnl_gross,
            "cost": cost_total, "net": pnl_net,
            "source": src,
        })
    df = pd.DataFrame(rows)
    valid = len(holdings) - miss
    lose = valid - win - flat
    total_pnl_net = total_pnl_gross - total_costs
    return {
        "session": sess,
        "holdings_df": df,
        "total_pnl": total_pnl_gross,           # 毛利
        "total_costs": total_costs,             # 總成本
        "total_pnl_net": total_pnl_net,         # 淨利（扣手續費 / 證交稅 / 借券）
        "total_return_pct": total_pnl_gross / sess.capital * 100,
        "total_return_net_pct": total_pnl_net / sess.capital * 100,
        "actual_hold_days": actual_hold_days,
        "win": win, "lose": lose, "flat": flat, "no_data": miss,
        "win_rate": (win / valid * 100) if valid else 0,
        "final_capital": sess.capital + total_pnl_net,
    }


def delete_session(session_id: int) -> None:
    """刪除整個 session（含 holdings）— 慎用。"""
    with _lock, _conn() as c:
        c.execute("DELETE FROM realbt_holding WHERE session_id=?",
                  (session_id,))
        c.execute("DELETE FROM realbt_session WHERE id=?", (session_id,))


# ---------------------------------------------------------------
# 交易成本估算（台股實際費率）
# ---------------------------------------------------------------
COMMISSION_RATE = 0.001425   # 手續費 0.1425% (買、賣各收一次)
TAX_RATE_LONG = 0.003        # 證交稅 0.3%（賣出時）
TAX_RATE_SHORT = 0.0015      # 當沖賣出證交稅減半 0.15%；融券先不用稅
SHORT_BORROW_ANNUAL = 0.06   # 融券借券費年化 ~6%（券商而異）


def estimate_costs(side: str, entry_price: float, exit_price: float,
                   position_size: float, hold_days: int) -> dict:
    """估算單一持股的進出場成本.

    side='long': 買進 + 賣出 → 手續費×2 + 賣出證交稅
    side='short': 融券賣出 + 回補買進 → 手續費×2 + 賣出證交稅 + 借券利息
    回傳 {commission, tax, borrow, total}.
    """
    # 手續費（買 + 賣各一次）
    commission = (position_size + position_size *
                  (exit_price / entry_price)) * COMMISSION_RATE
    if side == "long":
        # 賣出端的部位金額 ≈ position_size * (exit/entry)
        tax = position_size * (exit_price / entry_price) * TAX_RATE_LONG
        borrow = 0.0
    else:
        tax = position_size * TAX_RATE_LONG  # 融券回補時賣出端是進場
        borrow = position_size * SHORT_BORROW_ANNUAL * (hold_days / 365)
    total = commission + tax + borrow
    return {
        "commission": commission, "tax": tax, "borrow": borrow,
        "total": total,
    }


# ---------------------------------------------------------------
# GitHub 備份 (與 ohlcv.db 同機制)
# ---------------------------------------------------------------
REPO_PATH = "data/realbacktest.db"


def auto_restore() -> tuple[bool, str]:
    """雲端啟動時若本機 DB 為空，從 GitHub 還原."""
    from . import storage
    if not storage.is_configured():
        return False, "未設定 GitHub secrets"
    # 沒有 sessions 表示空 DB
    try:
        with _lock, _conn() as c:
            row = c.execute(
                "SELECT COUNT(*) FROM realbt_session").fetchone()
        if row and row[0] > 0:
            return False, f"本機已有 {row[0]} 個 sessions"
    except Exception:
        pass
    return storage.download_db(DB_PATH, repo_path=REPO_PATH)


def backup_now(message: str | None = None) -> tuple[bool, str]:
    """立即備份回測 DB 至 GitHub."""
    from . import storage
    if not storage.is_configured():
        return False, "未設定 GitHub secrets"
    try:
        with _lock, _conn() as c:
            n_sess = c.execute(
                "SELECT COUNT(*) FROM realbt_session").fetchone()[0]
            n_hold = c.execute(
                "SELECT COUNT(*) FROM realbt_holding").fetchone()[0]
    except Exception:
        n_sess, n_hold = 0, 0
    msg = message or f"realbacktest.db ({n_sess} sessions, {n_hold} holdings)"
    return storage.upload_db(DB_PATH, message=msg, repo_path=REPO_PATH,
                              auto_compress=False)  # 小 DB 不需 gzip
