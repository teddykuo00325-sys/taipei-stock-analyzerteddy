"""每日評分快照（signal panel）— 遺傳演算法的資料來源.

★ 2026-12-19 新增。

為什麼要存：
  每月 GA 要在過去 3 個月上反覆試參數。若每組參數都重跑選股，
  單日 83 秒 × 62 個交易日 ≈ 80 分鐘 / 組，600 組要 800 小時，做不到。
  所以把「貴的層」（每檔評分、R:R、Tiebreak）每天存下來，GA 只重跑
  「便宜的層」（門檻、檔數、R:R 下限、出場規則）。

為什麼用每日實盤快照而不是事後回放：
  - 實盤 screener 本來就算好了，存下來幾乎零成本
  - 存的是「當天真實看到的分數」，沒有前視偏差
  - 歷史回放模式下 H（ETF 動向）、I（籌碼集中）兩維是 0，跟實盤對不起來
  第一次部署時用 scripts/backfill_signal_panel.py 回補 3 個月當起點
  （source='backfill'），之後由實盤資料（source='live'）逐日取代。

資料鍵：asof = 評分所用的最後一根 K 線日期。
  08:30 報告用的是前一交易日收盤 → asof = 前一交易日，進場在 asof 的下一個交易日。
"""
from __future__ import annotations

import json
import math
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

import pandas as pd

DB_PATH = Path(__file__).parent.parent / "data" / "signal_panel.db"
_lock = threading.Lock()
KEEP_DAYS = 400

_COLS = ["asof", "code", "name", "close", "score", "raw_score", "tiebreak",
         "industry", "wave", "granville", "rr", "rr_stop", "target",
         "source"]


def _conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH)
    c.execute("""
        CREATE TABLE IF NOT EXISTS panel (
            asof TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT,
            close REAL,
            score INTEGER,
            raw_score REAL,
            tiebreak INTEGER,
            industry TEXT,
            wave TEXT,
            granville TEXT,
            rr REAL,
            rr_stop REAL,
            target REAL,
            source TEXT,
            PRIMARY KEY (asof, code)
        )""")
    c.execute("""
        CREATE TABLE IF NOT EXISTS panel_meta (
            asof TEXT PRIMARY KEY,
            us_risk TEXT,
            source TEXT,
            n INTEGER,
            recorded_at TEXT
        )""")
    c.execute("""
        CREATE TABLE IF NOT EXISTS ga_runs (
            run_at TEXT PRIMARY KEY,
            train_start TEXT, train_end TEXT,
            val_start TEXT, val_end TEXT,
            verdict TEXT,
            current_json TEXT,
            ga_best_json TEXT,
            proposal_json TEXT,
            metrics_json TEXT
        )""")
    return c


def _num(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _row_from_record(r: dict, asof: str, source: str) -> tuple:
    diag = r.get("_diag")
    rr = r.get("風報比")
    if rr is None and diag is not None:
        rr = getattr(diag, "risk_reward", None)
    rr_stop = r.get("操作停損")
    if rr_stop is None and diag is not None:
        rr_stop = getattr(diag, "rr_stop", None)
    raw = r.get("原始分數")
    if raw is None or (isinstance(raw, float) and math.isnan(raw)):
        raw = r.get("分數")
    return (
        asof, str(r.get("代號")), str(r.get("名稱", "")),
        _num(r.get("收盤")), int(r.get("分數") or 0), _num(raw),
        int(r.get("Tiebreak") or 0), str(r.get("產業", "") or ""),
        str(r.get("波浪", "") or ""), str(r.get("葛蘭碧", "") or ""),
        _num(rr), _num(rr_stop), _num(r.get("目標價")), source,
    )


def _asof_of(r: dict) -> str | None:
    tail = r.get("_df_tail")
    if isinstance(tail, pd.DataFrame) and not tail.empty:
        return pd.Timestamp(tail.index[-1]).date().isoformat()
    return None


def record(full_df: pd.DataFrame, us_risk: str | None = None,
           source: str = "live", asof: str | None = None) -> tuple[str | None, int]:
    """存一天的完整評分表. 回傳 (asof, 筆數).

    asof 未指定時，從每列的 _df_tail 取「最後一根 K 線日期」的眾數
    （個別停牌股的最後日期會比較早，取眾數避免被它們帶偏）。
    live 資料會覆蓋同日的 backfill 資料；backfill 不覆蓋 live。
    """
    if full_df is None or full_df.empty:
        return None, 0
    recs = full_df.to_dict("records")
    if asof is None:
        dates = [d for d in (_asof_of(r) for r in recs) if d]
        if not dates:
            return None, 0
        asof = pd.Series(dates).mode().iloc[0]
    rows = [_row_from_record(r, asof, source) for r in recs
            if r.get("代號") is not None]
    now = datetime.now().isoformat(timespec="seconds")
    with _lock, _conn() as c:
        if source == "backfill":
            have_live = c.execute(
                "SELECT 1 FROM panel_meta WHERE asof=? AND source='live'",
                (asof,)).fetchone()
            if have_live:
                return asof, 0
        c.execute("DELETE FROM panel WHERE asof=?", (asof,))
        c.executemany(
            f"INSERT INTO panel ({','.join(_COLS)}) "
            f"VALUES ({','.join('?' * len(_COLS))})", rows)
        c.execute(
            "INSERT OR REPLACE INTO panel_meta "
            "(asof, us_risk, source, n, recorded_at) VALUES (?,?,?,?,?)",
            (asof, us_risk, source, len(rows), now))
        # 只保留近 KEEP_DAYS 天（GA 只看 3 個月；每天約 50 KB，避免 DB 無限長大）
        c.execute("DELETE FROM panel WHERE asof < date(?, ?)",
                  (asof, f"-{KEEP_DAYS} days"))
        c.execute("DELETE FROM panel_meta WHERE asof < date(?, ?)",
                  (asof, f"-{KEEP_DAYS} days"))
    return asof, len(rows)


def load(start: str | None = None, end: str | None = None) -> pd.DataFrame:
    q = f"SELECT {','.join(_COLS)} FROM panel WHERE 1=1"
    params: list = []
    if start:
        q += " AND asof >= ?"
        params.append(start)
    if end:
        q += " AND asof <= ?"
        params.append(end)
    q += " ORDER BY asof, code"
    with _lock, _conn() as c:
        return pd.read_sql_query(q, c, params=params)


def load_meta() -> pd.DataFrame:
    with _lock, _conn() as c:
        return pd.read_sql_query(
            "SELECT * FROM panel_meta ORDER BY asof", c)


def save_ga_run(run: dict) -> None:
    with _lock, _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO ga_runs (run_at, train_start, train_end, "
            "val_start, val_end, verdict, current_json, ga_best_json, "
            "proposal_json, metrics_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (run["run_at"], run["train"][0], run["train"][1],
             run["val"][0], run["val"][1], run["verdict"],
             json.dumps(run["current"], ensure_ascii=False),
             json.dumps(run["ga_best"], ensure_ascii=False),
             json.dumps(run["proposal"], ensure_ascii=False),
             json.dumps(run["metrics"], ensure_ascii=False, default=str)))
