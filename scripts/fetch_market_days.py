"""
市場の節目の日を、規則と休場日表から計算する（通信・AI の呼び出しなし）。

作るもの（今年と来年）:
  1. 日本のメジャーSQ（3・6・9・12月の第2金曜。休場なら直前の営業日）
  2. 米国のクアドラプル・ウィッチング（同じ月の第3金曜。休場なら直前の営業日）
  3. 米国の短縮取引（13:00 引け）
  4. 毎年くり返す予定のうち、来年分がまだ無いもの（決算シーズン・ジャクソンホール・春闘・税制改正大綱）
     → 前年の364日後（曜日が同じ）を「推定」で置く。公式の発表日は claud-code の
       earnings-announce-watch/event_date_check.py が月1回 AI で確かめ、確定に直す

なぜ（2026-12-29）: 1・2 は1回かぎりの追加スクリプトで2026年分だけを入れたため、年が明けると
予定が1件も無くなるところだった。毎日作り直せば年をまたいでも切れない。

出力: tmp/fetch_market_days_out.json → notion_upsert.py が取り込む
"""
from __future__ import annotations

import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import load_canonical_events, log, write_tmp  # noqa: E402
from market_holiday_rules import us_early_closes  # noqa: E402
from release_rules import at_rule_time, is_open, jp_calendar_known, rule_by_prefix  # noqa: E402

SQ_MONTHS = (3, 6, 9, 12)

SQ_DESC = ("日経225先物・TOPIX先物・指数オプションの特別清算指数（SQ）算出日"
           "（第2金曜日 09:00 寄り付き。休場なら直前の営業日）。算出値は寄り付きの板で決まる。")
QUAD_DESC = ("米国株価指数先物・指数オプション・個別株先物・個別株オプションが同時満期"
             "（第3金曜日。休場なら直前の営業日）。引け前後のボラティリティ上昇と出来高急増に注意。")
EARLY_DESC = "米国の株式市場は 13:00（米東部時間）で引ける。出来高が細りやすい。"

# 毎年くり返す予定。頭の文字列 → 題名を作る関数（None なら前年の題名のまま）
ANNUAL = {
    "us_earnings_": lambda title, y: re.sub(r"\d{4}年", f"{y - 1}年", title),   # Q4(2026年10-12月期)…
    "us_jacksonhole_": None,
    "jp_shunto_": None,
    "jp_tax_reform_": lambda title, y: f"令和{y + 1 - 2018}年度 税制改正大綱",
}


def nth_friday(year: int, month: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(4 - first.weekday()) % 7 + 7 * (n - 1))


def on_or_before_open(prefix: str, d: date) -> date:
    """d が休場なら直前の営業日へ（SQ・満期日の前倒しの決まり）"""
    while not is_open(rule_by_prefix(prefix), d):
        d -= timedelta(days=1)
    return d


def _year_month(ev: dict) -> tuple[int, int] | None:
    """id の年月。月の無い id（us_jacksonhole_2026）は月を 0 にする"""
    m = re.search(r"_(\d{4})(?:-(\d{2}))?", str(ev.get("id", "")))
    return (int(m.group(1)), int(m.group(2) or 0)) if m else None


def _market_event(seed: list[dict], prefix: str, d: date, title: str, country: str,
                  importance: int, desc: str, confirmed: bool) -> dict:
    """計算した日付の予定。同じ年月の予定がシードにあれば id と結果欄を引き継ぐ（重複を作らない）"""
    base = next((e for e in seed if str(e.get("id", "")).startswith(prefix)
                 and _year_month(e) == (d.year, d.month)), {})
    rule = rule_by_prefix(prefix)
    local, utc = at_rule_time(rule, d)
    ev = {
        "id": base.get("id") or f"{prefix}{d.year}-{d.month:02d}",
        "title": title, "category": "MARKET", "country": country,
        "datetime_utc": utc, "datetime_local": local, "timezone": rule.tz,
        "importance": importance, "is_estimated": not confirmed, "description": desc,
        "source_url": base.get("source_url"), "result": base.get("result"),
    }
    if confirmed:
        ev["official_live"] = True   # 休場日表の範囲内は確定。古い誤りの行も直す
    return ev


def build_market_days(seed: list[dict], years: list[int]) -> list[dict]:
    out = []
    for y in years:
        for mo in SQ_MONTHS:
            d = on_or_before_open("jp_majorsq_", nth_friday(y, mo, 2))
            out.append(_market_event(seed, "jp_majorsq_", d, f"日メジャーSQ ({mo}月)", "JP", 2,
                                     SQ_DESC, jp_calendar_known(d)))
            d = on_or_before_open("us_quadwitch_", nth_friday(y, mo, 3))
            out.append(_market_event(seed, "us_quadwitch_", d, f"米クアドラプル・ウィッチング ({mo}月SQ)", "US", 2,
                                     QUAD_DESC, True))
        for d in sorted(us_early_closes(y)):
            out.append(_market_event(seed, "us_earlyclose_", d, "米国株 短縮取引（13:00引け）", "US", 1,
                                     EARLY_DESC, True))
    return out


def roll_annual(seed: list[dict], years: list[int]) -> list[dict]:
    """毎年くり返す予定で、その年の分が無いものを前年から推定で作る（ある年には触らない）"""
    out = []
    for prefix, retitle in ANNUAL.items():
        rows = {_year_month(e): e for e in seed if str(e.get("id", "")).startswith(prefix)}
        for y in years:
            for (py, mo), prev in list(rows.items()):
                if py != y - 1 or (y, mo) in rows:
                    continue
                zone = ZoneInfo(prev.get("timezone") or "Asia/Tokyo")
                local = datetime.fromisoformat(prev["datetime_utc"].replace("Z", "+00:00")).astimezone(zone)
                # 現地の時計の時刻を保って364日進める（夏時間をまたいでもずれない）
                local = (local.replace(tzinfo=None) + timedelta(days=364)).replace(tzinfo=zone)
                ev = {k: v for k, v in prev.items() if k not in ("date_stable_days", "official_live")}
                ev.update(
                    id=f"{prefix}{y}" + (f"-{mo:02d}" if mo else ""),
                    title=retitle(prev["title"], y) if retitle else prev["title"],
                    datetime_local=local.isoformat(),
                    datetime_utc=local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    is_estimated=True, result=None)
                rows[(y, mo)] = ev
                out.append(ev)
    return out


def main() -> int:
    seed = load_canonical_events().get("events", [])
    this_year = datetime.now(ZoneInfo("Asia/Tokyo")).year
    years = [this_year, this_year + 1]
    days, annual = build_market_days(seed, years), roll_annual(seed, years)
    path = write_tmp("fetch_market_days_out", {"events": days + annual})
    log(f"fetch_market_days: SQ・満期・短縮取引 {len(days)} 件、毎年の予定の推定 {len(annual)} 件 → {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
