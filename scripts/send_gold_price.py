"""展寬貴金屬當日回收牌價 — 週一～週六 11:20（台北）推公開頻道.

2026-12-22 起從 08:30 日報獨立出來（使用者要求）。
觸發：cron-job.org 11:20 打 workflow_dispatch；GH 內建 schedule 03:20 UTC 當備援
（GH schedule 常延遲數小時，有 dedup，同一天只推一次）。

環境變數：
  TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID / TELEGRAM_CHAT_ID_PRIVATE
  FORCE_SEND=1   跳過星期日與 dedup 檢查

退出碼：0 成功或今日不需推送、1 失敗.
"""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TPE_TZ = timezone(timedelta(hours=8))
RETRIES = 3            # 展寬網站偶發連不上 → 每 60 秒重試，最多 3 次


def _already_sent_today() -> bool:
    """同一天已有成功的 run，或有 run_number 更小的並行 run → True（skip）."""
    try:
        import requests
        repo = os.environ.get("GITHUB_REPOSITORY")
        if not repo:
            return False
        me = os.environ.get("GITHUB_RUN_ID")
        my_no = int(os.environ.get("GITHUB_RUN_NUMBER", "0") or 0)
        r = requests.get(
            f"https://api.github.com/repos/{repo}/actions/workflows/"
            "gold-price.yml/runs?per_page=20", timeout=10,
            headers={"Accept": "application/vnd.github+json"})
        if r.status_code != 200:
            return False
        today = datetime.now(TPE_TZ).date()
        for run in r.json().get("workflow_runs", []):
            if str(run.get("id")) == me:
                continue
            ts = run.get("run_started_at", "")
            try:
                d = datetime.fromisoformat(ts.replace("Z", "+00:00")
                                           ).astimezone(TPE_TZ).date()
            except Exception:
                continue
            if d != today:
                continue
            if run.get("status") == "completed" \
                    and run.get("conclusion") == "success":
                return True
            no = int(run.get("run_number", 0) or 0)
            if run.get("status") in ("in_progress", "queued", "waiting",
                                     "pending") and no and my_no and no < my_no:
                return True
        return False
    except Exception:
        return False


def main() -> int:
    now = datetime.now(TPE_TZ)
    force = os.environ.get("FORCE_SEND") == "1"
    if now.weekday() == 6 and not force:
        print("星期日不推送")
        return 0
    if not force and _already_sent_today():
        print("今日已推送（或有較早的並行 run），skip")
        return 0

    from analyzer import daily_report, telegram_notify
    ok, logs = telegram_notify.preflight()
    for line in logs:
        print(f"[preflight] {line}")
    if not ok:
        print("TG 健檢未過，中止", file=sys.stderr)
        return 1

    msg = None
    for i in range(1, RETRIES + 1):
        msg = daily_report.gold_price_message()
        if msg:
            break
        print(f"展寬牌價抓取失敗（第 {i}/{RETRIES} 次）")
        if i < RETRIES:
            time.sleep(60)
    if not msg:
        private = os.environ.get("TELEGRAM_CHAT_ID_PRIVATE")
        if private:
            telegram_notify.send_to(
                f"⚠️ 展寬貴金屬牌價 {now:%m-%d %H:%M} 抓取失敗"
                f"（重試 {RETRIES} 次），今日未推送公開頻道", private)
        return 1

    print(msg)
    ok, info = telegram_notify.send(msg)
    print(f"SEND RESULT {ok} {info}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
