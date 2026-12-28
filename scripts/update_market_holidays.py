"""
東証の休場日表 data/jp_market_holidays.json を、公式の一覧から月1回作り直す（AI の呼び出しなし・費用0）。

データ源（どちらも鍵なしで読める公式）:
  - 内閣府「国民の祝日」CSV   … 祝日。翌年分は例年2月ごろに載る
  - 日本取引所グループの休業日一覧 … 東証が実際に休む日（年末年始を含む）
  - NYSE の休場日一覧          … 米国側の規則が今も合っているかの確認だけに使う
  - 東証・NYSE の取引時間      … アプリに書いてある時間から変わっていないかの確認だけに使う

毎日の sync から呼ばれるが、その月に成功していれば何もしない（月1回だけの cron は、
一度飛ぶと1か月の穴になるため。失敗した月は翌日にまた試す）。

上書きしない条件（祝日の誤りは静かに広がるので、怪しければ今の表を使い続けて警告する）:
  - 形式が違う・件数がおかしい・今年の分が無い
  - 内閣府の祝日なのに取引所の一覧に無い日がある（どちらかが更新前）
  - 今の表より収録が短くなる

使い方: python scripts/update_market_holidays.py [--force]
"""
from __future__ import annotations

import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DATA_DIR, log, record_fetch_warning  # noqa: E402
from market_holiday_rules import jp_rule_closed, jp_year_end, us_rule_closed  # noqa: E402

OUT_PATH = DATA_DIR / "jp_market_holidays.json"
CAO_URL = "https://www8.cao.go.jp/chosei/shukujitsu/syukujitsu.csv"
JPX_URL = "https://www.jpx.co.jp/corporate/about-jpx/calendar/index.html"
NYSE_URL = "https://www.nyse.com/markets/hours-calendars"
JPX_HOURS_URL = "https://www.jpx.co.jp/equities/trading/domestic/01.html"

JST = timezone(timedelta(hours=9))
YEAR_COUNT = range(10, 31)     # 1年の祝日・休業日の数として正常な範囲（実データは15〜22）
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MIN_CAO_ROWS = 1000            # 内閣府CSVの最低行数（今は1067。途中で切れたファイルを弾く）
OVERDUE_DAYS = 40              # 確認できない日がこれだけ続いたら知らせる（1〜2日の通信失敗では鳴らさない）
RULE_APPS = "投資家カレンダー・バーゲン指標チェッカー・先回りレーダー"   # 規則をコードに持つアプリ（表示名）


HOURS_APPS = "買い時アラート・MarketThermo・セクター先行シグナル・REIT見取り図・投資家カレンダー・投資家ウォッチ・模擬売買"


class SourceError(Exception):
    """公式の内容が想定と違う（上書きしてはいけない）"""


# ----------------------------------------------------------------------
# 読み取り（通信と分けてあるので、保存した実物で試験できる）
# ----------------------------------------------------------------------
def _check_years(days: set[date], source: str, since: int) -> None:
    counts: dict[int, int] = {}
    for d in days:
        counts[d.year] = counts.get(d.year, 0) + 1
    odd = {y: n for y, n in counts.items() if y >= since and n not in YEAR_COUNT}
    if not days or odd:
        raise SourceError(f"{source}の日数がおかしい（{odd or '0件'}）")


def parse_cao(raw: bytes) -> set[date]:
    """内閣府CSV（シフトJIS）→ 祝日の集合。1行でも読めなければ全部捨てる"""
    lines = [s.strip() for s in raw.decode("cp932", errors="replace").splitlines() if s.strip()]
    if not lines or "祝日" not in lines[0]:
        raise SourceError("内閣府の祝日CSVの形式が違う")
    out = set()
    for line in lines[1:]:
        m = re.fullmatch(r"(\d{4})/(\d{1,2})/(\d{1,2}),.+", line)
        if not m:
            raise SourceError("内閣府の祝日CSVに読めない行がある")
        out.add(date(*map(int, m.groups())))
    if len(out) < MIN_CAO_ROWS:
        raise SourceError(f"内閣府の祝日CSVの件数が少ない（{len(out)}件）")
    _check_years(out, "内閣府の祝日CSV", since=2000)
    return out


