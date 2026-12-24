"""每日報告組合器 — 把選股 / regime / ETF 變化 / 實盤回測編成 TG 訊息.

對外 API:
    build_daily_report() -> str   組合 HTML 格式報告
    send_daily_report()  -> (ok, msg)  組合 + 發送
"""
from __future__ import annotations

import html
from datetime import date, datetime, timedelta, timezone

from . import (backtest_filter, dca_alert, disposal, etf, etf_scraper,
               etf_signal, live, marketdata, performance, realbacktest,
               screener, telegram_notify, us_market)


def _is_cloud() -> bool:
    """是否在 GH Actions / Streamlit Cloud 等可能被 Yahoo 限流的環境執行."""
    import os as _os
    return (_os.environ.get("GITHUB_ACTIONS") == "true"
            or _os.environ.get("STREAMLIT_RUNTIME_ENV") == "cloud")


def _with_timeout(func, timeout: float = 25, default=None, *args, **kwargs):
    """在獨立 thread 跑 func，超過 timeout 秒就放棄回 default.

    用於包 yfinance 呼叫 — 因為 curl_cffi 底層忽略 socket.setdefaulttimeout，
    雲端被擋時會無限 hang。Thread 雖然會繼續跑（無法 kill），但主流程不會卡。
    """
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as _TO
    try:
        with ThreadPoolExecutor(max_workers=1) as ex:
            fut = ex.submit(func, *args, **kwargs)
            return fut.result(timeout=timeout)
    except _TO:
        return default
    except Exception:
        return default


# 台北時區 (UTC+8) — 確保 GitHub Actions / 雲端 cron 跑時用台灣時間
TPE_TZ = timezone(timedelta(hours=8))


def _now_tpe() -> datetime:
    """取得當前台北時間（GH Actions UTC 也對）."""
    return datetime.now(TPE_TZ)


DISCLAIMER = (
    "<i>⚠️ 本系統不提供任何具體的股票、基金、虛擬貨幣等投資買賣建議。"
    "所有內容僅為客觀資訊分享，投資理財具有潛在風險，"
    "任何決策皆須自行評估並自負盈虧。</i>"
)


def _section_regime() -> str:
    # 包 timeout 防 yfinance hang（^TWII history 雲端被擋會卡死）
    r = _with_timeout(backtest_filter.detect_regime, timeout=25, default=None)
    if r is None:
        return ("📊 <b>大盤 regime</b>：⚪ 偵測失敗（yfinance 超時）\n"
                "   <i>雲端 IP 被 Yahoo 擋，跳過此段；其他訊號仍正常推送</i>")
    # 額外標記「tiebreaker 動態權重」資訊
    weight_note = {
        "bull":     "強多頭 → tiebreaker 重「不過熱+甜蜜起漲」",
        "bear":     "強空頭 → tiebreaker 重「動能+爆量」",
        "sideways": "整理 → tiebreaker 多空中性權重",
        "weak_bull": "弱多頭 → 暫禁多、只允空 70% 資金（等回穩再進多）",
        "weak_bear": "弱空頭 → 暫禁空、只允多 70% 資金（反彈可能有機會）",
    }.get(r.label, "")
    # ★ Tier1-2B：加 US overnight 跳空風險提示
    try:
        us_risk = us_market.overnight_gap_risk()
    except Exception:
        us_risk = {"level": "low", "reason": ""}
    us_line = ""
    if us_risk["level"] == "high":
        us_line = (f"\n   <b>⚠️ 美股跳空風險：高</b>（{us_risk['reason']}）"
                   f" → 今日 skip 做多")
    elif us_risk["level"] == "medium":
        us_line = (f"\n   <b>🟡 美股跳空風險：中</b>（{us_risk['reason']}）"
                   f" → 做多資金減 50%")
    return (f"📊 <b>大盤 regime</b>：{r.label_zh}\n"
            f"   TWII <b>{r.twii_close:,.0f}</b> ｜ "
            f"MA20-MA60 差 {r.ma_gap_pct:+.1f}%\n"
            f"   <i>{r.note}</i>\n"
            f"   <i>⚙️ {weight_note}</i>"
            + us_line)


def _section_dca_alerts() -> str:
    """0050 / 2330 撿便宜警示 — 即使未觸發也顯示「續抱觀察」一行."""
    try:
        alerts = dca_alert.evaluate_targets()
    except Exception:
        return ""
    if not alerts:
        return ""
    lines = ["\n💰 <b>長期持股撿便宜訊號</b>"]
    for a in alerts:
        if a.level == "NONE":
            # 簡短一行：⚪ 標的 現價 + 回檔% + RSI
            lines.append(a.note + f"\n   <i>📝 {a.suggestion}</i>")
        else:
            lines.append(a.note)
            lines.append(f"   <i>📝 {a.suggestion}</i>")
    return "\n".join(lines)


def _section_us_market() -> str:
    """🇺🇸 美股關鍵指標 + 巨頭 + 跟台股相關性."""
    # 包 timeout 防 16 個 yfinance 呼叫 hang 死整個推送
    data = _with_timeout(us_market.fetch_us_market, timeout=60, default=None)
    if data is None:
        return ("\n🇺🇸 <b>美股關鍵指標</b>：⚪ 抓取超時"
                "（雲端 IP 被 Yahoo 擋，本機 Streamlit 可正常查看）")
    indices = data.get("indices", [])
    giants = data.get("giants", [])
    if not indices and not giants:
        return ""

    lines: list[str] = []
    last_date = data.get("last_date", "")
    lines.append(f"\n🇺🇸 <b>美股關鍵指標</b>"
                 + (f"（{last_date} 收盤）" if last_date else ""))

    # ★ 2026-10-13：個別 symbol 的資料日期可能落後於區塊標題的日期
    # （yfinance 對該檔回全 NaN 佔位列，濾掉後退回前一交易日）。
    # 不標記的話，3 天前的價格會被當成「昨收」看。
    def _stale(q) -> str:
        if last_date and q.last_date and q.last_date != last_date:
            return f" <i>({q.last_date[5:]} 資料)</i>"
        return ""

    # 指數
    for q in indices:
        arrow = "🔴" if q.change_pct >= 0 else "🟢"
        # VIX 是反向：上漲代表恐慌升高（給綠標）
        if q.symbol == "^VIX":
            arrow = "🟢" if q.change_pct >= 0 else "🔴"
        lines.append(
            f"   {arrow} {q.label}　<b>{q.price:,.2f}</b>　"
            f"({q.change_pct:+.2f}%)　<i>{q.correlation}</i>{_stale(q)}"
        )

    # 相關性 hint（費半 vs 台積電 30 日）
    corr = data.get("correlation", {})
    if "sox_vs_2330_30d" in corr:
        c = corr["sox_vs_2330_30d"]
        sox_q = next((q for q in indices if q.symbol == "^SOX"), None)
        if sox_q:
            interp = "高度同步" if abs(c) > 0.7 else \
                     "中度相關" if abs(c) > 0.4 else "弱相關"
            sox_dir = "漲" if sox_q.change_pct > 0 else "跌"
            tsmc_hint = ("偏多" if c > 0.4 and sox_q.change_pct > 0 else
                         "偏空" if c > 0.4 and sox_q.change_pct < 0 else
                         "中性")
            lines.append(
                f"   <i>📌 費半 vs 台積電 30 日相關 "
                f"<b>{c:+.2f}</b>（{interp}）；費半{sox_dir}"
                f" → 預期 2330 開盤 <b>{tsmc_hint}</b></i>"
            )

    # 巨頭
    if giants:
        lines.append(f"\n🦾 <b>美股巨頭</b>")
        for q in giants:
            arrow = "🔴" if q.change_pct >= 0 else "🟢"
            # > ±1.5% 加 ⭐ 標重大異動
            star = " ⭐" if abs(q.change_pct) >= 1.5 else ""
            lines.append(
                f"   {arrow} {q.icon} {q.label}　"
                f"<b>${q.price:,.2f}</b>　"
                f"({q.change_pct:+.2f}%){star}　"
                f"<i>{q.correlation}</i>{_stale(q)}"
            )

    return "\n".join(lines)


