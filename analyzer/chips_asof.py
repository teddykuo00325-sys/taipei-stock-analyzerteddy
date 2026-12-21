"""歷史回補用：讓籌碼模組「回到某一天」，重現當天 08:30 實盤看得到的資料.

2026-12-21：signal_panel 的回補評分原本 include_chips=False（法人、融資券、
Tiebreak H 都是 0），與實盤快照差距大（12-18 同日比對：分數 |差| >= 10 佔 41%、
過門檻的股票只有一半相同），月度 GA 因此要等到 2027-03 才有全實盤資料可用。

用法（回補一個日期的評分；同一時間只能有一個日期，執行緒共用）：
    with chips_asof.as_of("2026-12-01"):
        ...呼叫 diagnosis.diagnose(include_chips=True) / tiebreaker...

對應實盤 08:30（day D，資料日 asof = D 的前一交易日）：
  三大法人  institutional.snapshot() → T86 of asof（實盤：D 未公告，回退到 asof）
  融資融券  margin.snapshot()        → MI_MARGN of asof（openapi 給的就是最新已公告日）
  融資歷史  margin_history.load()    → 只有當天一筆（GH Actions 不保存 margin_history.db，
                                      每次執行都是空的 → 5/20 日趨勢維度恆為 0）
  ETF 動向  etf_signal               → 各 ETF 在 asof 之前（含）最新兩個持股日的差異
  籌碼集中  chip_concentration       → 週資料只取 asof（含）以前；「破 4 個月低點」
                                      與均量改用 asof 以前的 K 線、以執行日為今天
                                      （原本讀 date.today() 與最新 K 線 = 前視）
  K 線      load_kline()             → 與 GH Actions 同源：repo 的 ohlcv.db.gz 快照
                                      （截至 06-18）+ 之後的 K 線。GH 每次執行都從
                                      這份快照起跑再向 Yahoo 補增量，快照內的價量
                                      與本機快取有少數差異，會改變波浪判讀與目標價。
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager

from pathlib import Path

import pandas as pd

_lock = threading.Lock()          # as_of() 期間全程持有（一次只回補一天）
_gh_lock = threading.Lock()       # 快照載入用；不可與 _lock 共用，否則 as_of 內死結
_GZ = Path(__file__).resolve().parent.parent / "data" / "ohlcv.db.gz"
_GH_DB = _GZ.with_name("ohlcv_gh.db")       # 解壓副本（data/*.db 不進 git）
_gh: dict = {}
_cache: dict[tuple[str, str], pd.DataFrame] = {}


def _twse_json(url: str, params: dict, tries: int = 3) -> dict:
    from . import http
    last = None
    for k in range(tries):
        try:
            r = http.get(url, params=params, timeout=20)
            r.raise_for_status()
            return r.json()
        except Exception as e:   # 證交所限流：退避重試
            last = e
            time.sleep(3 * (k + 1))
    raise RuntimeError(f"{url} {params.get('date')} 失敗：{last}")


def _gh_snapshot() -> dict[str, pd.DataFrame]:
    """repo ohlcv.db.gz（GH Actions 的起跑資料）→ {code: df}，只讀一次."""
    if "data" not in _gh:
        import gzip
        import sqlite3
        if (not _GH_DB.exists()
                or _GH_DB.stat().st_mtime < _GZ.stat().st_mtime):
            with gzip.open(_GZ, "rb") as fin, open(_GH_DB, "wb") as fout:
                fout.write(fin.read())
        with sqlite3.connect(_GH_DB) as c:
            df = pd.read_sql_query(
                "SELECT code, date, open, high, low, close, volume FROM ohlcv", c)
        df["date"] = pd.to_datetime(df["date"])
        _gh["data"] = {k: g.drop(columns="code").set_index("date").sort_index()
                       for k, g in df.groupby("code")}
    return _gh["data"]


def load_kline(code: str) -> pd.DataFrame:
    """重現 GH Actions 看到的 K 線：快照內日期用快照值，之後用本機快取."""
    from . import price_cache
    with _gh_lock:
        snap = _gh_snapshot().get(str(code))
    df = price_cache._load(code)
    if snap is None or snap.empty or df is None or df.empty:
        return df
    snap = snap[[c for c in df.columns if c in snap.columns]]
    return pd.concat([snap, df[df.index > snap.index.max()]])


def institutional_df(asof: str) -> pd.DataFrame:
    key = ("inst", asof)
    if key not in _cache:
        from . import institutional
        df = institutional._fetch_for(asof.replace("-", ""))
        _cache[key] = df if df is not None else pd.DataFrame()
        time.sleep(1.5)
    return _cache[key]


_MARGIN_COLS = ["Code", "Name", "MarginBuy", "MarginSell", "MarginRepay",
                "MarginPrev", "MarginToday", "MarginQuota", "ShortBuy",
                "ShortSell", "ShortRepay", "ShortPrev", "ShortToday",
                "ShortQuota", "DayTradeOffset", "Note"]


def margin_df(asof: str) -> pd.DataFrame:
    """證交所 MI_MARGN 歷史版，轉成與 margin.snapshot() 相同的欄位."""
    key = ("margin", asof)
    if key not in _cache:
        from . import margin
        j = _twse_json("https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN",
                       {"date": asof.replace("-", ""), "selectType": "ALL",
                        "response": "json"})
        tables = [t for t in j.get("tables", []) if len(t.get("fields", [])) == 16]
        if not tables:
            _cache[key] = pd.DataFrame()
        else:
            df = pd.DataFrame(tables[0]["data"], columns=_MARGIN_COLS)
            for c in _MARGIN_COLS[2:-1]:
                df[c] = df[c].map(margin._to_int)
            df["Code"] = df["Code"].astype(str).str.strip()
            df = df[df["Code"].str.match(r"^\d{4}$")].reset_index(drop=True)
            df["MarginChange"] = df["MarginToday"] - df["MarginPrev"]
            df["ShortChange"] = df["ShortToday"] - df["ShortPrev"]
            _cache[key] = df
        time.sleep(1.5)
    return _cache[key]


def etf_signal_map(asof: str, top_etf_n: int = 5) -> dict[str, dict]:
    """etf_signal.fetch_etf_signal_map 的 as-of 版（雲端排序：DB 內 AUM）."""
    from . import etf, etf_signal
    from .etf_signal import ACTION_SCORES, ETF_RANK_WEIGHTS, EtfAction
    try:
        metas = [m for m in etf._load_aum_from_db()
                 if etf.is_taiwan_focused(m)][:top_etf_n]
    except Exception:
        return {}
    agg: dict[str, list] = {}
    for rank, m in enumerate(metas, start=1):
        w = ETF_RANK_WEIGHTS[rank - 1] if rank - 1 < len(ETF_RANK_WEIGHTS) else 0.1
        try:
            dates = [d for d in etf.list_holding_dates(m.code) if str(d) <= asof]
            if len(dates) < 2:
                continue
            diff = etf.diff_holdings(m.code, dates[0], dates[1])
        except Exception:
            continue
        for _, row in diff.iterrows():
            action = str(row.get("action", ""))
            if action not in ACTION_SCORES:
                continue
            base = ACTION_SCORES[action]
            agg.setdefault(str(row["stock_code"]).strip(), []).append(EtfAction(
                etf_code=m.code, etf_name=etf_signal._short_etf_name(m.code, m.name or ""),
                etf_rank=rank, etf_weight=w, action=action, base_score=base,
                contrib=base * w, shares_diff=int(row.get("shares_diff", 0) or 0)))
    return {c: {"score": round(sum(a.contrib for a in acts), 2), "actions": acts,
                "summary": ""} for c, acts in agg.items()}


@contextmanager
def as_of(asof: str):
    """暫時把籌碼模組換成 asof 當天的資料（離開時還原）."""
    import datetime as _dt
    from . import chip_concentration as cc
    from . import institutional, margin, margin_history
    run_day = (pd.Timestamp(asof) + pd.offsets.BDay(1)).date()

    class _AsofDate(_dt.date):
        @classmethod
        def today(cls):
            return run_day

    def _totals(code, _orig=cc._weekly_totals):
        return [t for t in _orig(code) if str(t[0]) <= asof]

    def _prices(code, days=100):
        df = load_kline(code)
        if df is None or df.empty:
            return pd.DataFrame()
        return df[df.index <= pd.Timestamp(asof)].tail(days)

    inst = institutional_df(asof)
    marg = margin_df(asof)
    cross = (marg.rename(columns={"Code": "code", "MarginToday": "margin_today",
                                  "MarginQuota": "margin_quota",
                                  "ShortToday": "short_today",
                                  "ShortQuota": "short_quota"})
             [["code", "margin_today", "margin_quota", "short_today", "short_quota"]]
             if not marg.empty else pd.DataFrame())

    def _hist(code, days=30):
        if marg.empty:
            return pd.DataFrame()
        row = marg[marg["Code"] == str(code).strip()]
        if row.empty:
            return pd.DataFrame()
        r = row.iloc[0]
        return pd.DataFrame([{"date": asof, "margin_today": int(r["MarginToday"]),
                              "short_today": int(r["ShortToday"])}])

    saved = (institutional.snapshot, margin.snapshot,
             margin_history.load, margin_history.cross_section_today,
             cc._weekly_totals, cc._load_prices, cc.date)
    with _lock:
        institutional.snapshot = lambda *a, **k: inst
        margin.snapshot = lambda *a, **k: marg
        margin_history.load = _hist
        margin_history.cross_section_today = lambda: cross
        cc._weekly_totals, cc._load_prices, cc.date = _totals, _prices, _AsofDate
        try:
            yield {"institutional": len(inst), "margin": len(marg)}
        finally:
            (institutional.snapshot, margin.snapshot,
             margin_history.load, margin_history.cross_section_today,
             cc._weekly_totals, cc._load_prices, cc.date) = saved
