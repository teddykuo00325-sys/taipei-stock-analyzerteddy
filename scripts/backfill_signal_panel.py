"""回補 signal_panel（GA 的評分資料）—— 只在本機跑，第一次部署用.

用 screener.screen_historical 逐日回放（單日約 30~80 秒），把每天的完整評分
存進 data/signal_panel.db，source='backfill'。已有實盤快照（source='live'）
的日期不會被覆蓋。

注意：歷史回放模式下 Tiebreak 的 H（ETF 動向）、I（籌碼集中）兩維是 0，
法人/融資券也不納入 —— 評分會跟實盤略有差異。之後實盤快照會逐日取代。

用法：
  python scripts/backfill_signal_panel.py --start 2026-09-01
  python scripts/backfill_signal_panel.py --start 2026-09-01 --warm   # 先補 K 線
"""
from __future__ import annotations

import argparse
import sys
import time
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from analyzer import price_cache, screener, signal_panel  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", default=None)
    ap.add_argument("--limit", type=int, default=300,
                    help="每日評分檔數（雲端實盤是 300）")
    ap.add_argument("--chips", action="store_true",
                    help="（2026-12-21）用 chips_asof 回補當日法人／融資券／ETF 動向，"
                         "並覆寫既有的 backfill 列（live 不動）")
    ap.add_argument("--db", default=None,
                    help="寫入另一個 signal_panel DB（驗證用，不動正式檔）")
    ap.add_argument("--warm", action="store_true",
                    help="回補前先用 yfinance 把近期活躍股 K 線補到最新")
    a = ap.parse_args()
    if a.db:
        signal_panel.DB_PATH = Path(a.db)
    if a.chips:   # 融資 5/20 日趨勢要 asof 以前 20 個交易日的歷史
        from analyzer import margin_history
        start = (pd.Timestamp(a.start) - pd.Timedelta(days=45)).date().isoformat()
        margin_history.fill_from_twse(start=start)

    if a.warm:
        with price_cache._lock, price_cache._conn() as c:
            codes = [r[0] for r in c.execute(
                "SELECT DISTINCT code FROM ohlcv WHERE date >= date('now','-30 days')")]
        print(f"[warm] 補 {len(codes)} 檔 K 線 …", flush=True)
        price_cache.bulk_prepare(codes, warm_period="2y", chunk_size=40)

    cal = price_cache._load("2330", start=a.start, end=a.end)
    # 排除休市佔位列（颱風假：量 0、四價相同）
    dates = [d.date().isoformat() for d, v in zip(cal.index, cal["volume"]) if v > 0]
    meta = signal_panel.load_meta()
    if a.chips:   # 重做全部 backfill 日（live 日保留）
        have = set(meta.loc[meta["source"] == "live", "asof"])
    else:
        have = set(meta["asof"])
    todo = [d for d in dates if d not in have]
    print(f"[backfill] {len(dates)} 個交易日，待補 {len(todo)} 日", flush=True)
    t0 = time.time()
    for i, d in enumerate(todo, 1):
        t = time.time()
        r = screener.screen_historical(d, top_n=5, limit=a.limit,
                                       chips=a.chips)
        asof, n = signal_panel.record(r["full"], source="backfill", asof=d)
        el = time.time() - t
        eta = (time.time() - t0) / i * (len(todo) - i) / 60
        print(f"[backfill] {i}/{len(todo)} {d} 存 {n} 檔（{el:.0f}s，"
              f"剩約 {eta:.0f} 分）", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