def parse_jpx(html: str) -> set[date]:
    """取引所の休業日一覧 → 休業日の集合（土日に重なる日も含む）。
    ページには更新日など無関係な日付もあるので、表の1列目だけを読む"""
    out = set()
    for row in BeautifulSoup(html, "html.parser").select("table tr"):
        cell = row.find("td")
        m = re.match(r"(\d{4})/(\d{2})/(\d{2})（", cell.get_text(strip=True)) if cell else None
        if m:
            out.add(date(*map(int, m.groups())))
    _check_years(out, "取引所の休業日一覧", since=0)
    return out


def parse_nyse(html: str) -> tuple[dict[int, set[date]], set[date]]:
    """NYSE の休場日の表 → ({年: 休場日の集合}, 曜日と日付が合わない欄の日付)。
    見出し行が年、2列目以降が「Friday, March 26 3」の形（末尾の数字は注の番号）。
    曜日が合わない欄は公式側の誤植（2026-12-29 時点で 2028・2029年の独立記念日が July 5 になっている）"""
    for table in BeautifulSoup(html, "html.parser").find_all("table"):
        rows = [[c.get_text(" ", strip=True) for c in r.find_all(["th", "td"])] for r in table.find_all("tr")]
        if not rows or not rows[0] or not rows[0][0].startswith("Holiday"):
            continue
        years = [int(y) for y in rows[0][1:]]
        out: dict[int, set[date]] = {y: set() for y in years}
        doubtful: set[date] = set()
        for row in rows[1:]:
            for y, text in zip(years, row[1:]):
                m = re.match(r"([A-Z][a-z]+day), ([A-Z][a-z]+ \d{1,2})", text)
                if m:
                    d = datetime.strptime(f"{m.group(2)} {y}", "%B %d %Y").date()
                    (out[y] if WEEKDAYS[d.weekday()] == m.group(1) else doubtful).add(d)
                elif not text.startswith(("—", "–", "-")):   # 「—」はその年は休場なし
                    raise SourceError("NYSE の休場日の表に読めない欄がある")
        if out and all(len(v) >= 8 for v in out.values()):
            return out, doubtful
    raise SourceError("NYSE の休場日の表が見つからない")


# ----------------------------------------------------------------------
# 組み立てと検査
# ----------------------------------------------------------------------
def build(cao: set[date], jpx: set[date], current: dict, today: date) -> tuple[dict, list[str]]:
    """新しい表と、知らせるべきことの一覧を返す。上書きしてはいけないときは SourceError"""
    years = sorted({d.year for d in jpx} & {d.year for d in cao})
    if today.year not in years:
        raise SourceError(f"{today.year}年の休業日がそろっていない")
    until = date(years[-1], 12, 31)
    if current.get("coverage_until", "") > until.isoformat():
        raise SourceError(f"今の表より収録が短い（{until} まで）")

    notes = []
    official = {d for d in jpx if d.year in years and d.weekday() < 5}
    expected = {d for d in cao if d.year in years} | set().union(*(jp_year_end(y) for y in years))
    expected = {d for d in expected if d.weekday() < 5}
    lacking = sorted(expected - official)
    if lacking:
        raise SourceError("内閣府の祝日が取引所の休業日一覧に無い（" + "・".join(map(str, lacking)) + "）")
    extra = sorted(official - expected)
    if extra:   # 取引所だけの臨時休業。取引所が正なので採用し、念のため知らせる
        notes.append("祝日以外の東証の休業日を取り込んだ（" + "・".join(map(str, extra)) + "）")

    diff = sorted(official ^ set().union(*(jp_rule_closed(y) for y in years)))
    if diff:
        notes.append(f"アプリの中の祝日の計算が公式と違う（{'・'.join(map(str, diff))}）。"
                     f"作り直しが要る: {RULE_APPS}")

    # 取引所のページから消えた過去の年は、今の表の分を残す（過去の決算日の判定に使う）
    old = {d for d in map(date.fromisoformat, current.get("closed", [])) if d.year < years[0]}
    return {
        "generated_at": today.isoformat(),
        "last_checked": today.isoformat(),
        "source": "日本取引所グループの休業日一覧と内閣府の祝日CSV（scripts/update_market_holidays.py が月1回作る）",
        "note": "平日なのに東証が休場の日（祝日・年末年始）だけを列挙。土日はコード側で判定する。",
        "coverage_until": until.isoformat(),
        "closed": [d.isoformat() for d in sorted(old | official)],
    }, notes


