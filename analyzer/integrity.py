"""每日資料新鮮度守門 + 實盤／模擬選股比對（2026-12-21）.

起因：過去幾次嚴重問題都不是策略錯，而是「資料悄悄過期、系統照常推送」——
  09-17 盤前試撮價、09-22 上櫃股過期價、10-13 美股 NaN、
  12-21 大盤 regime 晚一天（Yahoo ^TWII 隔天 08:30 後才出現，三個月沒人發現）。

這裡只做「檢查 + 回報」，不阻擋推送：守門本身出錯不該讓整份報告推不出去。
08:30 報告推完後由 daily_report.send_daily_report 呼叫 run()，
有異常才推私人 chat；一切正常只寫 log。
"""
from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

TPE = timezone(timedelta(hours=8))

# 抽查的個股：上市一檔、上櫃一檔（09-22 上櫃報價全壞過，必須各驗一檔）
SAMPLE_STOCKS = {"2330": "台積電（上市）", "6488": "環球晶（上櫃）",
                 "0050": "元大台灣50（ETF，Yahoo 常漏 K 線）"}
US_KEY = {"^SOX": "費半", "^GSPC": "S&P 500"}
ETF_MAIN = ("00980A", "00981A", "00982A", "00991A", "00992A")
ETF_MAX_LAG = 2          # ETF 持股（MoneyDJ）允許落後前一交易日幾個交易日
SHAREHOLDERS_MAX_AGE = 10  # 集保週資料（週五結算、週六公布）距今最多幾天


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


