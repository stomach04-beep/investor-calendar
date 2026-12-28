"""
tmp/build_events_out.json + tmp/fetch_*_out.json をマージして Notion DB に upsert する。

仕様:
- ID（rich_text）をユニークキーに upsert
- 既存ページの `推定日(is_estimated)=false` の行は触らない（人が手動で確定値に補正した行を保護）
  ※例外: 決算イベント(hold_earnings_*/watch_earnings_*)のみ「incomingも確定(JPX公式)」
    「既存の発表日時が過去」の場合は更新を許す（allow_confirmed_earnings_update 参照）
  ※例外: incoming に official_live=True（その日に公式の日程表から読めた値）が付いていれば
    確定行でも更新する（allow_confirmed_update 参照。2026-10-30〜）
- fetch_* の出力は build_events の同 id を上書き（公式サイトの確定値を優先）
- 新規 ID は create_pages

実行:
    set NOTION_TOKEN=secret_xxxxx
    set NOTION_DB_ID=7aaf88b59b714c628e1114391f4636f3
    python scripts/notion_upsert.py
    python scripts/notion_upsert.py --dry-run    # 件数だけ表示
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    CATEGORY_TO_NOTION,
    COUNTRY_TO_NOTION,
    IMPORTANCE_TO_SELECT,
    NotionClient,
    get_notion_db_id,
    load_tmp,
    log,
    prop_checkbox,
    prop_date_with_time,
    prop_rich_text,
    prop_select,
    prop_title,
    prop_url,
    read_checkbox,
    read_date_start,
    read_rich_text,
)

# 決算イベントの ID プレフィックス（銘柄ごとに固定 id を使い回すイベント）
EARNINGS_ID_PREFIXES = ("hold_earnings_", "watch_earnings_")


def allow_confirmed_earnings_update(ev: dict, existing_page: dict, name_map: dict,
                                    now_utc: datetime | None = None) -> bool:
    """確定行(is_estimated=false)の既存ページを例外的に更新してよいか判定する。

    対象は決算イベント（hold_earnings_*/watch_earnings_*）のみ。決算 id は
    銘柄ごとに固定で使い回すため、確定のまま完全凍結すると決算通過後も
    過去日付のまま二度と次の四半期へ進まなくなる（ゾンビ化）。それを防ぐ:
      (1) incoming も確定（JPX公式）→ 公式の日程変更・再確定に追従してよい
      (2) 既存の発表日時がすでに過去 → 決算は終わったので次四半期の推定日へ進めてよい
    上記以外（未来の確定行に推定値が来た）は従来どおり保護する。
    非決算イベントはこの関数を通らず、無条件で保護（従来仕様のまま）。
    """
    if not str(ev.get("id", "")).startswith(EARNINGS_ID_PREFIXES):
        return False
    # (1) 公式(false)→公式(false): JPXの日程変更に追従
    if not ev.get("is_estimated", True):
        return True
    # (2) 既存イベントの発表日時が過去なら、次四半期の推定日への前進を許す
    dt_str = read_date_start(existing_page.get("properties", {}).get(name_map["datetime"], {}))
    if not dt_str:
        return False
    try:
        dt = datetime.fromisoformat(dt_str)
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt < (now_utc or datetime.now(timezone.utc))


def allow_confirmed_update(ev: dict, existing_page: dict, name_map: dict,
                           now_utc: datetime | None = None) -> bool:
    """確定行(is_estimated=false)の既存ページを更新してよいか。

    official_live=True（その日に公式の日程表から読めた値）なら更新する。
    人が Notion で直した値より、今日の公式発表を正とする。
    """
    if ev.get("official_live"):
        return True
    return allow_confirmed_earnings_update(ev, existing_page, name_map, now_utc)


# 日付履歴に残す最大件数（rich_text は 2000 文字上限。1件 ≈ 40 文字）
DATE_LOG_MAX_ENTRIES = 30


def append_date_log(existing_log: str, ev: dict, today: date | None = None) -> str | None:
    """決算イベントの「日付履歴」に今日の採用日と出どころを追記した全文を返す。

    形式: 「2026-09-23:2026-10-29|Nasdaq見込み」を「 / 」で連結。
    直前の記録と日付も出どころも同じなら追記しない（None を返す＝プロパティを触らない）。
    目的: 何日前にどのソースがどの日付を出していたかを残し、決算通過後に
    実際の発表日（EDGAR 8-K / J-Quants 開示実績）と突き合わせて
    「どのソースがどれだけ当たるか」を数えられるようにする（公開JSONには出ない）。
    """
    if not str(ev.get("id", "")).startswith(EARNINGS_ID_PREFIXES):
        return None
    local = str(ev.get("datetime_local") or "")[:10]
    src = str(ev.get("date_source") or "不明")
    if not local:
        return None
    entries = [e.strip() for e in (existing_log or "").split(" / ") if e.strip()]
    if entries:
        last = entries[-1].split(":", 1)[-1]
        if last == f"{local}|{src}":
            return None
    today = today or datetime.now(timezone.utc).date()
    entries.append(f"{today.isoformat()}:{local}|{src}")
    entries = entries[-DATE_LOG_MAX_ENTRIES:]
    return " / ".join(entries)


def find_id_property_name(client: NotionClient, db_id: str) -> tuple[dict, str]:
    """
    DBスキーマを取得して、ID 用プロパティの実名を特定する。

    Notion API では "ID" がそのまま使える DB と、MCP 経由で作成時に "userDefined:ID" になっている DB がある。
    両方をハンドルするため、UI 表示が "ID" のプロパティを探す。
    """
    url = f"https://api.notion.com/v1/databases/{db_id}"
    data = client._request("GET", url, None)
    props: dict[str, Any] = data.get("properties", {})
    # 1) ちょうど "ID" という名前があれば最優先
    if "ID" in props:
        return props, "ID"
    # 2) "userDefined:ID" 等を含む候補
    for name in props:
        if name.lower() == "id" or name.endswith(":ID") or name.endswith(":id"):
            return props, name
    raise RuntimeError(f"Notion DB スキーマに ID 用プロパティが見つかりません。実在プロパティ: {list(props.keys())}")


def find_property_by_type(props: dict, jp_name: str, expected_type: str) -> str:
    """日本語名のプロパティを取得（型一致を確認）。"""
    if jp_name in props and props[jp_name].get("type") == expected_type:
        return jp_name
    # 大文字小文字や前後空白の揺れに耐える
    for name, meta in props.items():
        if name.strip() == jp_name and meta.get("type") == expected_type:
            return name
    raise RuntimeError(f"プロパティ '{jp_name}' (type={expected_type}) が見つかりません")


def _optional_property(props: dict, jp_name: str, expected_type: str) -> str | None:
    """あれば名前、無ければ None（必須でないプロパティ用）。"""
    try:
        return find_property_by_type(props, jp_name, expected_type)
    except RuntimeError:
        log(f"  プロパティ '{jp_name}' なし → この項目は書かない")
        return None


def build_properties_for_event(event: dict, name_map: dict[str, str]) -> dict:
    """1イベントを Notion プロパティ dict に変換。"""
    category_notion = CATEGORY_TO_NOTION.get(event.get("category"), None)
    country_notion = COUNTRY_TO_NOTION.get(event.get("country"), None)
    importance_select = IMPORTANCE_TO_SELECT.get(int(event.get("importance", 0)), None)
    title = event.get("title") or ""
    event_id = event.get("id") or ""
    datetime_local = event.get("datetime_local")
    timezone_str = event.get("timezone")
    description = event.get("description") or ""
    source_url = event.get("source_url")
    is_estimated = bool(event.get("is_estimated", False))

    return {
        name_map["title"]: prop_title(title),
        name_map["id"]: prop_rich_text(event_id),
        name_map["datetime"]: prop_date_with_time(datetime_local, timezone_str),
        name_map["country"]: prop_select(country_notion),
        name_map["category"]: prop_select(category_notion),
        name_map["importance"]: prop_select(importance_select),
        name_map["is_estimated"]: prop_checkbox(is_estimated),
        name_map["local_time"]: prop_rich_text(datetime_local or ""),
        name_map["timezone"]: prop_rich_text(timezone_str or ""),
        name_map["description"]: prop_rich_text(description),
        name_map["source_url"]: prop_url(source_url),
    }


def collect_events() -> list[dict]:
    """build_events + fetch_* の出力をマージ。後勝ち（fetch_* が build_events を上書き）。"""
    by_id: dict[str, dict] = {}
    try:
        base = load_tmp("build_events_out")
        for ev in base.get("events", []):
            by_id[ev["id"]] = ev
        log(f"  build_events_out: {len(base.get('events', []))} 件取り込み")
    except FileNotFoundError:
        log("  build_events_out.json が見つかりません。build_events.py を先に実行してください")
        return []

    for tmp_name in ("fetch_fomc_out", "fetch_beige_out", "fetch_fomc_minutes_out", "fetch_boj_out", "fetch_schedules_out", "fetch_jp_schedules_out", "fetch_market_days_out", "fetch_earnings_out", "fetch_anomalies_out", "fetch_eia_out", "fetch_nintendo_direct_out"):
        try:
            data = load_tmp(tmp_name)
            count = 0
            for ev in data.get("events", []):
                by_id[ev["id"]] = ev
                count += 1
            log(f"  {tmp_name}: {count} 件で上書き")
        except FileNotFoundError:
            log(f"  {tmp_name}.json なし（スキップ）")
    return sorted(by_id.values(), key=lambda e: e["datetime_utc"])


def main() -> int:
    parser = argparse.ArgumentParser(description="Notion DB に events を upsert")
    parser.add_argument("--dry-run", action="store_true", help="API を叩かず件数のみ表示")
    args = parser.parse_args()

    events = collect_events()
    if not events:
        log("upsert 対象がありません")
        return 1

    db_id = get_notion_db_id()
    client = NotionClient()
    schema_props, id_prop_name = find_id_property_name(client, db_id)
    log(f"  ID プロパティ名: '{id_prop_name}'")

    # 必要なプロパティ名を全部解決
    name_map = {
        "id": id_prop_name,
        "title": find_property_by_type(schema_props, "イベント名", "title"),
        "datetime": find_property_by_type(schema_props, "発表日時", "date"),
        "country": find_property_by_type(schema_props, "国", "select"),
        "category": find_property_by_type(schema_props, "カテゴリ", "select"),
        "importance": find_property_by_type(schema_props, "重要度", "select"),
        "is_estimated": find_property_by_type(schema_props, "推定日", "checkbox"),
        "local_time": find_property_by_type(schema_props, "現地時刻", "rich_text"),
        "timezone": find_property_by_type(schema_props, "タイムゾーン", "rich_text"),
        "description": find_property_by_type(schema_props, "説明", "rich_text"),
        # 決算イベント専用: 採用した日付と出どころの履歴（後から出所別の的中率を採点する）。
        # 無いDB（別環境・古いスキーマ）では None にして黙って通す
        "date_log": _optional_property(schema_props, "日付履歴", "rich_text"),
        "source_url": find_property_by_type(schema_props, "ソースURL", "url"),
    }

    # 既存ページを ID で索引
    existing = client.query_database(db_id)
    existing_by_id: dict[str, dict] = {}
    for page in existing:
        props = page.get("properties", {})
        id_val = read_rich_text(props.get(id_prop_name, {}))
        if id_val:
            existing_by_id[id_val] = page
    log(f"  既存ページ {len(existing_by_id)} 件")

    # upsert ループ
    created = 0
    updated = 0
    protected = 0
    skipped = 0

    for ev in events:
        ev_id = ev["id"]
        existing_page = existing_by_id.get(ev_id)
        target_props = build_properties_for_event(ev, name_map)

        if existing_page:
            # 決算イベントは「日付履歴」に今日の採用日と出どころを追記する
            # （日付か出どころが変わったときだけ。プロパティが無いDBでは何もしない）
            if name_map.get("date_log") and name_map["date_log"] in existing_page.get("properties", {}):
                old_log = read_rich_text(existing_page["properties"].get(name_map["date_log"], {}))
                new_log = append_date_log(old_log, ev)
                if new_log is not None:
                    target_props[name_map["date_log"]] = prop_rich_text(new_log)
            # 既存ページが確定値(is_estimated=false)なら、incoming の種別を問わず保護して触らない。
            # 提案書の受け入れ条件「翌朝の自動実行後も is_estimated=false 行が上書きされない」に対応。
            # 運用イメージ:
            #   - 既存=推定(true) → fetch_schedules(公式 false) や build_events(false) で上書きして確定させる
            #   - 既存=確定(false) → 手動確定・公式確定のどちらも以後は自動更新しない（公式日程は発表後ほぼ不変なので安全）
            # ※ 公式日程が後日変わった等で再確定したい場合は、Notion 側で当該行の「推定日」を一旦 true に戻す。
            existing_is_estimated = read_checkbox(
                existing_page.get("properties", {}).get(name_map["is_estimated"], {})
            )
            if not existing_is_estimated:
                # 例外1: その日に公式から取れた値（official_live）は確定行でも上書きする。
                #   ルール計算を「確定」と名乗った行（全国CPI）や手入力の誤り（日本GDP・短観）が
                #   保護で凍結され、公式が取れても直らなかったため（2026-10-30）。
                # 例外2: 決算イベント（JPX公式の追従・決算通過後の前進）。
                # それ以外（真値表・ルール計算・手入力）は従来どおり保護＝人の手直しを守る。
                if not allow_confirmed_update(ev, existing_page, name_map):
                    protected += 1
                    continue

            if args.dry_run:
                updated += 1
            else:
                try:
                    client.update_page(existing_page["id"], target_props)
                    updated += 1
                except Exception as e:
                    log(f"  update 失敗 {ev_id}: {type(e).__name__}: {e}")
                    skipped += 1
        else:
            if name_map.get("date_log"):
                first_log = append_date_log("", ev)
                if first_log is not None:
                    target_props[name_map["date_log"]] = prop_rich_text(first_log)
            if args.dry_run:
                created += 1
            else:
                try:
                    client.create_page(db_id, target_props)
                    created += 1
                except Exception as e:
                    log(f"  create 失敗 {ev_id}: {type(e).__name__}: {e}")
                    skipped += 1

    mode = "dry-run" if args.dry_run else "実行"
    log(f"upsert 完了 ({mode}): create={created}, update={updated}, protected={protected}, skipped={skipped}")
    log(f"完了時刻: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