def us_rule_diff(nyse: dict[int, set[date]], doubtful: set[date]) -> list[date]:
    """NYSE の公式と規則の食い違い（無ければ空）。誤植の欄の前後1日は比べない"""
    diff = set().union(*(days ^ us_rule_closed(y) for y, days in nyse.items()))
    return sorted(d for d in diff if all(abs((d - x).days) > 1 for x in doubtful))


def hours_problems(jpx_html: str, nyse_html: str) -> list[str]:
    """公式の取引時間が、アプリに書いてある時間（東証 9:00-11:30・12:30-15:30、米国 9:30-16:00）のままか"""
    def text(html: str) -> str:
        return re.sub(r"\s+", " ", BeautifulSoup(html, "html.parser").get_text(" ", strip=True))
    out = []
    if not all(h in text(jpx_html) for h in ("9:00-11:30", "12:30-15:30")):
        out.append("東証")
    if "Core Trading Session: 9:30 a.m. to 4:00 p.m. ET" not in text(nyse_html):
        out.append("米国")
    return [f"{m}の取引時間の公式の書き方が変わった。時間の変更ならアプリを直す: {HOURS_APPS}" for m in out]


def is_due(current: dict, today: date) -> bool:
    """今月まだ確認に成功していないか"""
    return str(current.get("last_checked", ""))[:7] != today.isoformat()[:7]


# ----------------------------------------------------------------------
# 実行
# ----------------------------------------------------------------------
def fetch(url: str) -> bytes:
    r = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0 (compatible; investor-calendar-bot/1.0)"})
    r.raise_for_status()
    return r.content


def main() -> int:
    today = datetime.now(JST).date()
    try:
        current = json.loads(OUT_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        current = {}
    if "--force" not in sys.argv and not is_due(current, today):
        log(f"休場日表: 今月は確認済み（{current['last_checked']}・{current.get('coverage_until')} まで）")
        return 0

    def warn(msg: str) -> None:
        log(f"  休場日表: {msg}")
        record_fetch_warning("update_market_holidays", msg)

    try:
        new, notes = build(parse_cao(fetch(CAO_URL)), parse_jpx(fetch(JPX_URL).decode("utf-8", "replace")),
                           current, today)
    except SourceError as e:
        warn(f"東証の休場日表を更新しなかった。{e}")
        return 1
    except requests.RequestException as e:
        # 通信の失敗は翌日にまた試す。長く続いたときだけ知らせる
        last = current.get("last_checked") or current.get("generated_at") or "2000-01-01"
        days = (today - date.fromisoformat(last)).days
        log(f"  休場日表: 公式に接続できない（{type(e).__name__}）。最後の確認から{days}日")
        if days > OVERDUE_DAYS:
            record_fetch_warning("update_market_holidays", f"東証の休場日表を{days}日確認できていない（公式に接続できない）")
        return 1

    # 米国は表を配っていないので、規則が今も合っているかだけを見る（読めなくても日本側の更新は止めない）
    try:
        nyse_html = fetch(NYSE_URL).decode("utf-8", "replace")
        notes += hours_problems(fetch(JPX_HOURS_URL).decode("utf-8", "replace"), nyse_html)
        diff = us_rule_diff(*parse_nyse(nyse_html))
        if diff:
            notes.append(f"米国の休場日の計算が公式と違う（{'・'.join(map(str, diff))}）。"
                         "scripts/market_holiday_rules.py と投資家カレンダーのアプリを直す")
        else:
            log("  休場日表: 米国の規則は NYSE の公式と一致")
    except (SourceError, requests.RequestException, ValueError) as e:
        notes.append(f"NYSE の休場日・取引時間を確認できなかった（{e if isinstance(e, SourceError) else type(e).__name__}）")

    if new["closed"] == current.get("closed") and new["coverage_until"] == current.get("coverage_until"):
        new["generated_at"] = current.get("generated_at", new["generated_at"])   # 中身が同じなら作成日は変えない
    OUT_PATH.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    log(f"休場日表: {len(new['closed'])}件・{new['coverage_until']} まで（確認日 {today}）")
    for n in notes:
        warn(n)
    return 0


if __name__ == "__main__":
    sys.exit(main())
