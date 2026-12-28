"""
東証の休場日表の自動更新（update_market_holidays）と休場日の規則の試験。通信なし（2026-12-29 に保存した公式の実物を使う）。
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_earnings as fe  # noqa: E402
import update_market_holidays as um  # noqa: E402
from market_holiday_rules import jp_rule_closed, us_rule_closed  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
CAO_RAW = (FIX / "cao_syukujitsu_2026-12-29.csv").read_bytes()
JPX_HTML = (FIX / "jpx_calendar_2026-12-29.html").read_text(encoding="utf-8")
NYSE_HTML = (FIX / "nyse_hours_2026-12-29.html").read_text(encoding="utf-8")
TODAY = date(2026, 12, 29)
D = date.fromisoformat


@pytest.fixture()
def official():
    return um.parse_cao(CAO_RAW), um.parse_jpx(JPX_HTML)


def test_build_from_real_pages(official):
    new, notes = um.build(*official, {}, TODAY)
    assert new["coverage_until"] == "2027-12-31" and notes == []
    assert {"2026-09-22", "2027-03-22", "2027-09-23", "2027-12-31"} <= set(new["closed"])
    assert "2026-02-06" not in new["closed"]           # ページの更新日を休業日と読まない
    assert all(D(d).weekday() < 5 for d in new["closed"])


def test_rules_match_official(official):
    """アプリに入っている規則と公式が、祝日法が今の形になった2022年から一致する"""
    for y in range(2022, 2028):
        cao = {d for d in official[0] if d.year == y and d.weekday() < 5}
        assert cao <= jp_rule_closed(y)
        assert all((d.month, d.day) in {(12, 31), (1, 2), (1, 3)} for d in jp_rule_closed(y) - cao)


def test_us_rules_match_nyse():
    days, doubtful = um.parse_nyse(NYSE_HTML)
    assert doubtful == {D("2028-07-05"), D("2029-07-05")}   # 公式ページの誤植（曜日は7月4日のもの）
    assert um.us_rule_diff(days, doubtful) == []
    moved = {**days, 2027: days[2027] - {D("2027-09-06")}}  # 本当の食い違いは拾う
    assert um.us_rule_diff(moved, doubtful) == [D("2027-09-06")]


def test_us_market_differs_from_federal():
    assert D("2027-03-26") in us_rule_closed(2027)     # 聖金曜日は取引所が休む
    closed = fe.closed_days("米国", (2027, 2028))
    assert D("2027-03-26") in closed and D("2027-12-31") not in closed   # 元日が土曜でも前日は開く


def test_moved_holiday_is_adopted_and_reported(official):
    """特別法で祝日が動いた年は、公式を採用しつつアプリの作り直しを知らせる"""
    cao, jpx = official
    move = lambda s: (s - {D("2027-07-19")}) | {D("2027-07-22")}  # noqa: E731
    new, notes = um.build(move(cao), move(jpx), {}, TODAY)
    assert "2027-07-22" in new["closed"] and "2027-07-19" not in new["closed"]
    assert len(notes) == 1 and "先回りレーダー" in notes[0]


def test_rejects_suspicious_sources(official):
    cao, jpx = official
    with pytest.raises(um.SourceError):                # 片方だけ更新された
        um.build(cao | {D("2027-06-09")}, jpx, {}, TODAY)
    with pytest.raises(um.SourceError):                # 今の表より短い
        um.build(cao, jpx, {"coverage_until": "2028-12-31"}, TODAY)
    with pytest.raises(um.SourceError):                # 今年の分が無い
        um.build(cao, jpx, {}, date(2028, 1, 5))
    for raw in (b"", "<html>工事中</html>".encode("cp932"), CAO_RAW[:9000], CAO_RAW + b"xxx\r\n"):
        with pytest.raises(um.SourceError):
            um.parse_cao(raw)
    for parse in (um.parse_jpx, um.parse_nyse):
        with pytest.raises(um.SourceError):
            parse("<html><table><tr><td>工事中</td></tr></table></html>")


def test_keeps_past_years(official):
    new, _ = um.build(*official, {"closed": ["2025-12-31"], "coverage_until": "2026-12-31"}, TODAY)
    assert new["closed"][0] == "2025-12-31"


def _run(monkeypatch, tmp_path, current, fetch):
    """main を本物の順番で動かす。戻り値: (終了コード, 保存された表, 警告)"""
    out, warns = tmp_path / "h.json", []
    out.write_text(json.dumps(current), encoding="utf-8")
    monkeypatch.setattr(um, "OUT_PATH", out)
    monkeypatch.setattr(um, "fetch", fetch)
    monkeypatch.setattr(um, "record_fetch_warning", lambda s, m: warns.append(m))
    monkeypatch.setattr(sys, "argv", ["x"])
    return um.main(), json.loads(out.read_text(encoding="utf-8")), warns


def _pages(url):
    return {um.CAO_URL: CAO_RAW, um.JPX_URL: JPX_HTML.encode(), um.NYSE_URL: NYSE_HTML.encode() + b"Core Trading Session: 9:30 a.m. to 4:00 p.m. ET",
            um.JPX_HOURS_URL: (FIX / "jpx_hours_2026-12-29.html").read_bytes()}[url]


def _down(url):
    raise requests.ConnectionError("x")


def test_main_updates_then_skips_same_month(monkeypatch, tmp_path):
    rc, saved, warns = _run(monkeypatch, tmp_path, {"last_checked": "2000-01-01"}, _pages)
    assert rc == 0 and warns == [] and saved["coverage_until"] >= "2027-12-31"
    rc, again, _ = _run(monkeypatch, tmp_path, saved, _down)    # 同じ月は取りに行かない
    assert rc == 0 and again == saved


def test_main_keeps_table_when_offline(monkeypatch, tmp_path):
    old = {"last_checked": "2000-01-01", "closed": ["2026-01-01"], "coverage_until": "2026-12-31"}
    rc, saved, warns = _run(monkeypatch, tmp_path, old, _down)
    assert rc == 1 and saved == old and len(warns) == 1         # 長く確認できていないので知らせる
