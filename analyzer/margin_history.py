"""融資融券每日餘額歷史 — SQLite 累積，給維度 5（5/20 日趨勢）使用.

設計：
  - TWSE OpenAPI MI_MARGN 只給「當日」資料
  - 累積 ≥ 20 日後，趨勢分數才會啟用

★ 2026-12-21 改由 fill_from_twse() 補齊：
  GH Actions 從未保存本 DB（不在 .gitignore 白名單、storage 備份也沒接上），
  每次執行都是空的 → 5/20 日趨勢維度在實盤恆為 0。原本的 append_today 又以
  「執行日」記錄 openapi 資料（08:30 拿到的是前一交易日）→ 日期錯位。
  現在 screener.screen() 每次評分前呼叫 fill_from_twse()，用證交所歷史版
  （帶真實日期）補齊最近 FILL_DAYS 個交易日；已有的日期不重抓，GH 上約 1 分鐘。

對外 API：
  append_today(df)         — 把 margin.snapshot() 結果存入今日資料
  load(code, days=30)      — 取單股近 N 日歷史
  load_bulk(codes, days)   — 批次取多檔
  stats()                  — 統計（行數 / 日期範圍）
  cross_section_today()    — 取今日全市場資料（給動態分位數用）
  auto_restore() / backup_now()  — GitHub 備份/還原
"""
from __future__ import annotations

import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path
from threading import Lock

import pandas as pd

DB_PATH = Path(__file__).parent.parent / "data" / "margin_history.db"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
_lock = Lock()
REPO_PATH = "data/margin_history.db"


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH)
    c.execute("""
        CREATE TABLE IF NOT EXISTS margin_daily (
            code TEXT NOT NULL,
            date TEXT NOT NULL,
            margin_today INTEGER,
            margin_prev INTEGER,
            margin_buy INTEGER,
            margin_sell INTEGER,
            margin_quota INTEGER,
            short_today INTEGER,
            short_prev INTEGER,
            short_buy INTEGER,
            short_sell INTEGER,
            short_quota INTEGER,
            day_trade_offset INTEGER,
            PRIMARY KEY (code, date)
        )
    """)
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_md_code_date "
        "ON margin_daily(code, date)"
    )
    return c


