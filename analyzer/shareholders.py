"""集保股權分散表 — TDCC openData.

URL: https://opendata.tdcc.com.tw/getOD.ashx?id=1-5
- 每週公布（週五 TDCC 結算資料）
- 只給最新一週；過去一年的週資料要用 qryStock 網頁逐檔逐週查（fetch_hist）

2026-12-22：原本只有 for_code()（Streamlit 查單檔時）會寫 DB，沒有任何排程寫入
→ 週資料停在 06-05，且舊資料都沒有 L2/L3 人數，Tiebreak I 維從未有資料。
改由 screener 每次評分前呼叫 record_week()（一週抓一次、存全部 4 碼代號）。
- CSV 欄位：資料日期,證券代號,持股分級,人數,股數,占集保庫存數比例%

持股分級 1~15（17 表示合計、16 為差異）：
  1   1 ~ 999 股
  2   1,000 ~ 5,000 股
  3   5,001 ~ 10,000 股
  4   10,001 ~ 15,000 股
  5   15,001 ~ 20,000 股
  6   20,001 ~ 30,000 股
  7   30,001 ~ 40,000 股
  8   40,001 ~ 50,000 股
  9   50,001 ~ 100,000 股
  10  100,001 ~ 200,000 股
  11  200,001 ~ 400,000 股
  12  400,001 ~ 600,000 股
  13  600,001 ~ 800,000 股
  14  800,001 ~ 1,000,000 股
  15  超過 1,000,000 股 (千張大戶)
  17  合計

本模組把分級彙整為：
  散戶 = Level 1~3   (< 10,001 股)
  中戶 = Level 4~9
  大戶 = Level 10~14
  千張 = Level 15
"""
from __future__ import annotations

import io
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from threading import Lock
import time

import pandas as pd

from . import http

# smart.tdcc.com.tw 同一份檔案要 90~100 秒，opendata.tdcc.com.tw 不到 1 秒
URL = "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5"
HIST_URL = "https://www.tdcc.com.tw/portal/zh/smWeb/qryStock"
MIN_CODES_PER_WEEK = 1000      # 一週有這麼多檔才算「整週已存」
KEEP_DAYS = 400                # DB 只留約一年（集保歷史查詢也只保存一年）
DB_PATH = Path(__file__).parent.parent / "data" / "shareholders.db"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
_lock = Lock()


@dataclass
class Holder:
    code: str
    date: str              # YYYY-MM-DD
    retail_pct: float      # 散戶 %
    mid_pct: float         # 中戶 %
    big_pct: float         # 大戶 %
    kilo_pct: float        # 千張 %
    total_holders: int     # 總股東人數


