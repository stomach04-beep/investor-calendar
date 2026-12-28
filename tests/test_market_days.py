"""
市場の節目（SQ・短縮取引・アノマリー・日銀会合・毎年の予定）が年をまたいでも切れないことの試験。通信なし。
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_release_rules as crr  # noqa: E402
import fetch_anomalies as fa  # noqa: E402
import fetch_boj as fb  # noqa: E402
import fetch_market_days as fm  # noqa: E402
import update_market_holidays as um  # noqa: E402
from market_holiday_rules import is_us_market_open, us_early_closes  # noqa: E402
from release_rules import is_jp_open  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
D = date.fromisoformat


def _dates(events, prefix):
    return [e["datetime_local"][:10] for e in events if e["id"].startswith(prefix)]


def test_boj_next_year_without_seed():
    """手元の一覧に無い翌年の会合も入る（2027年が0件だった事故）。公表日の列は拾わない"""
    ids = [e["id"][7:] for e in fb.parse_boj_meetings((FIX / "boj_mpmsche_2026-12-29.html").read_text(encoding="utf-8"))]
    assert [i for i in ids if i.startswith("2027")] == [
        "2027-01-22", "2027-03-18", "2027-04-28", "2027-06-11",
        "2027-07-22", "2027-09-22", "2027-10-29", "2027-12-17"]
    assert len(ids) == 16


def test_sq_moves_off_holidays():
    ev = fm.build_market_days([], [2022, 2026, 2027])
    assert "2027-06-17" in _dates(ev, "us_quadwitch_")     # 第3金曜 6/18 はジューンティーンスの振替で休場
    assert "2026-06-18" in _dates(ev, "us_quadwitch_")
    assert _dates(ev, "jp_majorsq_2027") == ["2027-03-12", "2027-06-11", "2027-09-10", "2027-12-10"]


def test_existing_id_is_kept():
    seed = [{"id": "jp_majorsq_2026-03-13", "datetime_utc": "2026-03-13T00:00:00Z", "result": "x"}]
    ev = [e for e in fm.build_market_days(seed, [2026]) if e["id"].startswith("jp_majorsq_2026-03")]
    assert len(ev) == 1 and ev[0]["id"] == "jp_majorsq_2026-03-13" and ev[0]["result"] == "x"


def test_early_closes_match_exchange():
    """exchange_calendars（XNYS）が持つ 2020〜2027年の短縮取引日と一致（2026-12-29 に取得した一覧）"""
    known = ["2020-11-27", "2020-12-24", "2021-11-26", "2022-11-25", "2023-07-03", "2023-11-24", "2024-07-03",
             "2024-11-29", "2024-12-24", "2025-07-03", "2025-11-28", "2025-12-24", "2026-11-27", "2026-12-24",
             "2027-11-26"]
    assert sorted(d for y in range(2020, 2028) for d in us_early_closes(y)) == [D(s) for s in known]


def test_anomalies_never_on_closed_days():
    for e in fa.build_all(list(range(2022, 2036))):
        d = D(e["datetime_local"][:10])
        assert (is_jp_open if e["country"] == "JP" else is_us_market_open)(d), e["id"]
    assert fa.anchor_date("us_santa_rally", "US", 2026, 12, 24) == D("2026-12-24")   # 最後の5営業日の初日
    assert fa.anchor_date("us_santa_rally", "US", 2027, 12, 24) == D("2027-12-27")


def test_annual_events_roll_forward_once():
    seed = [
        {"id": "us_earnings_2026-04-14", "title": "Q1(1-3月期)決算シーズン開始", "datetime_utc": "2026-04-14T11:00:00Z",
         "timezone": "America/New_York", "is_estimated": False, "result": "済"},
        {"id": "jp_tax_reform_2026", "title": "令和9年度 税制改正大綱", "datetime_utc": "2026-12-18T03:00:00Z",
         "timezone": "Asia/Tokyo"},
        {"id": "jp_shunto_2026", "title": "春闘集中回答日", "datetime_utc": "2026-03-18T03:00:00Z", "timezone": "Asia/Tokyo"},
        {"id": "jp_shunto_2027", "title": "春闘集中回答日", "datetime_utc": "2027-03-10T03:00:00Z", "timezone": "Asia/Tokyo"},
    ]
    out = {e["id"]: e for e in fm.roll_annual(seed, [2026, 2027])}
    assert set(out) == {"us_earnings_2027-04", "jp_tax_reform_2027"}      # ある年（春闘2027）には触らない
    assert out["us_earnings_2027-04"]["is_estimated"] and out["us_earnings_2027-04"]["result"] is None
    assert out["jp_tax_reform_2027"]["title"].startswith("令和10年度")
    assert fm.roll_annual(seed + list(out.values()), [2026, 2027]) == []  # 翌日の回で増えない


def test_gap_check_catches_missing_year():
    """公開JSONに来年の日銀会合が1件も無い状態を拾う（以前は緑のまま素通りした）"""
    ev = [{"id": f"{p}x", "datetime_utc": "2028-01-01T00:00:00Z"} for p in crr.RUNWAY_DAYS]
    assert crr.find_gaps(ev, D("2026-12-29")) == []
    ev = [e for e in ev if not e["id"].startswith("jp_boj_")]
    assert "1件も無い" in crr.find_gaps(ev, D("2026-12-29"))[0]
    ev.append({"id": "jp_boj_2026-12-18", "datetime_utc": "2026-12-18T03:00:00Z"})
    assert "日銀会合" in crr.find_gaps(ev, D("2026-12-29"))[0]


def test_trading_hours_change_is_reported():
    jpx = (FIX / "jpx_hours_2026-12-29.html").read_text(encoding="utf-8")
    ny = "Core Trading Session: 9:30 a.m. to 4:00 p.m. ET"
    assert um.hours_problems(jpx, ny) == []
    assert "東証" in um.hours_problems(jpx.replace("15:30", "16:00"), ny)[0]
