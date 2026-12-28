"""
日銀 金融政策決定会合スケジュールから今後の会合日を取得し、tmp/fetch_boj_out.json に出力する。

ベストエフォート：パース失敗時は何も書かない。
成功時は is_estimated=False で events を出力する。
"""
from __future__ import annotations

import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import write_tmp, log, record_fetch_warning  # noqa: E402


BOJ_URL = "https://www.boj.or.jp/mopo/mpmsche_minu/index.htm"

# 月名（日本語）→ 月番号
JP_MONTH_MAP = {
    "1月": 1, "2月": 2, "3月": 3, "4月": 4, "5月": 5, "6月": 6,
    "7月": 7, "8月": 8, "9月": 9, "10月": 10, "11月": 11, "12月": 12,
}


def fetch_html() -> str | None:
    try:
        r = requests.get(BOJ_URL, timeout=30, headers={
            "User-Agent": "investor-calendar-bot/1.0",
            "Accept-Language": "ja,en;q=0.9",
        })
        if r.status_code == 200:
            r.encoding = r.apparent_encoding or "utf-8"
            return r.text
        log(f"  fetch_boj: HTTP {r.status_code}、スキップ")
        return None
    except Exception as e:
        log(f"  fetch_boj: 取得失敗 ({type(e).__name__}: {e})、スキップ")
        return None


def parse_boj_meetings(html: str) -> list[dict]:
    """「表　2027年」の1列目「1月21日（木）・22日（金）」から、会合の最終日（結果発表の日）を取り出す。

    2列目以降は主な意見・議事要旨の公表日なので読まない。以前はページ全体から日付を拾い、
    手元の一覧に既にある id だけを残していたため、新しい年の会合が1件も入らず警告も出なかった（2026-12-29）。
    """
    events = []
    for table in BeautifulSoup(html, "html.parser").find_all("table"):
        caption = table.find("caption")
        ym = re.search(r"(20\d{2})年", caption.get_text(strip=True)) if caption else None
        if not ym:
            continue
        for row in table.find_all("tr"):
            cell = row.find("td")
            # 「N月D日（曜）・D日（曜）」。月をまたぐ会合は「N月D日（曜）・M月D日（曜）」
            m = re.match(r"(\d{1,2})月\s*(\d{1,2})日（.）(?:・(?:(\d{1,2})月)?\s*(\d{1,2})日（.）)?",
                         cell.get_text(strip=True)) if cell else None
            if not m:
                continue
            month, day = int(m.group(3) or m.group(1)), int(m.group(4) or m.group(2))
            local = datetime(int(ym.group(1)), month, day, 12, tzinfo=timezone(timedelta(hours=9)))
            events.append({
                "id": f"jp_boj_{local:%Y-%m-%d}",
                "title": f"日銀金融政策決定会合 ({month}月会合)",
                "category": "BOJ",
                "country": "JP",
                "datetime_utc": local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "datetime_local": local.isoformat(),
                "timezone": "Asia/Tokyo",
                "importance": 3,
                "is_estimated": False,
                "description": "結果発表は最終日の正午頃、総裁会見は15:30頃。",
                "source_url": BOJ_URL,
            })
    return events


def load_target_years() -> set[int]:
    try:
        from common import load_tmp  # noqa: E402
        data = load_tmp("build_events_out")
        years = set(int(y) for y in data.get("covered_years", []))
        if years:
            return years
    except Exception:
        pass
    now_year = datetime.now(timezone.utc).year
    return {now_year, now_year + 1}


def main() -> int:
    html = fetch_html()
    if not html:
        log("fetch_boj: 日銀サイト取得失敗 → 出力ファイルなし")
        record_fetch_warning("fetch_boj", "日銀サイト取得失敗 → シード値で継続")
        return 0
    try:
        events = parse_boj_meetings(html)
    except Exception as e:
        log(f"fetch_boj: HTML パース失敗 ({type(e).__name__}: {e}) → 出力ファイルなし")
        record_fetch_warning("fetch_boj", f"HTMLパース失敗 ({type(e).__name__}) → シード値で継続")
        return 0
    if not events:
        log("fetch_boj: 会合が抽出できず、スキップ")
        record_fetch_warning("fetch_boj", "抽出ゼロ（サイト構造変化の疑い） → シード値で継続")
        return 0

    target_years = load_target_years()
    filtered = [e for e in events if int(e["id"][7:11]) in target_years]
    per_year = {y: sum(e["id"].startswith(f"jp_boj_{y}") for e in filtered) for y in target_years}
    log(f"fetch_boj: 会合 {len(filtered)} 件（{ {y: n for y, n in per_year.items() if n} }）")
    # 会合は年8回。違う数なら読み落としか書式の変化なので、反映せずに知らせる
    odd = {y: n for y, n in per_year.items() if n not in (0, 8)}
    if odd or not filtered:
        record_fetch_warning("fetch_boj", f"会合の数が年8回でない（{odd or '0件'}）→ シード値で継続")
        return 0

    path = write_tmp("fetch_boj_out", {"events": filtered, "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    log(f"fetch_boj: {len(filtered)} 件の日銀会合を {path} に書き出し")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