def _section_commodities() -> str:
    """國際商品（黃金、白銀、原油、匯率）.

    2026-12-22：展寬貴金屬牌價移出日報，改由 scripts/send_gold_price.py
    週一～週六 11:20 獨立推送。抓取失敗時顯示一行說明（原本整段直接消失）。
    """
    # === 國際商品（yfinance + stooq）— 包 timeout 防 hang ===
    intl = _with_timeout(marketdata.fetch_international, timeout=30, default={})
    if not intl:
        return "\n💎 <b>國際商品行情</b>：⚪ 本次抓取失敗"
    lines = ["\n💎 <b>國際商品行情</b>"]
    order = [
        ("gold",    "🥇 黃金",    "USD/oz"),
        ("silver",  "🥈 白銀",    "USD/oz"),
        ("brent",   "🛢 布蘭特",  "USD"),
        ("wti",     "🛢 西德州",  "USD"),
        ("usd_twd", "💵 美元/台幣", ""),
        ("jpy_twd", "💴 日圓/台幣", ""),
    ]
    for key, label, unit in order:
        q = intl.get(key)
        if not q:
            continue
        arrow = "🔴" if q.change >= 0 else "🟢"
        unit_str = f" {unit}" if unit else ""
        lines.append(
            f"   {arrow} {label}　<b>{q.price:,.{q.precision}f}</b>"
            f"{unit_str}　"
            f"({q.change:+.{q.precision}f} / {q.change_pct:+.2f}%)"
        )
    return "\n".join(lines)


def gold_price_message(now: datetime | None = None) -> str | None:
    """展寬貴金屬當日回收牌價（獨立推送用）；全部抓不到回 None."""
    gck = marketdata.fetch_gck99(max_age_sec=0)
    valid = {k: v for k, v in gck.items()
             if not k.startswith("_") and v != "N/A"}
    if not valid:
        return None
    now = now or _now_tpe()
    wd = "一二三四五六日"[now.weekday()]
    lines = [f"💰 <b>展寬貴金屬當日回收牌價</b>",
             f"{now:%Y-%m-%d %H:%M}（星期{wd}）", ""]
    for k, v in valid.items():
        lines.append(f"• <b>{k}</b>：{v}")
    lines += ["", "資料來源：展寬 gck99.com.tw",
              "☁️ 雲端推送 ｜ by Teddy 中央印製廠_台北股市分析器", "",
              DISCLAIMER]
    return "\n".join(lines)


# 常見 ETF / 標的硬編碼 fallback（最後一道保險）
_HARDCODED_NAMES = {
    "0050": "元大台灣50",
    "0052": "富邦科技",
    "0055": "元大MSCI金融",
    "0056": "元大高股息",
    "006203": "元大MSCI台灣",
    "006208": "富邦台50",
    "00679B": "元大美債20年",
    "00692": "富邦公司治理",
    "00713": "元大台灣高息低波",
    "00878": "國泰永續高股息",
    "00881": "國泰台灣5G+",
    "00891": "中信關鍵半導體",
    "00892": "富邦台灣半導體",
    "00935": "野村臺灣優選",
    # 主動式 ETF
    "00980A": "野村臺灣優選",
    "00981A": "主動統一台股增長",
    "00982A": "主動群益台灣強棒",
    "00988A": "主動全球創新",
    "00990A": "主動中信臺灣 AI 新經濟",
    "00991A": "主動復華未來 50",
    "00992A": "主動群益科技創新",
    "00993A": "主動安聯台灣",
    "00997A": "主動國泰美國成長",
}


def _resolve_name(code: str, fallback_name: str) -> str:
    """四層名稱 fallback：
    fallback_name 非 code → 用它；
    否則查 industry.db；
    再查 etf_aum；
    再查 hardcoded ETF dict；
    都失敗 → code。
    """
    code = str(code).strip()
    if fallback_name and fallback_name != code:
        return fallback_name
    # 1. industry (含 industry.db DB fallback)
    try:
        from . import industry as _ind
        info = _ind.info_for(code)
        if info and info.get("short_name"):
            nm = str(info["short_name"]).strip()
            if nm and nm != code:
                return nm
    except Exception:
        pass
    # 2. ETF 從 etf_aum 表
    try:
        from . import etf as _etf
        with _etf._db_lock, _etf._conn() as c:
            r = c.execute(
                "SELECT name FROM etf_aum WHERE code=? "
                "ORDER BY date DESC LIMIT 1",
                (code,),
            ).fetchone()
        if r and r[0]:
            nm = str(r[0]).strip()
            if nm and nm != code:
                return nm
    except Exception:
        pass
    # 3. Hardcoded ETF（最後保險）
    if code in _HARDCODED_NAMES:
        return _HARDCODED_NAMES[code]
    return code


# 模組級快取：_section_picks 算完的 picks，供 send_daily_report 之後 auto-lock
_LAST_PICKS: dict = {
    "long": [], "short": [],
    "long_hold_days": 5, "short_hold_days": 5,
    "long_capital_scale": 1.0, "short_capital_scale": 1.0,
    "long_proceed": False, "short_proceed": False,
}


# R:R 門檻（2026-09-22 由 1.5 上調到 1.8）
# 同日把 R:R 的分母改成「操作停損」（MA10 / 1.5xATR，對齊實際出場規則），
# 分母普遍變小 → R:R 整體上移，中位數由 ~1.56 升到 2.38，
# 沿用 1.5 會讓通過率衝到 80%（等於失去過濾作用）。
#
# 40 檔實測，各門檻通過率（整體 / 目標價機械式分支 / 其他分支）：
#     1.5   80%  /  86%  /  77%
#     1.8   62%  /  57%  /  65%     <-- 採用
#     2.0   55%  /  36%  /  65%
# 選 1.8 的理由：選擇性回到跟舊制相當（62% vs 舊 55%），同時把
# 「機械式目標價分支被結構性歧視」的落差從 46pp 壓到 8pp。
# 2.0 雖然選擇性最貼近舊制，但分支落差又回到 29pp。
MIN_RR = 1.8

# ★ 2026-12-19：選股門檻與每日檔數收成常數 —— 月度遺傳演算法
# （ga_optimizer.current_params）從這裡讀現行值。改值請同步更新 CLAUDE.md。
MIN_SCORE_LONG = 85
MIN_SCORE_SHORT = -85
DAILY_TOP_N = 5
# ★ 2026-12-21：每筆部位 = 基準資金 x POSITION_FRAC x regime 資金比例。
# 舊制「當日可用資金平分給當日候選」會讓先出現的單把錢佔滿、後面的單跟不到；
# walk-forward（09-17~12-18）訓練 +4.07% → +11.41%、驗證 -3.41% → -1.21%，
# 拿掉最大單筆與回撤也都較佳。5% 訓練期輸現行，未採用。
POSITION_FRAC = 0.10
# ★ 2026-12-21：禁空令期間暫停主系統做空。只准在平盤以上放空 → 實際空到的
# 87.5% 是開盤走高的股票（進場平均高於昨收 +2.02%，禁空令前 42% / -0.21%），
# 11-23 起 8 筆勝率 12%、平均 -3.53%、62% 兩日內停損。規則造成的選擇偏差，
# 非訊號變差。禁空令解除（realbacktest.SHORT_BAN_UNTIL）後自動恢復。
SHORT_BAN_PAUSE = True