# ------------------------------------------------------------
# 交易日曆：證交所「市場成交資訊」—— 颱風假、國定假日都正確
# ------------------------------------------------------------
def trading_days(today: date) -> list[date]:
    """今天之前（不含今天）的台股交易日，近兩個月；抓不到退回平日."""
    out: set[date] = set()
    try:
        import requests
        firsts = {today.replace(day=1),
                  (today.replace(day=1) - timedelta(days=1)).replace(day=1)}
        for m in firsts:
            r = requests.get("https://www.twse.com.tw/exchangeReport/FMTQIK",
                             params={"response": "json",
                                     "date": m.strftime("%Y%m01")},
                             timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            for row in r.json().get("data") or []:
                y, mo, d = (int(x) for x in row[0].split("/"))
                out.add(date(y + 1911, mo, d))
    except Exception as e:
        print(f"[integrity] 交易日曆抓取失敗，改用平日推算：{e}", flush=True)
    days = sorted(d for d in out if d < today)
    if not days:
        d = today - timedelta(days=1)
        while len(days) < 30:
            if d.weekday() < 5:
                days.insert(0, d)
            d -= timedelta(days=1)
    return days


# ------------------------------------------------------------
# 美股交易日：NYSE 休市日全部有固定規則（不像台股颱風假），用規則算即可，
# 不另裝套件。2026-12-28 守門把 12-25 聖誕節當成應有資料的日子而誤報。
# 臨時休市（國喪等）規則算不到，那天會誤報一次，屬可接受。
# ------------------------------------------------------------
def _easter(y: int) -> date:
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(y, month, day)


def _nth_weekday(y: int, month: int, weekday: int, n: int) -> date:
    """第 n 個星期 weekday（0=週一）；n=-1 表示最後一個。"""
    if n > 0:
        d = date(y, month, 1)
        d += timedelta(days=(weekday - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)
    d = date(y, month + 1, 1) - timedelta(days=1) if month < 12 else date(y, 12, 31)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def nyse_holidays(y: int) -> set[date]:
    hs = {
        _nth_weekday(y, 1, 0, 3),               # 金恩紀念日
        _nth_weekday(y, 2, 0, 3),               # 總統日
        _easter(y) - timedelta(days=2),         # 耶穌受難日
        _nth_weekday(y, 5, 0, -1),              # 陣亡將士紀念日
        _observed(date(y, 6, 19)),              # 六月節
        _observed(date(y, 7, 4)),               # 獨立紀念日
        _nth_weekday(y, 9, 0, 1),               # 勞動節
        _nth_weekday(y, 11, 3, 4),              # 感恩節
        _observed(date(y, 12, 25)),             # 聖誕節
    }
    # 元旦：遇週六不補（NYSE 不在前一年 12-31 休市），遇週日補週一
    ny = date(y, 1, 1)
    if ny.weekday() != 5:
        hs.add(_observed(ny))
    return hs


def us_trading_day_before(today: date) -> date:
    """台北 today 早上應看到的美國交易日：today 前一天往回找第一個 NYSE 開盤日。"""
    d = today - timedelta(days=1)
    while d.weekday() >= 5 or d in nyse_holidays(d.year):
        d -= timedelta(days=1)
    return d


def _lag(days: list[date], expected: date, actual: date | None) -> int | None:
    """actual 比 expected 落後幾個交易日（0 = 最新；None = 無資料）."""
    if actual is None:
        return None
    if actual >= expected:
        return 0
    return sum(1 for d in days if actual < d <= expected)


def _d(s) -> date | None:
    try:
        return date.fromisoformat(str(s)[:10])
    except Exception:
        return None


# ------------------------------------------------------------
# 1. 資料新鮮度
# ------------------------------------------------------------
def check_freshness(today: date | None = None) -> list[Check]:
    today = today or datetime.now(TPE).date()
    days = trading_days(today)
    prev = days[-1]
    out: list[Check] = []

    # 加權指數（regime 依據）
    try:
        from . import backtest_filter
        r = backtest_filter.detect_regime()
        lag = _lag(days, prev, _d(r.data_date))
        out.append(Check(
            "加權指數（大盤 regime）", lag == 0,
            f"依 {r.data_date or '未知'} 收盤，應為 {prev}"
            + ("" if lag == 0 else f"，落後 {lag} 個交易日")))
    except Exception as e:
        out.append(Check("加權指數（大盤 regime）", False, f"檢查失敗：{e}"))

    # 個股 K 線
    try:
        from . import price_cache
        for code, label in SAMPLE_STOCKS.items():
            try:
                price_cache.get(code, period="1mo")
            except Exception:
                pass
            last = _d(price_cache.latest_date(code))
            lag = _lag(days, prev, last)
            out.append(Check(
                f"個股 K 線 {code} {label}", lag == 0,
                f"最新 {last or '無資料'}，應為 {prev}"
                + ("" if lag == 0 else f"，落後 {lag} 個交易日")))
    except Exception as e:
        out.append(Check("個股 K 線", False, f"檢查失敗：{e}"))

    # 美股：台北早上看到的應是「台北昨天」以前最近的美國交易日（週一看週五，跳過 NYSE 休市日）
    try:
        from . import us_market
        us_exp = us_trading_day_before(today)
        m = us_market.fetch_us_market()
        quotes = {q.symbol: q for q in m.get("indices", []) + m.get("giants", [])}
        for sym, label in US_KEY.items():
            q = quotes.get(sym)
            last = _d(q.last_date) if q else None
            ok = last is not None and last >= us_exp
            out.append(Check(
                f"美股 {label}", ok,
                f"最新 {last or '無資料'}，應為 {us_exp}"
                + ("" if ok else "（已排除 NYSE 例行休市日）")))
        giants = m.get("giants", [])
        stale = [q.symbol for q in giants if (_d(q.last_date) or date.min) < us_exp]
        out.append(Check(
            "美股個股", not stale,
            f"{len(giants) - len(stale)}/{len(giants)} 檔為最新"
            + (f"，過期：{'、'.join(stale)}" if stale else "")))
    except Exception as e:
        out.append(Check("美股", False, f"檢查失敗：{e}"))

    # 主動式 ETF 持股
    try:
        from . import etf
        with etf._db_lock, etf._conn() as c:
            rows = dict(c.execute(
                "SELECT etf_code, MAX(date) FROM etf_holdings "
                f"WHERE etf_code IN ({','.join('?' * len(ETF_MAIN))}) "
                "GROUP BY etf_code", ETF_MAIN).fetchall())
        bad = []
        for code in ETF_MAIN:
            lag = _lag(days, prev, _d(rows.get(code)))
            if lag is None or lag > ETF_MAX_LAG:
                bad.append(f"{code} {rows.get(code) or '無資料'}")
        out.append(Check(
            "主動式 ETF 持股", not bad,
            f"{len(ETF_MAIN) - len(bad)}/{len(ETF_MAIN)} 檔在 {ETF_MAX_LAG} 個交易日內"
            + (f"，過期：{'；'.join(bad)}" if bad else "")))
    except Exception as e:
        out.append(Check("主動式 ETF 持股", False, f"檢查失敗：{e}"))

    # 集保股權分散表（Tiebreak I 維要連續兩週；screener 每週抓一次）
    try:
        from . import shareholders
        weeks = shareholders.weeks_with_data(shareholders.MIN_CODES_PER_WEEK)
        last = max(weeks) if weeks else None
        age = (today - date.fromisoformat(last)).days if last else None
        ok = age is not None and age <= SHAREHOLDERS_MAX_AGE
        out.append(Check(
            "集保股權分散（週）", ok,
            (f"最新 {last}（{weeks[last]} 檔），距今 {age} 天"
             if last else "無整週資料")
            + ("" if ok else f"，超過 {SHAREHOLDERS_MAX_AGE} 天")))
    except Exception as e:
        out.append(Check("集保股權分散（週）", False, f"檢查失敗：{e}"))

    # 融資歷史（5/20 日趨勢維度要 20 個交易日；GH 每次執行由 screener 補齊）
    try:
        from . import margin_history, margin_score
        if not margin_score.TREND_ENABLED:
            return out                   # 趨勢未計入評分 → 不檢查
        have = margin_history._days_with_data()
        need = [d.isoformat() for d in days[-20:]]
        miss = [d for d in need if d not in have]
        out.append(Check(
            "融資歷史（5/20 日趨勢）", not miss,
            f"近 20 個交易日有 {20 - len(miss)} 日"
            + (f"，缺 {'、'.join(m[5:] for m in miss[:5])}"
               + ("…" if len(miss) > 5 else "") if miss else "")))
    except Exception as e:
        out.append(Check("融資歷史（5/20 日趨勢）", False, f"檢查失敗：{e}"))
    return out


# ------------------------------------------------------------
# 2. 實盤 vs 模擬
# ------------------------------------------------------------
def reconcile(last_picks: dict, today: date | None = None) -> list[Check]:
    """同一份資料，實盤與月度 GA 模擬器的判斷要一致；不一致代表其中一邊有 bug.

    regime：08:30 即時判斷 vs 以前一交易日收盤回算（12-21 的 bug 用這個就抓得到）
    選股：08:30 實際推薦 vs ga_optimizer._select 對同日 signal_panel 的選擇
    """
    today = today or datetime.now(TPE).date()
    out: list[Check] = []
    try:
        from . import backtest_filter
        prev = trading_days(today)[-1].isoformat()
        live = backtest_filter.detect_regime()
        hist = backtest_filter.detect_regime(as_of_date=prev)
        out.append(Check(
            "大盤 regime：即時 vs 回算", live.label == hist.label,
            f"即時 {live.label_zh}（{live.data_date}）／"
            f"回算 {hist.label_zh}（{hist.data_date}）"))
    except Exception as e:
        out.append(Check("大盤 regime：即時 vs 回算", False, f"比對失敗：{e}"))

    try:
        from . import ga_optimizer, signal_panel
        meta = signal_panel.load_meta()
        live_meta = meta[meta["source"] == "live"]
        if live_meta.empty:
            raise ValueError("signal_panel 沒有實盤快照")
        asof = str(live_meta["asof"].max())
        if asof != prev:
            out.append(Check("選股快照", False,
                             f"signal_panel 最新實盤快照是 {asof}，應為 {prev}"
                             "（今天沒寫入，或評分用的 K 線日期不對）"))
            return out
        p = signal_panel.load(asof, asof)
        p["raw_score"] = p["raw_score"].fillna(p["score"])
        cols = ["code", "close", "score", "raw_score", "tiebreak", "industry",
                "wave", "granville", "rr", "target", "rr_stop"]
        params = ga_optimizer.current_params()
        for side, zh, asc in (("long", "做多", False), ("short", "做空", True)):
            if not last_picks.get(f"{side}_proceed"):
                continue
            g = p.sort_values(["raw_score", "tiebreak"], ascending=[asc, asc])
            rows = list(g[cols].itertuples(index=False, name=None))
            sim = [r[0] for r in ga_optimizer._select(rows, side, params)]
            live_codes = [str(x.get("代號")) for x in (last_picks.get(side) or [])]
            ok = sim == live_codes
            out.append(Check(
                f"選股 {zh}：實盤 vs 模擬", ok,
                f"實盤 {'、'.join(live_codes) or '無'}／模擬 {'、'.join(sim) or '無'}"
                + ("" if ok else "（同一份評分卻選得不同 → 檢查過濾條件是否兩邊不一致）")))
    except Exception as e:
        out.append(Check("選股：實盤 vs 模擬", False, f"比對失敗：{e}"))
    return out


# ------------------------------------------------------------
# 3. 執行 + 回報
# ------------------------------------------------------------
def format_alert(checks: list[Check], now: datetime | None = None) -> str | None:
    bad = [c for c in checks if not c.ok]
    if not bad:
        return None
    now = now or datetime.now(TPE)
    lines = [f"⚠️ <b>{now:%Y-%m-%d %H:%M} 資料守門：{len(bad)} 項異常</b>",
             "━━━━━━━━━━━━━━━━━━━",
             "報告已照常推出，但以下資料可能過期或不一致，請留意今天的判斷：", ""]
    for c in bad:
        lines.append(f"✗ <b>{html.escape(c.name, quote=False)}</b>：{html.escape(c.detail, quote=False)}")
    lines += ["", f"<i>其餘 {len(checks) - len(bad)} 項正常</i>"]
    return "\n".join(lines)


def run(last_picks: dict, send=None) -> tuple[list[Check], str]:
    """跑全部檢查；有異常且給了 send(text) 就推送。回傳 (checks, log 字串)."""
    checks: list[Check] = []
    for fn, args in ((check_freshness, ()), (reconcile, (last_picks,))):
        try:
            checks += fn(*args)
        except Exception as e:
            checks.append(Check(fn.__name__, False, f"例外：{e}"))
    for c in checks:
        print(f"[integrity] {'OK ' if c.ok else 'NG '} {c.name}：{c.detail}",
              flush=True)
    n_bad = sum(not c.ok for c in checks)
    msg = format_alert(checks)
    if msg and send:
        try:
            ok, info = send(msg)
            return checks, f"守門 {n_bad} 項異常 → {'已推私人' if ok else info}"
        except Exception as e:
            return checks, f"守門 {n_bad} 項異常，推送失敗：{e}"
    return checks, f"守門 {len(checks)} 項全部正常" if not n_bad else f"守門 {n_bad} 項異常（未推送）"
