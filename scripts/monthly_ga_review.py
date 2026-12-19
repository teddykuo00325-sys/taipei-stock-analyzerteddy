"""每月策略檢查（遺傳演算法）入口 — GH Actions monthly-ga-review.yml 呼叫.

只提案、不改參數。結果寫入 signal_panel.db 的 ga_runs 表，並推私人 chat。

用法：
  python scripts/monthly_ga_review.py              # 只印出，不推送
  python scripts/monthly_ga_review.py --send       # 推私人 chat
  python scripts/monthly_ga_review.py --no-fetch   # 本機：只用既有 K 線快取
"""
from __future__ import annotations

import argparse
import gzip
import os
import re
import sys
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _restore_ohlcv() -> None:
    db = ROOT / "data" / "ohlcv.db"
    gz = ROOT / "data" / "ohlcv.db.gz"
    if db.exists() or not gz.exists():
        return
    with gzip.open(gz, "rb") as fin, open(db, "wb") as fout:
        fout.write(fin.read())
    print(f"[restore] {gz.name} → ohlcv.db")


def _private_chat() -> str:
    chat = os.environ.get("TELEGRAM_CHAT_ID_PRIVATE", "").strip()
    if chat:
        return chat
    try:
        import tomllib
        sec = tomllib.loads((ROOT / ".streamlit" / "secrets.toml")
                            .read_text(encoding="utf-8"))
        return str(sec.get("telegram", {}).get("chat_id_private", "")).strip()
    except Exception:
        return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--no-fetch", action="store_true")
    ap.add_argument("--end", default=None)
    a = ap.parse_args()

    from analyzer import ga_optimizer, signal_panel, telegram_notify

    if a.send:
        ok, logs = telegram_notify.preflight()
        for l in logs:
            print(f"[preflight] {l}")
        if not ok:
            print("❌ TG 健檢未過 — 中止", file=sys.stderr)
            return 1
        chat = _private_chat()
        if not chat:
            print("❌ 未設 TELEGRAM_CHAT_ID_PRIVATE — GA 提案只推私人，中止",
                  file=sys.stderr)
            return 1

    _restore_ohlcv()
    run = ga_optimizer.monthly_review(end=a.end, fetch=not a.no_fetch)
    signal_panel.save_ga_run(run)
    text = ga_optimizer.format_tg(run)
    print("=" * 60)
    print(re.sub(r"<[^>]+>", "", text))
    print("=" * 60)
    if a.send:
        ok, msg = telegram_notify.send_long_to(text, chat, parse_mode="HTML")
        print(("✅ " if ok else "❌ ") + str(msg))
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