def _pick_trade_details(p: dict, side: str = "long") -> str:
    """為單一 pick 組合「進場區 / 停損 / 目標 / R:R」四行摘要.

    資料源：p['_diag'].entry_zone / short_stop / target_price / risk_reward
    這些由 diagnosis.diagnose 已算好。若缺就 return '' 不強加.
    """
    diag = p.get('_diag')
    close = float(p.get('收盤', 0))
    if not diag or close <= 0:
        return ""

    entry_zone = getattr(diag, 'entry_zone', None)
    # ★ 2026-09-22：顯示 R:R 實際採用的操作停損（MA10 / 1.5xATR），
    # 與系統真正的出場規則一致；取不到才退回結構停損。
    stop = (getattr(diag, 'rr_stop', None)
            or getattr(diag, 'short_stop', None))
    target = getattr(diag, 'target_price', None)
    rr = getattr(diag, 'risk_reward', None)

    # 缺任一關鍵欄位 → 標「資料不足」
    if not entry_zone or not stop or not target:
        return "\n      <i>💡 進場資料不足（可能是新上市/停牌股）</i>"

    lo, hi = entry_zone

    # ★ 2026-12-15 禁空令：空單不得以低於平盤的價格放空。
    # p['收盤'] 是 screener 報的前一交易日收盤 = 平盤。
    # 把進場區下緣抬到平盤，讓顯示出來的區間就是「真的掛得到」的範圍。
    ban_line = ""
    if side == "short" and realbacktest.short_ban_active():
        flat = close
        if hi < flat - realbacktest.tick_size(flat) * 0.5:
            return ("\n      <i>🚫 禁空令：整個進場區都在平盤 "
                    f"{flat:.2f} 以下，今日無法放空</i>")
        if lo < flat:
            lo = flat
        ban_line = ("\n      <i>🚫 禁空令：不得低於平盤 "
                    f"<b>{flat:.2f}</b></i>")

    # 進場區狀態：現價已入區 / 等拉回 / 追高
    if close < lo:
        entry_note = "可佈局"
    elif close <= hi:
        entry_note = "✅ 已入區"
    else:
        entry_note = "⏳ 等拉回"

    # 停損 / 目標的距離百分比（以區間中點或收盤為基準）
    ref = (lo + hi) / 2 if entry_zone else close
    stop_pct = (stop / ref - 1) * 100 if ref else 0
    target_pct = (target / ref - 1) * 100 if ref else 0

    # R:R quality tag
    rr_tag = ""
    if rr is not None:
        if rr >= 2.0:
            rr_tag = f"<b>{rr:.2f}</b> 🏆 優"
        elif rr >= MIN_RR:
            rr_tag = f"<b>{rr:.2f}</b> ✅ 可進"
        else:
            rr_tag = f"<b>{rr:.2f}</b> ⚠️ 偏低"
    else:
        rr_tag = "—"

    lines = [
        f"      💰 進場：<b>{lo:.2f}~{hi:.2f}</b> ({entry_note})",
        f"      🛑 停損：<b>{stop:.2f}</b> ({stop_pct:+.2f}%)",
        f"      🎯 目標：<b>{target:.2f}</b> ({target_pct:+.2f}%)",
        f"      📊 R:R = {rr_tag}",
    ]
    return "\n" + "\n".join(lines) + ban_line


def _compute_tldr(long_picks: list, short_picks: list,
                    long_proceed: bool, short_proceed: bool) -> str:
    """組合 TL;DR 決策指令 — 依 R:R 品質統計出「今日該不該進場」.

    Returns HTML line for prepending to public report.
    """
    def _quality(picks):
        good = 0     # R:R ≥ MIN_RR
        excellent = 0  # R:R ≥ 2.0
        for p in picks:
            diag = p.get('_diag')
            rr = getattr(diag, 'risk_reward', None) if diag else None
            if rr is None:
                continue
            if rr >= 2.0:
                excellent += 1
                good += 1
            elif rr >= MIN_RR:
                good += 1
        return good, excellent

    l_good, l_ex = _quality(long_picks) if long_proceed else (0, 0)
    s_good, s_ex = _quality(short_picks) if short_proceed else (0, 0)
    total_good = l_good + s_good
    total_ex = l_ex + s_ex

    if total_good >= 3:
        icon, mode = "🟢", "積極"
        cap_hint = "建議動用 60-80% 部位（含 R:R ≥ 2 優質標的）"
    elif total_good >= 1:
        icon, mode = "🟡", "選擇性"
        cap_hint = f"僅 {total_good} 檔達標，建議 20-40% 部位"
    else:
        icon, mode = "⚪", "觀望"
        cap_hint = (f"⚠️ 今日無 R:R ≥ {MIN_RR} 標的，建議<b>休息不進場</b>")

    ex_note = f"（{total_ex} 檔 R:R ≥ 2 優質）" if total_ex else ""
    return (f"📌 <b>今日決策：{icon} {mode}</b>{ex_note}\n"
            f"   {cap_hint}")


def _section_picks(top_n: int = 4) -> str:
    """跑當前選股，列出 long / short top N.

    Tier1-3 修：top_n 從 5 → 4，並加 min_score 門檻（long ≥ 85, short ≤ -85）
    """
    try:
        # ★ Tier1-3：min_score 門檻 — 依 07-04~08-03 分析，score<80 勝率僅 14.3%
        res = screener.screen(
            min_avg_volume_lots=1000,
            top_n=max(top_n * 3, 15),
            pre_filter_lots_today=200,
            min_score_long=MIN_SCORE_LONG,
            min_score_short=MIN_SCORE_SHORT,
        )
    except Exception as e:
        return f"⚠️ 選股失敗：{html.escape(str(e)[:100])}"
    if res["passed"] == 0:
        return "⚠️ 今日無通過篩選的股票"

    ind_map = res.get("industry_map", {})
    long_raw = res["long"].to_dict("records")
    short_raw = res["short"].to_dict("records")

    rep_l = backtest_filter.apply_all_filters(
        "long", long_raw, industry_map=ind_map)
    rep_s = backtest_filter.apply_all_filters(
        "short", short_raw, industry_map=ind_map)

    # ★ Tier1-2B：美股 overnight gap-down 風險 → 降 long 部位
    # 8 筆 1 日內停損 0 勝、-7.52% 主因是美股大跌台股跳空 gap-down 打穿 MA10
    us_risk = us_market.overnight_gap_risk()
    _LAST_PICKS["us_risk"] = us_risk

    # ★ 2026-12-19：存當日完整評分表給月度遺傳演算法（失敗不影響報告）
    try:
        from . import signal_panel
        _asof, _n = signal_panel.record(
            res.get("full"), us_risk=us_risk.get("level"), source="live")
        print(f"[signal_panel] 存 {_asof} {_n} 檔", flush=True)
    except Exception as _e:
        print(f"[signal_panel] 失敗：{_e}", flush=True)
    if us_risk["level"] == "high":
        # 高風險 → skip long entries 完全
        rep_l.proceed = False
        rep_l.skip_reason = (
            f"Tier1-2B US 跳空風險高：{us_risk['reason']}"
            f" → skip 今日做多"
        )
    elif us_risk["level"] == "medium":
        # 中風險 → 減碼 50%
        rep_l.capital_scale = (rep_l.capital_scale or 1.0) * 0.5

    if (SHORT_BAN_PAUSE and rep_s.proceed
            and realbacktest.short_ban_active()):
        rep_s.proceed = False
        rep_s.skip_reason = ("禁空令期間暫停做空（只准平盤以上放空，"
                             "實際只空得到開盤走高的股票；11-23 起 8 筆勝率 12%）")

    # ★ 抓當前處置股 map — 用於推薦名單重疊警示
    try:
        _disposal_map = disposal.build_active_map()
    except Exception:
        _disposal_map = {}

    # ★ R:R 硬過濾 — 剔除 R:R < MIN_RR 的低品質推薦，避免推「⚠️ 偏低」給 user
    # 若過濾後不足 top_n，就少推幾檔（保質重於保量）
    def _rr_ok(p: dict) -> bool:
        diag = p.get('_diag')
        if not diag:
            return True   # 沒 diag 資料，保守放行
        rr = getattr(diag, 'risk_reward', None)
        return rr is None or rr >= MIN_RR

    long_filtered = ([p for p in rep_l.picks_filtered if _rr_ok(p)][:top_n]
                     if rep_l.proceed else [])
    short_filtered = ([p for p in rep_s.picks_filtered if _rr_ok(p)][:top_n]
                      if rep_s.proceed else [])

    # 緩存到模組級供之後 auto-lock 使用
    _LAST_PICKS["long"] = long_filtered
    _LAST_PICKS["short"] = short_filtered
    _LAST_PICKS["long_hold_days"] = rep_l.hold_days or 5
    _LAST_PICKS["short_hold_days"] = rep_s.hold_days or 5
    _LAST_PICKS["long_capital_scale"] = rep_l.capital_scale or 1.0
    _LAST_PICKS["short_capital_scale"] = rep_s.capital_scale or 1.0
    _LAST_PICKS["long_proceed"] = rep_l.proceed
    _LAST_PICKS["short_proceed"] = rep_s.proceed
    _LAST_PICKS["long_skip_reason"] = rep_l.skip_reason
    _LAST_PICKS["regime_zh"] = getattr(rep_l.regime, "label_zh", "")

    def _fmt_pick(i: int, p: dict, side: str = "long") -> str:
        code = str(p['代號'])
        name = _resolve_name(code, str(p.get('名稱', code)))
        etf_tag = etf_signal.format_signal_for_tg(p.get('_etf_signal'))
        # ★ 處置股警告（紅字）— 20分 / 5分 / 逐筆 三級
        disp_tag = disposal.disposal_warn_tag_for_tg(_disposal_map.get(code))
        header = (f"   {i}. <b>{code} {name}</b>　"
                  f"收 {p['收盤']:.2f}　評分 {p['分數']}"
                  + etf_tag + disp_tag)
        # ★ P0-1：進場價 / 停損 / 目標 / R:R
        trade = _pick_trade_details(p, side)
        return header + (trade if trade else "")

    lines = []
    if rep_l.proceed:
        n_l = len(long_filtered)
        if n_l == 0:
            lines.append(
                f"\n🚫 <b>做多：</b>候選 R:R 全 &lt; {MIN_RR}，"
                "今日無合格做多標的")
        else:
            n_raw = len(rep_l.picks_filtered)
            note = (f"（{n_raw} 檔候選過濾至 {n_l} 檔 R:R ≥ {MIN_RR}）"
                    if n_raw > n_l else "（已套 5 層過濾）")
            lines.append(f"\n🚀 <b>系統推薦做多 Top {n_l}</b>{note}")
            for i, p in enumerate(long_filtered, 1):
                lines.append(_fmt_pick(i, p, side="long"))
    else:
        lines.append(f"\n🚫 <b>做多：</b>{rep_l.skip_reason}")

    if rep_s.proceed:
        n_s = len(short_filtered)
        if n_s == 0:
            lines.append(
                f"\n🚫 <b>做空：</b>候選 R:R 全 &lt; {MIN_RR}，"
                "今日無合格做空標的")
        else:
            n_raw = len(rep_s.picks_filtered)
            note = (f"（{n_raw} 檔候選過濾至 {n_s} 檔 R:R ≥ {MIN_RR}）"
                    if n_raw > n_s else "（已套 5 層過濾）")
            lines.append(f"\n🐻 <b>系統推薦做空 Top {n_s}</b>{note}")
            for i, p in enumerate(short_filtered, 1):
                lines.append(_fmt_pick(i, p, side="short"))
    else:
        lines.append(f"\n🚫 <b>做空：</b>{rep_s.skip_reason}")
    return "\n".join(lines)


