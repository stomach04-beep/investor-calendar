"""
取引所の休場日を「規則」で計算する部品（通信なし・純粋関数）。

使い道は2つ:
  1. update_market_holidays.py が、公式の一覧とこの規則を突き合わせる。
     スマホの3アプリ（投資家カレンダー・バーゲン指標チェッカー・先回りレーダー）は同じ規則を
     コードの中に持っているので、ここでズレたら「アプリの作り直しが要る」という合図になる
  2. fetch_earnings.py が、米国株の決算日を休場日に置かないために使う

返すのは「平日なのに休場の日」だけ（土日は呼び出し側で判定する）。
VBAで言うと、祝日表シートを持たずに WORKDAY 用の休日リストをその場で作る関数。
"""
from __future__ import annotations

from datetime import date, timedelta


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """その月の第n○曜日（weekday: 月=0）"""
    d1 = date(year, month, 1)
    return d1 + timedelta(days=(weekday - d1.weekday()) % 7 + (n - 1) * 7)


# ----------------------------------------------------------------------
# 日本（東証）
# ----------------------------------------------------------------------
def _jp_base_holidays(year: int) -> set[date]:
    """祝日法の祝日そのもの（振替休日・国民の休日は含まない）。2022年以降の規則"""
    leap = (year - 1980) // 4
    vernal = int(20.8431 + 0.242194 * (year - 1980) - leap)     # 春分の日（1980〜2099年の近似式）
    autumnal = int(23.2488 + 0.242194 * (year - 1980) - leap)   # 秋分の日（同上）
    return {
        date(year, 1, 1), _nth_weekday(year, 1, 0, 2),          # 元日・成人の日
        date(year, 2, 11), date(year, 2, 23),                   # 建国記念の日・天皇誕生日
        date(year, 3, vernal), date(year, 4, 29),               # 春分の日・昭和の日
        date(year, 5, 3), date(year, 5, 4), date(year, 5, 5),   # 憲法記念日・みどりの日・こどもの日
        _nth_weekday(year, 7, 0, 3), date(year, 8, 11),         # 海の日・山の日
        _nth_weekday(year, 9, 0, 3), date(year, 9, autumnal),   # 敬老の日・秋分の日
        _nth_weekday(year, 10, 0, 2),                           # スポーツの日
        date(year, 11, 3), date(year, 11, 23),                  # 文化の日・勤労感謝の日
    }


def jp_year_end(year: int) -> set[date]:
    """東証の年末年始休業（祝日の一覧には載らない）"""
    return {date(year, 1, 1), date(year, 1, 2), date(year, 1, 3), date(year, 12, 31)}


def jp_rule_closed(year: int) -> set[date]:
    """東証が休む平日（祝日・振替休日・国民の休日・年末年始）"""
    base = _jp_base_holidays(year)
    out = set(base)
    for d in base:
        if d.weekday() == 6:                      # 日曜の祝日 → 次の「祝日でない日」が振替休日
            sub = d + timedelta(days=1)
            while sub in base:
                sub += timedelta(days=1)
            out.add(sub)
        if d + timedelta(days=2) in base:         # 祝日に挟まれた日 → 国民の休日
            out.add(d + timedelta(days=1))
    return {d for d in out | jp_year_end(year) if d.weekday() < 5}


# ----------------------------------------------------------------------
# 米国（NYSE / Nasdaq）
# ----------------------------------------------------------------------
def _easter(year: int) -> date:
    """復活祭（グレゴリオ暦の計算式）"""
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    g = (b - (b + 8) // 25 + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


def us_rule_closed(year: int) -> set[date]:
    """米国の取引所が休む平日。統計の公表日に使う連邦の祝日（us_federal_holidays）とは2点違う。

    - 聖金曜日は連邦の祝日ではないが、取引所は休む
    - 元日が土曜の年、連邦は前日の金曜（12/31）を休むが、取引所は休まない（NYSE の公式ページの注記）
    """
    def observed(d: date) -> date:
        return d + timedelta(days={5: -1, 6: 1}.get(d.weekday(), 0))   # 土曜→金曜、日曜→月曜

    memorial = date(year, 5, 31)
    memorial -= timedelta(days=memorial.weekday())                     # 5月の最終月曜
    out = {
        _nth_weekday(year, 1, 0, 3), _nth_weekday(year, 2, 0, 3),      # キング牧師の日・大統領の日
        _easter(year) - timedelta(days=2), memorial,                   # 聖金曜日・戦没者追悼の日
        observed(date(year, 6, 19)), observed(date(year, 7, 4)),       # ジューンティーンス・独立記念日
        _nth_weekday(year, 9, 0, 1), _nth_weekday(year, 11, 3, 4),     # 労働者の日・感謝祭
        observed(date(year, 12, 25)),                                  # クリスマス
    }
    if date(year, 1, 1).weekday() != 5:
        out.add(observed(date(year, 1, 1)))
    return out


def is_us_market_open(d: date) -> bool:
    """米国の取引所が開いている日か"""
    return d.weekday() < 5 and d not in us_rule_closed(d.year)


def us_early_closes(year: int) -> set[date]:
    """13:00 で引ける日: 感謝祭の翌日・独立記念日の前日（7/3）・クリスマスイブ（いずれも開いている日だけ）。
    7/3 は、独立記念日当日が平日（火〜金）の年だけ短縮になる"""
    out = {_nth_weekday(year, 11, 3, 4) + timedelta(days=1), date(year, 12, 24)}
    if date(year, 7, 4).weekday() in (1, 2, 3, 4):
        out.add(date(year, 7, 3))
    return {d for d in out if is_us_market_open(d)}