def append_today(df: pd.DataFrame, today: str | None = None) -> int:
    """把 margin.snapshot() 的 df 存入今日資料.

    重複日期：INSERT OR REPLACE（同一天可重複呼叫，最後一次覆蓋）
    回傳新增/更新筆數.
    """
    if df is None or df.empty:
        return 0
    today = today or date.today().isoformat()
    rows = []
    for _, r in df.iterrows():
        code = str(r.get("Code", "")).strip()
        if not code or not code.isdigit():
            continue
        rows.append((
            code, today,
            int(r.get("MarginToday", 0) or 0),
            int(r.get("MarginPrev", 0) or 0),
            int(r.get("MarginBuy", 0) or 0),
            int(r.get("MarginSell", 0) or 0),
            int(r.get("MarginQuota", 0) or 0),
            int(r.get("ShortToday", 0) or 0),
            int(r.get("ShortPrev", 0) or 0),
            int(r.get("ShortBuy", 0) or 0),
            int(r.get("ShortSell", 0) or 0),
            int(r.get("ShortQuota", 0) or 0),
            int(r.get("DayTradeOffset", 0) or 0),
        ))
    if not rows:
        return 0
    with _lock, _conn() as c:
        c.executemany(
            "INSERT OR REPLACE INTO margin_daily VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
    return len(rows)


def load(code: str, days: int = 30, asof: str | None = None) -> pd.DataFrame:
    """取單股近 N 日資料（DataFrame，依日期升冪）；asof 給定時只取該日（含）以前."""
    code = str(code).strip()
    end = date.fromisoformat(asof) if asof else date.today()
    cutoff = (end - timedelta(days=days * 2)).isoformat()
    q = ("SELECT date, margin_today, margin_prev, margin_buy, margin_sell, "
         "margin_quota, short_today, short_prev, short_buy, short_sell, "
         "short_quota, day_trade_offset "
         "FROM margin_daily WHERE code=? AND date>=? AND date<=? "
         "ORDER BY date")
    with _lock, _conn() as c:
        df = pd.read_sql_query(q, c, params=[code, cutoff,
                                             asof or "9999-12-31"])
    if df.empty:
        return df
    df["date"] = pd.to_datetime(df["date"])
    df.set_index("date", inplace=True)
    return df.tail(days)


def load_bulk(codes: list[str], days: int = 30) -> dict[str, pd.DataFrame]:
    """批次取多檔歷史；回傳 {code: df}（缺資料的 code 不出現於回傳）."""
    codes = [str(c).strip() for c in codes]
    if not codes:
        return {}
    placeholders = ",".join("?" * len(codes))
    cutoff = (date.today() - timedelta(days=days * 2)).isoformat()
    q = (f"SELECT code, date, margin_today, margin_prev, margin_buy, "
         f"margin_sell, margin_quota, short_today, short_prev, short_buy, "
         f"short_sell, short_quota, day_trade_offset "
         f"FROM margin_daily WHERE code IN ({placeholders}) AND date>=? "
         f"ORDER BY code, date")
    with _lock, _conn() as c:
        df = pd.read_sql_query(q, c, params=codes + [cutoff])
    if df.empty:
        return {}
    df["date"] = pd.to_datetime(df["date"])
    out: dict[str, pd.DataFrame] = {}
    for code, sub in df.groupby("code"):
        sub = sub.set_index("date").drop(columns=["code"])
        out[str(code)] = sub.tail(days)
    return out


FILL_DAYS = 22          # 趨勢要 20 日；多留 2 日容錯
_MIN_ROWS_PER_DAY = 500 # 少於這個數視為不完整、重抓
_filled: set[str] = set()


def _days_with_data() -> set[str]:
    with _lock, _conn() as c:
        return {r[0] for r in c.execute(
            "SELECT date FROM margin_daily GROUP BY date HAVING COUNT(*) >= ?",
            (_MIN_ROWS_PER_DAY,))}


def fill_from_twse(n_days: int = FILL_DAYS, today: date | None = None,
                   start: str | None = None, pause: float = 1.5,
                   log=print) -> dict:
    """用證交所歷史版 MI_MARGN 補齊最近 n_days 個交易日（不含 today）.

    start 給定時改補 start 起到昨天的全部交易日（本機回補用；交易日取
    price_cache 的 2330 K 線，排除量 0 的休市佔位列）。同一程序內只補一次。
    回傳 {"need", "fetched", "failed", "have"}；失敗不拋例外（趨勢維度退回 0）.
    """
    from . import margin
    today = today or date.today()
    key = f"{today}|{n_days}|{start}"
    if key in _filled:
        return {"need": 0, "fetched": 0, "failed": [], "have": 0, "cached": True}
    try:
        if start:
            from . import price_cache
            cal = price_cache._load("2330", start=start)
            days = [d.date().isoformat() for d, v in zip(cal.index, cal["volume"])
                    if v > 0 and d.date() < today]
        else:
            from . import integrity
            days = [d.isoformat() for d in integrity.trading_days(today)][-n_days:]
    except Exception as e:
        log(f"[margin_history] 交易日曆失敗：{e}")
        return {"need": 0, "fetched": 0, "failed": ["calendar"], "have": 0}
    have = _days_with_data()
    todo = [d for d in days if d not in have]
    fetched, failed = 0, []
    for i, d in enumerate(todo):
        try:
            df = margin.fetch_for(d)
            if df.empty:
                failed.append(d)
            else:
                append_today(df, today=d)
                fetched += 1
        except Exception as e:
            failed.append(d)
            log(f"[margin_history] {d} 失敗：{str(e)[:80]}")
        if i < len(todo) - 1:
            time.sleep(pause)
    if not failed:
        _filled.add(key)
    res = {"need": len(todo), "fetched": fetched, "failed": failed,
           "have": len(days) - len(todo) + fetched}
    log(f"[margin_history] 融資歷史 {res['have']}/{len(days)} 日"
        f"（本次補 {fetched}，失敗 {len(failed)}）")
    return res


def cross_section_today() -> pd.DataFrame:
    """取今日全市場 margin 餘額分布（給動態分位數計算用）.

    若今日尚未 append，自動往前找最新的一日。
    """
    with _lock, _conn() as c:
        latest = c.execute(
            "SELECT MAX(date) FROM margin_daily").fetchone()
    if not latest or not latest[0]:
        return pd.DataFrame()
    q = ("SELECT code, margin_today, margin_quota, short_today, short_quota "
         "FROM margin_daily WHERE date=?")
    with _lock, _conn() as c:
        df = pd.read_sql_query(q, c, params=[latest[0]])
    return df


def stats() -> dict:
    with _lock, _conn() as c:
        total = c.execute(
            "SELECT COUNT(*) FROM margin_daily").fetchone()[0]
        codes = c.execute(
            "SELECT COUNT(DISTINCT code) FROM margin_daily").fetchone()[0]
        rng = c.execute(
            "SELECT MIN(date), MAX(date) FROM margin_daily").fetchone()
    size_kb = DB_PATH.stat().st_size / 1024 if DB_PATH.exists() else 0
    return {
        "rows": total, "codes": codes,
        "date_range": (rng[0], rng[1]) if rng else (None, None),
        "db_size_kb": round(size_kb, 1),
    }


def purge_older_than(days: int = 90) -> int:
    """刪除 N 日前的舊資料；回傳刪除筆數."""
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    with _lock:
        with _conn() as c:
            n = c.execute(
                "DELETE FROM margin_daily WHERE date<?",
                (cutoff,),
            ).rowcount
        try:
            v = sqlite3.connect(DB_PATH, isolation_level=None)
            v.execute("VACUUM")
            v.close()
        except Exception:
            pass
    return n or 0


# ---------- GitHub 備份 ----------
def auto_restore() -> tuple[bool, str]:
    from . import storage
    if not storage.is_configured():
        return False, "未設定 GitHub secrets"
    try:
        s = stats()
        if s["rows"] > 0:
            return False, f"本機已有 {s['rows']} 筆"
    except Exception:
        pass
    ok, msg = storage.download_db(DB_PATH, repo_path=REPO_PATH)
    # 清掉 margin 模組的 in-memory 快取，避免下載完還用到下載前的空 df
    if ok:
        try:
            from . import margin
            margin._cache["df"] = None
            margin._cache["time"] = 0
        except Exception:
            pass
    return ok, msg


def backup_now(message: str | None = None) -> tuple[bool, str]:
    from . import storage
    if not storage.is_configured():
        return False, "未設定 GitHub secrets"
    s = stats()
    msg = message or (f"margin_history.db ({s['rows']} rows, "
                      f"{s['codes']} codes)")
    return storage.upload_db(DB_PATH, message=msg, repo_path=REPO_PATH,
                              auto_compress=False)