# ★ 2026-12-19：小資零股波段（20 萬）— 依 _section_picks 的做多結果
_LAST_SMALL_PLAN: dict = {}


def _section_small_account() -> str:
    """小資＆零股波段操作建議（公開）. 先結算出場，再算今日買進計畫."""
    from . import small_account
    try:
        exits = small_account.check_exits(force_update=True)
        for e in exits:
            print(f"[small] 出場 {e[0]} {e[2]}", flush=True)
    except Exception as e:
        print(f"[small] check_exits 失敗：{e}", flush=True)
    # 主系統的 skip_reason 是給工程看的技術字串，這裡換成白話
    sr = _LAST_PICKS.get("long_skip_reason") or ""
    regime_zh = _LAST_PICKS.get("regime_zh", "")
    if "regime" in sr:
        sr = f"大盤處於{regime_zh}，系統禁止做多，維持現金"
    elif "跳空" in sr:
        sr = "美股前一晚大跌，台股開盤跳空風險高，今天不進場"
    try:
        plan = small_account.plan(
            _LAST_PICKS.get("long") or [],
            bool(_LAST_PICKS.get("long_proceed")),
            float(_LAST_PICKS.get("long_capital_scale") or 0),
            skip_reason=sr,
        )
    except Exception as e:
        return f"\n⚠️ 小資區塊失敗：{html.escape(str(e)[:80])}"
    _LAST_SMALL_PLAN.clear()
    _LAST_SMALL_PLAN.update(plan)
    return small_account.section_public(plan)


def _section_disposal() -> str:
    """處置股名單 (20 分鐘揭示，剛進處置 ≤3 日 或 即將開始) + 跌幅 + 驗證.

    僅 **私人版本** 推送顯示。資料源：TWSE openapi/announcement/punish.
    """
    try:
        stocks = disposal.recent_disposals(
            max_days_in=3,
            interval_filter=20,
            include_upcoming=True,
        )
        stocks = disposal.with_price_data(stocks)
    except Exception:
        return ""
    fallback_used = False
    if not stocks:
        try:
            stocks = disposal.recent_disposals(
                max_days_in=3, interval_filter=None,
                include_upcoming=True,
            )
            stocks = disposal.with_price_data(stocks)
            fallback_used = True
        except Exception:
            stocks = []
    if not stocks:
        return ""

    if fallback_used:
        body = ("\n🚨 <b>處置股名單 — 暫無 20 分鐘剛進處置者</b>\n"
                "   <i>近 3 日其他揭示間隔的處置股：</i>\n"
                + disposal.format_for_tg(stocks, header=False, max_n=5))
    else:
        body = disposal.format_for_tg(stocks)

    # 加上「處置 3 日跌 → 後續勝率」驗證一行
    try:
        verify = disposal.verify_hypothesis(
            drop_threshold_pct=-3.0, forward_days_list=(5, 10))
        n_q = verify.get("n_qualified", 0)
        n_total = verify.get("n_total", 0)
        if n_q > 0:
            stats_5 = verify.get("by_forward", {}).get(5, {})
            stats_10 = verify.get("by_forward", {}).get(10, {})
            n5 = stats_5.get("n", 0)
            sig_warn = " ⚠️ 樣本不足" if n5 < 30 else ""
            verify_line = (
                f"\n   <b>🔬 假設驗證</b>（3 日跌 ≥ 3% → Day-3 買進）{sig_warn}"
                f"\n   N={n_q}/{n_total} ｜ "
                f"+5 日 勝率 <b>{stats_5.get('win_rate', 0):.0f}%</b> "
                f"平均 <b>{stats_5.get('avg', 0):+.2f}%</b> ｜ "
                f"+10 日 勝率 <b>{stats_10.get('win_rate', 0):.0f}%</b> "
                f"平均 <b>{stats_10.get('avg', 0):+.2f}%</b>"
            )
            body += verify_line
    except Exception:
        pass
    return body


def _capital_plan() -> dict:
    """今日各方向可下的檔數與每筆金額 —— 資金配置建議與 09:08 鎖單共用.

    基準資金：100 萬 x (1 + 以最高動用資金計的報酬)（≈ 113.7 萬，12-21）。
    可用資金 = 基準 - 在場部位。
    每筆 = 基準 x POSITION_FRAC x regime 資金比例（美股 medium 再 x0.5）；
    依做多、做空順序、分數排序逐檔扣可用資金，不夠一整筆就停 ——
    與 ga_optimizer.simulate 同規則。已持有同方向的代號不重複計入。
    """
    base = float(realbacktest.TRACK_RESET_CAPITAL)
    cap_note = f"起始 {base/10000:.0f} 萬（08-05 重置）"
    try:
        cu = performance.capital_usage(since=realbacktest.TRACK_RESET_DATE)
        if cu and cu["peak_exposure"] > 0:
            ret = cu["ret_on_peak_pct"]
            base = realbacktest.TRACK_RESET_CAPITAL * (1 + ret / 100)
            cap_note = (f"≈ <b>{base/10000:.1f} 萬</b>"
                        f"（100 萬起，以實際動用資金計 {ret:+.2f}%）")
    except Exception:
        pass
    open_amt, open_n = performance.open_exposure()
    available = max(0.0, base - open_amt)
    left = available
    per, n_fit, n_eligible, side_capital = {}, {}, {}, {}
    for side in ("long", "short"):
        proceed = _LAST_PICKS.get(f"{side}_proceed")
        scale = _LAST_PICKS.get(f"{side}_capital_scale", 1.0) or 0.0
        picks = _LAST_PICKS.get(side) or []
        per[side] = base * POSITION_FRAC * scale
        if not (proceed and picks and scale > 0):
            n_fit[side] = n_eligible[side] = 0
            side_capital[side] = 0.0
            continue
        try:
            held = realbacktest.held_codes(side)
        except Exception:
            held = set()
        elig = [p for p in picks if str(p.get("代號", "")).strip() not in held]
        n_eligible[side] = len(elig)
        k = 0
        for _ in elig:
            if left + 1e-6 < per[side]:
                break
            left -= per[side]
            k += 1
        n_fit[side] = k
        side_capital[side] = per[side] * k
    return {"base": base, "cap_note": cap_note, "open_amt": open_amt,
            "open_n": open_n, "available": available, "per": per,
            "n_fit": n_fit, "n_eligible": n_eligible,
            "side_capital": side_capital}