_cache: dict = {"t": 0.0, "df": None}


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH)
    c.execute("""
        CREATE TABLE IF NOT EXISTS holders (
            code TEXT, date TEXT,
            retail_pct REAL, mid_pct REAL,
            big_pct REAL, kilo_pct REAL,
            total_holders INTEGER,
            PRIMARY KEY (code, date)
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_h_date ON holders(date)")
    # ★ 新增：Level 2 (1~5 張) 與 Level 3 (5~10 張) 的人數欄位
    # 用於「散戶持股集中度」訊號 — 分別追蹤小散戶行為
    # ALTER 用 try/except 免得已存在時錯誤
    for col in ("l2_count", "l3_count"):
        try:
            c.execute(f"ALTER TABLE holders ADD COLUMN {col} INTEGER")
        except sqlite3.OperationalError:
            pass  # column already exists
    return c


def _fetch_raw() -> pd.DataFrame:
    r = http.get(URL, timeout=60)
    r.raise_for_status()
    txt = r.content.decode("utf-8-sig", errors="replace")
    df = pd.read_csv(io.StringIO(txt))
    # 欄位：資料日期,證券代號,持股分級,人數,股數,占集保庫存數比例%
    df.columns = [c.strip() for c in df.columns]
    col_map = {}
    for want, cands in [("date", ["資料日期"]),
                        ("code", ["證券代號"]),
                        ("lvl", ["持股分級"]),
                        ("n", ["人數"]),
                        ("shares", ["股數"]),
                        ("pct", ["占集保庫存數比例%",
                                 "占集保庫存數比例 %"])]:
        for c in cands:
            if c in df.columns:
                col_map[want] = c
                break
    df = df.rename(columns={v: k for k, v in col_map.items()})
    for c in ("lvl", "n", "shares"):
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0).astype(int)
    df["pct"] = pd.to_numeric(df["pct"], errors="coerce").fillna(0)
    df["code"] = df["code"].astype(str).str.strip()
    return df


def _summarize(df_one_code: pd.DataFrame) -> dict:
    """Aggregate level 1~15 into retail/mid/big/kilo + L2/L3 count."""
    # exclude level 16 (差異) and 17 (合計)
    df = df_one_code[df_one_code["lvl"].between(1, 15)]
    retail = float(df[df["lvl"].between(1, 3)]["pct"].sum())
    mid = float(df[df["lvl"].between(4, 9)]["pct"].sum())
    big = float(df[df["lvl"].between(10, 14)]["pct"].sum())
    kilo = float(df[df["lvl"] == 15]["pct"].sum())
    total_holders = int(df["n"].sum())
    # ★ Level 2 (1000~5000 股 = 1~5 張) + Level 3 (5001~10000 = 5~10 張)
    # 「小散戶」嚴格定義 — 排除 Level 1 畸零戶（<1000 股，股利轉入雜訊多）
    l2_count = int(df[df["lvl"] == 2]["n"].sum())
    l3_count = int(df[df["lvl"] == 3]["n"].sum())
    return {"retail_pct": retail, "mid_pct": mid,
            "big_pct": big, "kilo_pct": kilo,
            "total_holders": total_holders,
            "l2_count": l2_count, "l3_count": l3_count}


def snapshot(max_age_sec: int = 86400) -> pd.DataFrame:
    """回傳原始 TDCC CSV (以 code, lvl 展開)."""
    now = time.time()
    if _cache["df"] is not None and now - _cache["t"] < max_age_sec:
        return _cache["df"]
    try:
        df = _fetch_raw()
    except Exception:
        return pd.DataFrame()
    _cache["df"] = df
    _cache["t"] = now
    return df


def for_code(code: str) -> Holder | None:
    """取得單一股票的最新股權分布摘要."""
    df = snapshot()
    if df.empty:
        return None
    code = str(code).strip()
    sub = df[df["code"] == code]
    if sub.empty:
        return None
    summary = _summarize(sub)
    date_str = str(sub["date"].iloc[0])
    # YYYYMMDD → YYYY-MM-DD
    if len(date_str) == 8:
        date_str = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"
    # 寫入歷史 DB — 9 欄（含新增的 l2_count, l3_count）
    try:
        with _lock, _conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO holders "
                "(code, date, retail_pct, mid_pct, big_pct, kilo_pct, "
                " total_holders, l2_count, l3_count) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (code, date_str, summary["retail_pct"],
                 summary["mid_pct"], summary["big_pct"],
                 summary["kilo_pct"], summary["total_holders"],
                 summary["l2_count"], summary["l3_count"]),
            )
    except Exception:
        pass
    # Holder dataclass 只放核心 pct，l2/l3 count 從 summary 額外取
    return Holder(
        code=code, date=date_str,
        retail_pct=summary["retail_pct"],
        mid_pct=summary["mid_pct"],
        big_pct=summary["big_pct"],
        kilo_pct=summary["kilo_pct"],
        total_holders=summary["total_holders"],
    )


def history(code: str) -> pd.DataFrame:
    """取得該股票歷史股權分布（累積於本機 DB 的快照）."""
    with _lock, _conn() as c:
        df = pd.read_sql_query(
            "SELECT * FROM holders WHERE code=? ORDER BY date",
            c, params=(str(code).strip(),),
        )
    return df


def weekly_change(code: str) -> dict | None:
    """計算最新一筆 vs 前一筆的週變化（TDCC 每週公布一次）.

    回傳 {
        'this_week': {date, total_holders, kilo_pct, big_pct, mid_pct, retail_pct},
        'last_week': 同上,
        'delta_holders':  this - last (人),
        'delta_holders_pct': %,
        'delta_kilo_pct':  this - last (大戶持股 %p 變化),
        'delta_retail_pct': this - last (散戶 %p 變化),
        'interpretation': 中文判讀
    } 或 None（資料不足）
    """
    h = history(code)
    if h is None or len(h) < 2:
        return None
    h = h.sort_values("date").reset_index(drop=True)
    last = h.iloc[-1]
    prev = h.iloc[-2]

    delta_holders = int(last["total_holders"]) - int(prev["total_holders"])
    delta_holders_pct = (delta_holders / int(prev["total_holders"]) * 100
                         if prev["total_holders"] else 0.0)
    delta_kilo = float(last["kilo_pct"]) - float(prev["kilo_pct"])
    delta_big = float(last["big_pct"]) - float(prev["big_pct"])
    delta_mid = float(last["mid_pct"]) - float(prev["mid_pct"])
    delta_retail = float(last["retail_pct"]) - float(prev["retail_pct"])

    # 判讀邏輯
    notes = []
    if delta_holders_pct < -0.5:
        notes.append(f"股東總數減少 {abs(delta_holders):,} 人（{delta_holders_pct:+.2f}%），籌碼集中")
    elif delta_holders_pct > 0.5:
        notes.append(f"股東總數增加 {delta_holders:,} 人（{delta_holders_pct:+.2f}%），籌碼分散")
    if delta_kilo > 0.3:
        notes.append(f"千張大戶 {delta_kilo:+.2f}%p（增持）")
    elif delta_kilo < -0.3:
        notes.append(f"千張大戶 {delta_kilo:+.2f}%p（減持）")
    if delta_retail > 0.3:
        notes.append(f"散戶 {delta_retail:+.2f}%p（湧入）")
    elif delta_retail < -0.3:
        notes.append(f"散戶 {delta_retail:+.2f}%p（離場）")

    interp = "； ".join(notes) if notes else "本週變化不顯著"

    return {
        "this_week": {
            "date": str(last["date"]),
            "total_holders": int(last["total_holders"]),
            "kilo_pct": float(last["kilo_pct"]),
            "big_pct": float(last["big_pct"]),
            "mid_pct": float(last["mid_pct"]),
            "retail_pct": float(last["retail_pct"]),
        },
        "last_week": {
            "date": str(prev["date"]),
            "total_holders": int(prev["total_holders"]),
            "kilo_pct": float(prev["kilo_pct"]),
            "big_pct": float(prev["big_pct"]),
            "mid_pct": float(prev["mid_pct"]),
            "retail_pct": float(prev["retail_pct"]),
        },
        "delta_holders": delta_holders,
        "delta_holders_pct": round(delta_holders_pct, 2),
        "delta_kilo_pct": round(delta_kilo, 3),
        "delta_big_pct": round(delta_big, 3),
        "delta_mid_pct": round(delta_mid, 3),
        "delta_retail_pct": round(delta_retail, 3),
        "interpretation": interp,
    }


# ------------------------------------------------------------
# 每週收集（全部 4 碼代號）+ 歷史回補
# ------------------------------------------------------------
def _is_stock(code: str) -> bool:
    """4 碼數字代號 —— 與 screener 的選股範圍相同（含 0050 這類 4 碼 ETF）."""
    return len(code) == 4 and code.isdigit()


def _iso(ymd: str) -> str:
    ymd = str(ymd)
    return f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}" if len(ymd) == 8 else ymd


def _upsert(rows: list[tuple]) -> None:
    """rows: (code, date, retail, mid, big, kilo, total, l2, l3)."""
    if not rows:
        return
    with _lock, _conn() as c:
        c.executemany(
            "INSERT OR REPLACE INTO holders "
            "(code, date, retail_pct, mid_pct, big_pct, kilo_pct, "
            " total_holders, l2_count, l3_count) VALUES (?,?,?,?,?,?,?,?,?)",
            rows)


def _row(code: str, d: str, sm: dict) -> tuple:
    return (code, d, sm["retail_pct"], sm["mid_pct"], sm["big_pct"],
            sm["kilo_pct"], sm["total_holders"], sm["l2_count"],
            sm["l3_count"])


def weeks_with_data(min_codes: int = 1) -> dict[str, int]:
    """{週資料日: 有 L2/L3 的檔數}."""
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT date, COUNT(*) FROM holders WHERE l2_count IS NOT NULL "
            "GROUP BY date HAVING COUNT(*) >= ?", (min_codes,)).fetchall()
    return dict(rows)


def latest_week() -> str | None:
    """最新一個「整週已存」的週資料日."""
    w = weeks_with_data(MIN_CODES_PER_WEEK)
    return max(w) if w else None


def record_week(today: date | None = None, log=print) -> dict:
    """抓 opendata 最新一週、存全部 4 碼代號；本週已存就不抓.

    週資料日是每週最後一個營業日（通常週五、週六公布）。最新整週距今 < 7 天
    代表下一週還沒結算 → 跳過。週五 08:30 會再下載一次，仍是同一週就不寫入。
    """
    today = today or date.today()
    last = latest_week()
    if last and (today - date.fromisoformat(last)).days < 7:
        return {"date": last, "codes": 0, "skipped": True}
    df = _fetch_raw()
    df = df[df["code"].map(_is_stock) & df["lvl"].between(1, 15)]
    if df.empty:
        raise RuntimeError("集保股權分散表無資料")
    d = _iso(df["date"].iloc[0])
    if d == last:                 # 新的一週還沒公布；不重寫，免得 DB 白白變動被 commit
        log(f"shareholders 週資料仍是 {d}（下一週尚未公布）")
        return {"date": d, "codes": 0, "skipped": True}
    rows = [_row(code, d, _summarize(g)) for code, g in df.groupby("code")]
    _upsert(rows)
    cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
    with _lock, _conn() as c:
        c.execute("DELETE FROM holders WHERE date < ?", (cutoff,))
    log(f"shareholders 週資料 {d}：{len(rows)} 檔")
    return {"date": d, "codes": len(rows), "skipped": False}


class _Hist:
    """集保 qryStock 歷史查詢（逐檔逐週；每次回應帶下一次要用的 token）."""
    _TOK = re.compile(r'name="SYNCHRONIZER_TOKEN" value="([^"]+)"')

    def __init__(self):
        import requests
        self.s = requests.Session()
        self.s.headers["User-Agent"] = http.DEFAULT_HEADERS["User-Agent"]
        self.tok = None
        self.weeks: list[str] = []

    def _refresh(self) -> None:
        h = self.s.get(HIST_URL, timeout=30).text
        self.tok = self._TOK.search(h).group(1)
        self.weeks = sorted(_iso(w) for w in set(
            re.findall(r'<option value="(\d{8})"', h)))

    def query(self, code: str, d: str) -> dict | None:
        """回傳 _summarize 結果；查無資料回 None."""
        if not self.tok:
            self._refresh()
        r = self.s.post(HIST_URL, timeout=30, headers={"Referer": HIST_URL},
                        data={"SYNCHRONIZER_TOKEN": self.tok,
                              "SYNCHRONIZER_URI": "/portal/zh/smWeb/qryStock",
                              "method": "submit",
                              "firDate": d.replace("-", ""),
                              "scaDate": d.replace("-", ""),
                              "sqlMethod": "StockNo", "stockNo": code,
                              "stockName": ""})
        m = self._TOK.search(r.text)
        self.tok = m.group(1) if m else None
        rows = []
        for tr in re.findall(r"<tr>\s*((?:<td[^>]*>.*?</td>\s*)+)</tr>",
                             r.text, re.S):
            cells = [re.sub(r"<[^>]+>|\s|,", "", x)
                     for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if len(cells) == 5 and cells[0].isdigit():
                rows.append({"lvl": int(cells[0]), "n": int(cells[2] or 0),
                             "pct": float(cells[4] or 0)})
        df = pd.DataFrame(rows)
        if df.empty or not df["lvl"].between(1, 15).any():
            return None
        return _summarize(df)


def fill_hist(pairs, pause: float = 0.3, log=print) -> dict:
    """回補 (code, 週資料日) —— 已有 L2/L3 的跳過；非週資料日的會被略過.

    pairs: 可迭代的 (code, 'YYYY-MM-DD')。集保歷史只保存一年。
    """
    with _lock, _conn() as c:
        have = set(c.execute("SELECT code, date FROM holders "
                             "WHERE l2_count IS NOT NULL").fetchall())
    h = _Hist()
    h._refresh()
    valid = set(h.weeks)
    todo = sorted({(c, d) for c, d in pairs
                   if (c, d) not in have and d in valid}, key=lambda x: x[1])
    got, miss, fail, buf = 0, 0, 0, []
    for i, (code, d) in enumerate(todo, 1):
        for attempt in range(3):
            try:
                sm = h.query(code, d)
                break
            except Exception:
                h.tok = None
                time.sleep(2 * (attempt + 1))
        else:
            fail += 1
            continue
        if sm is None:
            miss += 1
        else:
            buf.append(_row(code, d, sm))
            got += 1
        if len(buf) >= 200:
            _upsert(buf)
            buf = []
        if i % 500 == 0:
            log(f"shareholders 回補 {i}/{len(todo)}")
        time.sleep(pause)
    _upsert(buf)
    return {"need": len(todo), "fetched": got, "no_data": miss, "failed": fail}