def _section_capital_allocation() -> str:
    """資金配置建議 — 依當前 regime + Lv4 capital_scale + 推薦檔數.

    ★ 資金規模追蹤累積：若 Track Record 已有資料，base_capital 從
    100 萬 × (1 + 累積淨報酬) 計算，反映「跟隨系統至今實際資金」。

    依賴 _LAST_PICKS 緩存（_section_picks 跑過後才有資料）。
    僅 **私人版本** 推送顯示，不走公開 channel。
    """
    if not (_LAST_PICKS.get("long_proceed") or _LAST_PICKS.get("short_proceed")):
        return ""
    try:
        r = backtest_filter.detect_regime()
    except Exception:
        return ""
    cp = _capital_plan()
    available = cp["available"]
    lines = [f"\n💵 <b>資金配置建議</b>（依當前 regime 動態）"]
    lines.append(f"   大盤：{r.label_zh}　基準資金：{cp['cap_note']}")
    lines.append(f"   在場部位：<b>{cp['open_n']} 檔 {cp['open_amt']/10000:.1f} 萬</b>"
                 f"　可用：<b>{available/10000:.1f} 萬</b>")
    lines.append(f"   每筆 = 基準 x {POSITION_FRAC*100:.0f}% x 方向資金比例；"
                 f"錢不夠一整筆就不下，不平分")
    if sum(cp["n_eligible"].values()) and not sum(cp["n_fit"].values()):
        lines.append("   <b>⚠️ 可用資金不足一筆，今日不建議新開倉</b>"
                     "（等舊單出場釋出資金）")

    for side, zh, emoji in (("long", "做多", "🚀"), ("short", "做空", "🐻")):
        proceed = _LAST_PICKS.get(f"{side}_proceed")
        scale = _LAST_PICKS.get(f"{side}_capital_scale", 1.0) or 0.0
        n_picks = len(_LAST_PICKS.get(side) or [])
        hd = _LAST_PICKS.get(f"{side}_hold_days", 5)
        if not proceed or n_picks == 0 or scale <= 0:
            lines.append(f"   {emoji} {zh}：<b>0%</b>（跳過此方向）")
            continue
        per_stock, k, m = cp["per"][side], cp["n_fit"][side], cp["n_eligible"][side]
        if m == 0:
            lines.append(f"   {emoji} {zh}：0 檔（推薦標的都已持有中）")
            continue
        tail = ("（可用資金不足一筆）" if k == 0 else
                f"（資金只夠 {k}/{m} 檔，依分數取前 {k} 檔）" if k < m else "")
        lines.append(
            f"   {emoji} {zh}：每檔 <b>{per_stock/10000:.1f} 萬</b> x "
            f"<b>{k} 檔</b> = {per_stock*k/10000:.1f} 萬{tail} ｜ "
            f"持有上限 {hd} 日（出場以 MA 移動停利為主）"
        )
    # 依 regime 給資金配置提示
    regime_hints = {
        "sideways":  "📌 整理盤建議減倉至 50%，多空對沖降風險",
        "bull":      "📌 強多頭可全押多單，空單嚴格停損",
        "bear":      "📌 強空頭可全押空單，多單嚴格停損",
        "weak_bull": "📌 弱多頭（回檔中）暫禁多，等站穩 MA20 再進；允空 70%",
        "weak_bear": "📌 弱空頭（反彈中）暫禁空，等跌破 MA20 再空；允多 70%",
    }
    lines.append(f"   <i>{regime_hints.get(r.label, '📌 觀望')}</i>")
    return "\n".join(lines)


def _section_track_record() -> str:
    """系統累積績效 — 7 / 30 日 / all-time，僅看 TG 自動 lock 的 closed sessions.

    新增：
    - vs TWII Alpha 對照（同期間加權指數）
    - Sharpe / Profit Factor 風險調整
    - 統計顯著性警示（N<30 標 ⚠️）
    """
    # ★ TRACK_RESET_DATE 之後才算，之前的作歷史參考
    RESET = realbacktest.TRACK_RESET_DATE
    rows = []
    for days, label in [(7, "過去 7 日"), (30, "過去 30 日"),
                         (None, "自 08-05 起累積")]:
        try:
            tr = realbacktest.track_record(days=days, auto_only=True,
                                           since=RESET)
        except Exception:
            tr = None
        if not tr or tr["n_holdings"] == 0:
            rows.append(f"   {label}：<i>累積中</i>")
            continue
        n = tr["n_holdings"]
        sig_mark = "⚠️" if n < 30 else "📊" if n < 100 else "✅"
        rows.append(
            f"   {label}：命中 <b>{tr['win']}/{n}</b> "
            f"({tr['win_rate']:.0f}%) ｜ 平均 <b>{tr['avg_return_pct']:+.2f}%</b>"
            f" ｜ 最佳 {tr['best']:+.1f}% / 最差 {tr['worst']:+.1f}% {sig_mark}"
        )

    # ★ 累積期 alpha vs TWII + Sharpe / PF（只在有資料時顯示）
    extra_lines = []
    try:
        kpi = performance.summary_kpis(initial_capital=1.0, since=RESET)
        if kpi and kpi.get("n_holdings", 0) > 0:
            sys_net = kpi.get("total_return_net_pct", 0)
            # ★ B2 修：Alpha 對比改用「跟著系統 session 進出的 TWII 複利報酬」
            # 而非 buy-and-hold — 這樣才是 apple-to-apple 比較
            twii_ret = performance.twii_matched_return(since=RESET)
            alpha_str = ""
            if twii_ret is not None:
                alpha = sys_net - twii_ret
                alpha_icon = "🔴" if alpha > 0 else "🟢"
                alpha_str = (f"\n   {alpha_icon} 累積 vs 大盤（同金額同進出同方向）："
                             f"系統 <b>{sys_net:+.2f}%</b> ｜ "
                             f"改做加權指數 {twii_ret:+.2f}% ｜ "
                             f"Alpha <b>{alpha:+.2f}%</b>")
            else:
                alpha_str = (f"\n   📈 累積淨報酬：<b>{sys_net:+.2f}%</b>")
            extra_lines.append(alpha_str)
            # ★ 2026-12-21：以實際同時動用的資金計算報酬
            try:
                cu = performance.capital_usage(since=RESET)
                if cu and cu["peak_exposure"] > 0:
                    extra_lines.append(
                        f"   💼 實際動用資金：同時在場平均 "
                        f"{cu['avg_exposure']/10000:.0f} 萬、最高 "
                        f"{cu['peak_exposure']/10000:.0f} 萬"
                        f"\n      以最高用量計報酬 <b>{cu['ret_on_peak_pct']:+.2f}%</b>"
                        f"（以平均用量計 {cu['ret_on_avg_pct']:+.2f}%）"
                        f"\n      <i>上面的 {sys_net:+.2f}% 以 100 萬為分母，"
                        f"等於假設能同時動用數倍資金</i>")
            except Exception as _e:
                print(f"[capital_usage] {_e}", flush=True)
            # 風險調整
            sharpe = kpi.get("sharpe", 0)
            pf = kpi.get("profit_factor", 0)
            pf_str = f"{pf:.2f}" if pf != float("inf") else "∞"
            sharpe_icon = "🏆" if sharpe > 1.0 else "⚠️" if sharpe > 0 else "❌"
            extra_lines.append(
                f"   {sharpe_icon} Sharpe <b>{sharpe:.2f}</b> ｜ "
                f"Profit Factor <b>{pf_str}</b> ｜ "
                f"最長連虧 {kpi.get('max_consec_loss', 0)} 次"
            )
    except Exception:
        pass

    # 若三個全 "累積中" → 顯示首次啟動說明
    all_empty = all("累積中" in r for r in rows)
    header = ("📊 <b>系統 Track Record</b>"
              "（自 2026-08-05 100 萬起重新起算）")
    if all_empty:
        return (f"\n{header}\n"
                + "\n".join(rows)
                + "\n   <i>📝 Tier1 改善（弱多頭/US 跳空/min_score 85）上線起"
                + "，之前累積 -96.6% 作歷史參考。5 日後首批新 session 結算，"
                + "30 日後數字才有統計意義</i>")
    result = f"\n{header}\n" + "\n".join(rows)
    if extra_lines:
        result += "\n" + "\n".join(extra_lines)
    return result


def _section_realbacktest() -> str:
    """進行中的實盤回測 sessions 當前 P&L."""
    sessions = realbacktest.list_sessions(status="open")
    if not sessions:
        return ""
    lines = ["\n📋 <b>進行中實盤回測</b>"]
    for sess in sessions[:6]:   # 最多 6 個避免過長
        try:
            summary = realbacktest.session_summary(sess.id)
        except Exception:
            continue
        if not summary:
            continue
        side_emoji = "🚀" if sess.side == "long" else "🐻"
        pnl_pct = summary.get("total_return_net_pct",
                               summary.get("total_return_pct", 0))
        pnl = summary.get("total_pnl_net", summary.get("total_pnl", 0))
        win = summary.get("win", 0)
        lose = summary.get("lose", 0)
        target = sess.target_exit_date or "—"
        lines.append(
            f"   {side_emoji} #{sess.id} {sess.lock_date}→{target} "
            f"｜ P&L <b>{pnl:+,.0f}</b> ({pnl_pct:+.2f}%) "
            f"｜ 勝 {win} 負 {lose}"
        )
    # ★ 2026-12-21：逐檔列出持股與出場價位（停損 / 停利）
    hold = _holdings_exit_lines(sessions)
    if hold:
        lines.append(hold)
    return "\n".join(lines)


def _ref_target(code: str, side: str, dff) -> float | None:
    """以今日 K 線重算的參考目標價；只在獲利方向上才回傳."""
    try:
        from . import diagnosis
        d = diagnosis.diagnose(dff, code=code, include_chips=False,
                               detailed=False)
        t = getattr(d, "target_price", None)
        close = float(dff["close"].iloc[-1])
        if t and ((side == "long" and t > close)
                  or (side == "short" and t < close)):
            return float(t)
    except Exception:
        pass
    return None


def _holdings_exit_lines(sessions) -> str:
    """目前持有的每一檔：進場、現價、出場線（標明停損或停利）、收緊點、參考目標."""
    from . import indicators
    rows = []
    for sess in sessions:
        for h in realbacktest.list_holdings(sess.id):
            if h.exit_price is not None:
                continue
            rows.append((sess, h))
    if not rows:
        return ""
    out = [f"\n📌 <b>目前持有 {len(rows)} 檔與出場價位</b>"]
    for sess, h in sorted(rows, key=lambda x: x[1].entry_date):
        side_zh = "多" if sess.side == "long" else "空"
        name = _resolve_name(h.code, h.name)
        head = (f"   <b>{h.code} {html.escape(name)}</b>（{side_zh}）"
                f"{h.entry_date[5:]} 進 {h.entry_price:,.2f}")
        try:
            raw, fresh = price_cache_settled(h.code)
            if raw is not None and not fresh:
                out.append(head + "　<i>（K 線未更新，暫不顯示出場線）</i>")
                continue
            dff = indicators.add_all(raw)
            lv = backtest_filter.exit_levels(dff, sess.side, h.entry_price)
        except Exception:
            lv, dff = None, None
        if not lv:
            out.append(head + "　<i>（取不到 K 線）</i>")
            continue
        brk = "跌破" if sess.side == "long" else "突破"
        out.append(f"{head}　現 {lv['close']:,.2f}（{lv['gain_pct']:+.1f}%）")
        out.append(
            f"      {lv['role']}：收盤{brk} {lv['ref_name']} "
            f"<b>{lv['ref']:,.2f}</b> 出場（約 {lv['line_gain_pct']:+.1f}%）")
        if lv.get("breached"):
            out.append(f"      ⚠️ 現價已{brk}出場線，收盤若仍在線{'下' if sess.side == 'long' else '上'}方就出場")
        if lv["tightened"]:
            out.append(f"      已獲利 {backtest_filter.TRAIL_TIGHTEN_PCT:.0f}% 以上，"
                       f"出場線已收緊到 MA5")
        else:
            out.append(f"      到 {lv['tighten_price']:,.2f}（+"
                       f"{backtest_filter.TRAIL_TIGHTEN_PCT:.0f}%）後改用 MA5 收緊停利")
        tgt = _ref_target(h.code, sess.side, dff)
        if tgt:
            out.append(f"      參考目標 {tgt:,.2f}（系統不在目標價出場，只作參考）")
    return "\n".join(out)


def price_cache_settled(code: str):
    """持股用：先更新再讀、不含今天，回 (df, 是否為前一交易日).

    2026-12-24：原本 price_cache._load() 不更新 → GH 上不在選股範圍的持股
    顯示 06-18 快照（2329 報 55.60、假的「已突破出場線」）。
    """
    from . import price_cache
    return price_cache.settled(code)


# ETF 持股資料最多可落後幾天，超過就不顯示（視為已停更）
_ETF_STALE_DAYS = 10


def _section_etf_changes(max_etfs: int = 5) -> str:
    """主動式 ETF 持股變化（最新一日 vs 前一日）."""
    try:
        # ★ 2026-11-03：top_n() 依 AUM 排序，會把「規模大但持股資料
        # 早就停更」的 ETF 擠進前 5。實測 00985A Nomura 只有 2 個日期
        # 快照、最新停在 2026-09-16，卻出現在報告裡顯示 7 週前的比較
        # （00993A / 00994A / 00995A 也是同類）。
        # 主力 5 檔（00980A/00981A/00982A/00991A/00992A）都是最新的，
        # 所以多撈一些候選再依「持股資料新鮮度」過濾。
        metas = etf.top_n(max_etfs * 3, taiwan_only=True)
    except Exception as e:
        return f"\n📊 <b>主動式 ETF</b>：抓取失敗 ({html.escape(str(e)[:60])})"

    cutoff = (_now_tpe().date() - timedelta(days=_ETF_STALE_DAYS)).isoformat()
    fresh = []
    for m in metas:
        try:
            ds = etf.list_holding_dates(m.code)
        except Exception:
            continue
        if ds and max(ds) >= cutoff:
            fresh.append(m)
        if len(fresh) >= max_etfs:
            break
    metas = fresh
    if not metas:
        return ("\n📊 <b>主動式 ETF</b>：暫無資料"
                "（yfinance 抓 AUM 失敗 + DB 無快照）")
    lines = ["\n📊 <b>主動式 ETF 持股變化</b>"]
    for m in metas:
        # ETF 名稱 fallback：如果 m.name 等於 code 或是英文長串，
        # 重新查 etf_aum 表取最新中文名
        raw_name = (m.name or "").replace("Active ETF", "").strip()
        if raw_name == m.code or not raw_name or len(raw_name) > 25:
            raw_name = _resolve_name(m.code, raw_name)
        short_name = raw_name[:18] if raw_name != m.code else m.code

        dates = etf.list_holding_dates(m.code)
        if len(dates) < 2:
            lines.append(f"   • {m.code} {short_name}　<i>(僅一日，待累積)</i>")
            continue
        try:
            diff = etf.diff_holdings(m.code, dates[0], dates[1])
        except Exception:
            continue
        if diff.empty:
            continue
        new_in = diff[diff["action"] == "NEW"]
        out = diff[diff["action"] == "OUT"]
        inc = diff[diff["action"] == "+INC"].head(3)
        dec = diff[diff["action"] == "-DEC"].head(3)

        # ★ 若 4 種 action 都空（兩天持股完全一樣）→ 跳過整段
        # 避免出現「標題但無明細」的空白 ETF 段
        if new_in.empty and out.empty and inc.empty and dec.empty:
            continue

        lines.append(f"\n   <b>{m.code} {short_name}</b>　"
                     f"({dates[1]} → {dates[0]})")
        if not new_in.empty:
            names = "、".join(f"{r['stock_code']} {r['stock_name']}"
                              for _, r in new_in.head(4).iterrows())
            lines.append(f"     🆕 新進：{names}")
        if not out.empty:
            names = "、".join(f"{r['stock_code']} {r['stock_name']}"
                              for _, r in out.head(4).iterrows())
            lines.append(f"     ❌ 退出：{names}")
        if not inc.empty:
            top_inc = "、".join(
                f"{r['stock_code']} {r['stock_name']}"
                f"(+{int(r['shares_diff']/1000):,}張)"
                for _, r in inc.iterrows())
            lines.append(f"     📈 加碼：{top_inc}")
        if not dec.empty:
            top_dec = "、".join(
                f"{r['stock_code']} {r['stock_name']}"
                f"({int(r['shares_diff']/1000):,}張)"
                for _, r in dec.iterrows())
            lines.append(f"     📉 減碼：{top_dec}")
    return "\n".join(lines)


def build_daily_report(top_n: int = 4,
                        sections: list[str] | None = None) -> str:
    """組合完整報告.

    sections: 控制要包含哪些區塊，None = 全部
              可選: ['regime', 'picks', 'backtest', 'etf']
    """
    if sections is None:
        # ★ 公開版（送 channel）：不含 track_record / capital_allocation
        # 這兩段只送給「TELEGRAM_CHAT_ID_PRIVATE」個人 chat（見 send_daily_report）
        sections = ["regime", "dca", "us_market", "commodities",
                    "picks", "small", "backtest", "etf"]
    now = _now_tpe()
    weekday_zh = "一二三四五六日"[now.weekday()]
    ts_full = now.strftime("%Y-%m-%d %H:%M")
    parts = [
        f"📅 <b>{ts_full} (星期{weekday_zh}) 台北股市分析器每日報告</b>",
        "━━━━━━━━━━━━━━━━━━━",
    ]
    # ★ 各 section 加 breadcrumb print 方便雲端 cron debug — 卡哪段一目瞭然
    import sys as _sys, time as _time
    def _bc(name):
        print(f"[build_report] {_time.strftime('%H:%M:%S')} → {name}",
              flush=True)
    if "track_record" in sections:
        _bc("track_record"); parts.append(_section_track_record())
    if "capital_allocation" in sections:
        _bc("capital_allocation")
        sect = _section_capital_allocation()
        if sect:
            parts.append(sect)
    if "regime" in sections:
        _bc("regime"); parts.append(_section_regime())
    if "dca" in sections:
        _bc("dca")
        sect = _section_dca_alerts()
        if sect:
            parts.append(sect)
    if "us_market" in sections:
        _bc("us_market")
        sect = _section_us_market()
        if sect:
            parts.append(sect)
    if "commodities" in sections:
        _bc("commodities")
        sect = _section_commodities()
        if sect:
            parts.append(sect)
    if "picks" in sections:
        _bc("picks"); parts.append(_section_picks(top_n=top_n))
    if "small" in sections and "picks" in sections:
        _bc("small")
        sect = _section_small_account()
        if sect:
            parts.append(sect)
    if "backtest" in sections:
        _bc("backtest")
        sect = _section_realbacktest()
        if sect:
            parts.append(sect)
    if "etf" in sections:
        _bc("etf")
        sect = _section_etf_changes()
        if sect:
            parts.append(sect)
    _bc("done")

    # ★ P0-1：TL;DR 決策指令 — 依 R:R 品質統計，插在標題正下方
    if "picks" in sections:
        try:
            tldr = _compute_tldr(
                _LAST_PICKS.get("long") or [],
                _LAST_PICKS.get("short") or [],
                _LAST_PICKS.get("long_proceed", False),
                _LAST_PICKS.get("short_proceed", False),
            )
            # 插到標題（parts[0]）與分隔線（parts[1]）之間
            parts.insert(1, tldr)
        except Exception as _e:
            _bc(f"tldr failed: {_e}")
    # 偵測執行環境：GitHub Actions 設 GITHUB_ACTIONS=true
    import os as _os
    is_cloud = (_os.environ.get("GITHUB_ACTIONS") == "true"
                or _os.environ.get("STREAMLIT_RUNTIME_ENV") == "cloud"
                or "/mount/src" in __file__.replace("\\", "/"))
    source_tag = "<i>☁️ 雲端推送</i>\n" if is_cloud else ""
    parts.append(
        "\n━━━━━━━━━━━━━━━━━━━\n"
        + source_tag
        + "<i>by Teddy 中央印製廠_台北股市分析器</i>\n\n"
        + DISCLAIMER
    )
    return "\n".join(parts)


# 鎖單最長等待（分鐘）。08:30 觸發 → 09:08 約需 38 分鐘；
# 設 45 分上限，避免 screener 異常時把 GH Actions job 拖爆
# （workflow timeout-minutes: 60）。
_MAX_LOCK_WAIT_MIN = 45


def _market_open_today() -> tuple[bool, str]:
    """今天台股有沒有開盤？用 MIS 報價的「資料日期」直接問市場.

    ★ 2026-11-03：原本 send_daily_report 只擋週末（weekday >= 5），
    沒有休市日的概念。2026-09-25（颱風假）照樣鎖了 session #95，
    5 檔全部用 09-24 的收盤價當進場價 —— 等於建了一筆不存在的交易。
    （實測 08-05 起 59 個 session 中有 1 個中招，5/144 持股 = 3%。）

    不自己維護休市日曆的理由：颱風假無法預先排程，日曆一定會過時。
    MIS 在休市日回的是「上一個交易日」的資料，比對日期即可判定。

    回傳 (是否開盤, 判定依據)。MIS 完全無回應時 fail-open（放行），
    避免 MIS 短暫故障就讓當天的 Track Record 整個缺一筆。
    """
    today = _now_tpe().strftime("%Y-%m-%d")
    for ref in ("2330", "2317", "2454"):
        try:
            q = live.quote(ref)
        except Exception:
            continue
        if q and getattr(q, "date", None):
            return (q.date == today,
                    f"{ref} 報價日期 {q.date}（今日 {today}）")
    return True, "MIS 無回應，無法判定休市 → 放行"


def _wait_until_market_open() -> str:
    """等到台北 09:08 再鎖單；回傳 log 訊息（不需等待時回空字串）."""
    import time as _time

    now = _now_tpe()
    if realbacktest.live_price_trustworthy(now):
        return ""
    target = now.replace(hour=realbacktest.LIVE_PRICE_SAFE_TIME.hour,
                         minute=realbacktest.LIVE_PRICE_SAFE_TIME.minute,
                         second=0, microsecond=0)
    wait_s = (target - now).total_seconds()
    if wait_s <= 0:
        return ""
    if wait_s > _MAX_LOCK_WAIT_MIN * 60:
        # 超出上限（例如凌晨被手動觸發）→ 不等，但明確標記價格來源不可信
        return (f"⚠️ 現在 {now:%H:%M} 距 09:08 超過 {_MAX_LOCK_WAIT_MIN} 分，"
                f"不等待；進場價將走 cache/fallback 而非即時價")
    _time.sleep(wait_s)
    return f"⏳ 等待至 09:08 再鎖單（等了 {wait_s/60:.0f} 分）"


def _auto_lock_today_picks(top_n: int) -> list[str]:
    """把 _LAST_PICKS 緩存的 long / short 推薦 lock 進 realbacktest.

    呼叫前 _section_picks 必須已執行過（緩存才有資料）。
    每邊資金預設 100 萬 × capital_scale（regime-aware）。
    回傳 ['long #123 (5 檔)', ...] log 訊息。

    ★ 2026-09-17：鎖單前等到台北 09:08。08:30 觸發時台股尚未開盤，
      MIS 回的是盤前試撮參考價（可能是漲跌停），會污染進場價。
      報告本身仍在 08:30 正常推出，只有「鎖單」這個動作往後挪。
    """
    msgs = []

    waited = _wait_until_market_open()
    if waited:
        msgs.append(waited)

    # ★ 非交易日（颱風假 / 國定假日）不鎖單 —— 否則會用前一交易日的
    # 收盤價建出一筆從未發生的交易。
    is_open, why = _market_open_today()
    if not is_open:
        msgs.append(f"⏭️ 今日非交易日，略過鎖單（{why}）")
        return msgs
    # ★ 2026-12-21：鎖單金額 = 資金配置建議（扣掉在場部位後的可用資金），
    # 紙上帳不再動用超過基準資金的錢 —— Track Record 從此描述真實可跟的帳戶。
    cp = _capital_plan()
    for side in ("long", "short"):
        picks = _LAST_PICKS.get(side) or []
        if not picks or not _LAST_PICKS.get(f"{side}_proceed"):
            continue
        hold_days = _LAST_PICKS.get(f"{side}_hold_days", 5)
        side_cap = cp["side_capital"].get(side, 0.0)
        if cp["n_fit"].get(side, 0) == 0:
            msgs.append(f"{side}: skip（可用 {cp['available']/10000:.1f} 萬 "
                        f"不足一筆 {cp['per'][side]/10000:.1f} 萬）")
            continue
        try:
            sid = realbacktest.lock_session_auto(
                side, picks,
                capital=side_cap, per_stock=cp["per"][side],
                hold_days=hold_days,
                note=f"08:30 daily (n={len(picks)}, maxhold={hold_days}d)",
            )
            if sid is None:
                msgs.append(f"{side}: skip (今日已 lock)")
            else:
                msgs.append(f"{side} #{sid} ({len(picks)} 檔)")
        except Exception as e:
            msgs.append(f"{side} 失敗: {str(e)[:60]}")

    # ★ 2026-12-19：小資帳戶同一時點用即時價建倉
    if _LAST_SMALL_PLAN.get("items"):
        try:
            from . import small_account
            msgs += small_account.lock_today(
                _LAST_SMALL_PLAN, _LAST_PICKS.get("long_hold_days", 10))
        except Exception as e:
            msgs.append(f"small 失敗: {str(e)[:60]}")
    return msgs


def build_private_addendum() -> str:
    """組合「私人加值資訊」訊息 — Track Record + 資金配置.

    這份訊息只送 TELEGRAM_CHAT_ID_PRIVATE，不走公開 channel。
    依賴 _LAST_PICKS 已被 _section_picks 填充（呼叫前需先 build_daily_report）。
    """
    now = _now_tpe()
    parts = [
        f"🔒 <b>{now.strftime('%Y-%m-%d %H:%M')} 私人加值資訊</b>",
        "━━━━━━━━━━━━━━━━━━━",
    ]
    tr = _section_track_record()
    if tr:
        parts.append(tr)
    ca = _section_capital_allocation()
    if ca:
        parts.append(ca)
    disp = _section_disposal()
    if disp:
        parts.append(disp)
    try:
        from . import small_account
        parts.append(small_account.section_private())
    except Exception as e:
        parts.append(f"\n⚠️ 小資績效失敗：{html.escape(str(e)[:80])}")
    parts.append(
        "\n━━━━━━━━━━━━━━━━━━━\n"
        "<i>🔒 僅本人可見 ｜ 不送公開 channel</i>"
    )
    return "\n".join(parts)


def send_daily_report(top_n: int = 5,
                       sections: list[str] | None = None,
                       auto_fetch_etf: bool = True,
                       auto_track: bool = True,
                       prebuilt_text: str | None = None) -> tuple[bool, str]:
    """組合並發送每日報告.

    prebuilt_text: 若已在外部呼叫過 build_daily_report(top_n, sections)，
                   可傳入避免重複執行（雲端 screener.screen() 300 檔 ≈ 25 分鐘，
                   跑兩次會超時）。傳入時仍會執行 auto_lock（需 _LAST_PICKS 已填）.
    auto_fetch_etf: 發送前先自動抓主動式 ETF 最新持股（True=確保資料最新）。
    auto_track: True 時自動結算到期 session + lock 今日推薦進 realbacktest.

    雙軌推送：
      ◦ 公開 channel（TELEGRAM_CHAT_ID）：行情/regime/推薦/ETF/美股
      ◦ 私人 chat（TELEGRAM_CHAT_ID_PRIVATE）：上面那份 + Track Record + 資金配置
    """
    import os as _os

    # === Phase 0: 處置股快照（累積 disposal_history.db 給長期驗證用）===
    try:
        disposal.snapshot_today()
    except Exception:
        pass

    # === Phase 2: 結算到期 sessions（在算 track record 之前） ===
    expired_log = []
    if auto_track:
        try:
            for sid, n, pnl in realbacktest.auto_close_expired():
                expired_log.append(f"#{sid} n={n} P&L={pnl:+,.0f}")
        except Exception as e:
            expired_log.append(f"auto_close 失敗: {str(e)[:60]}")

    # === Phase 2.5: MA10 停損檢查（防「用戶沒設 midday cron」情境）===
    # 08:30 也掃 MA10 停損，用最新 K 線。跟 midday cron 是 belt-and-suspenders
    # 冗餘設計 — 兩者都跑 = 早晚各檢查一次
    stop_log = []
    if auto_track:
        try:
            triggered = realbacktest.check_stop_loss_open_sessions(
                force_update=True)
            for sid, items in triggered.items():
                for code, name, side, reason, exit_p in items:
                    emoji = "🛑" if side == "long" else "↩️"
                    stop_log.append(
                        f"{emoji} #{sid} {code} {name} @ {exit_p:.2f}")
        except Exception as e:
            stop_log.append(f"stop_check 失敗: {str(e)[:60]}")

    # ★ auto_fetch_etf 移到 scripts/send_daily_report.py 呼叫 build 之前執行，
    # 這裡改為「若 prebuilt_text 沒提供才 fetch（本機直接呼叫 send_daily_report 場景）」
    if auto_fetch_etf and not prebuilt_text:
        try:
            metas = etf.top_n(5, taiwan_only=True)
            if metas:
                etf_scraper.fetch_all([m.code for m in metas])
        except Exception as _e:
            print(f"[auto_fetch_etf] {_e}", flush=True)

    # 1) 公開版 → 預設 TELEGRAM_CHAT_ID（channel）
    # 若外部已 build（e.g. preview 用），直接用 prebuilt_text 避免重複跑 screener
    if prebuilt_text:
        public_text = prebuilt_text
    else:
        public_text = build_daily_report(top_n=top_n, sections=sections)
    ok, msg = telegram_notify.send_long(public_text, parse_mode="HTML")

    # === Phase 1: 公開推送成功 → 自動 lock 今日推薦（須在私人 addendum 前） ===
    lock_log = []
    if ok and auto_track:
        try:
            lock_log = _auto_lock_today_picks(top_n=top_n)
        except Exception as e:
            lock_log.append(f"auto_lock 失敗: {str(e)[:60]}")

    # 2) 私人加值版 → 只送 TELEGRAM_CHAT_ID_PRIVATE
    private_log = []
    private_chat = _os.environ.get("TELEGRAM_CHAT_ID_PRIVATE", "").strip()
    if not private_chat:
        # 也可從 streamlit secrets 讀
        try:
            import streamlit as _st
            private_chat = str(_st.secrets.get("telegram", {})
                                .get("chat_id_private", "")).strip()
        except Exception:
            private_chat = ""
    if ok and private_chat:
        try:
            addendum = build_private_addendum()
            ok_p, msg_p = telegram_notify.send_long_to(
                addendum, private_chat, parse_mode="HTML")
            private_log.append(("✅" if ok_p else "❌") + f" 私人 → {msg_p}")
        except Exception as e:
            private_log.append(f"私人推送 EXC: {str(e)[:60]}")
    elif not private_chat:
        private_log.append("⏭️ 私人推送跳過（未設 TELEGRAM_CHAT_ID_PRIVATE）")

    # ★ 2026-12-21：資料新鮮度守門 + 實盤／模擬比對（只回報、不阻擋）
    if ok:
        try:
            from . import integrity
            _send = ((lambda t: telegram_notify.send_long_to(
                t, private_chat, parse_mode="HTML")) if private_chat else None)
            _, integ_log = integrity.run(_LAST_PICKS, send=_send)
            private_log.append(integ_log)
        except Exception as e:
            private_log.append(f"守門 EXC: {str(e)[:60]}")

    # 把 auto_track + 私人推送訊息附在回傳 msg 後面（給 GH Actions log 看）
    suffix_parts = []
    if expired_log:
        suffix_parts.append(f"結算 {len(expired_log)}: " + "; ".join(expired_log))
    if stop_log:
        suffix_parts.append(f"停損 {len(stop_log)}: " + "; ".join(stop_log))
    if lock_log:
        suffix_parts.append(f"鎖入: " + "; ".join(lock_log))
    if private_log:
        suffix_parts.append("; ".join(private_log))
    if suffix_parts:
        msg = (msg or "") + " ｜ " + " ｜ ".join(suffix_parts)

    return ok, msg
