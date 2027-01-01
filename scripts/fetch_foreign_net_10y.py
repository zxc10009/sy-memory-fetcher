"""抓取台股近 10 年三大法人籌碼與大盤融資指標並輸出為靜態 JSON。

輸出欄位：
- foreignNetBillion：外資每日買賣超（億元，Foreign_Investor + Foreign_Dealer_Self）
- trustNetBillion：投信每日買賣超（億元，Investment_Trust；無紀錄為 null）
- foreignTxNetOi：外資台指期未平倉淨多空口數（口，整數；無紀錄為 null）
- marginBalanceBillion：上市大盤融資餘額（億元，MarginPurchaseMoney TodayBalance；無紀錄為 null）
- marginChangeBillion：融資單日增減（億元，(TodayBalance - YesBalance) / 1e8；無紀錄為 null）

資料來源：FinMind API v4
- 現貨三大法人：dataset=TaiwanStockTotalInstitutionalInvestors
- 期貨三大法人：dataset=TaiwanFuturesInstitutionalInvestors, data_id=TX
- 大盤融資融券：dataset=TaiwanStockTotalMarginPurchaseShortSale (MarginPurchaseMoney)
- 若環境變數 FINMIND_TOKEN 存在，自動以 Bearer Token 帶入 Authorization header。
- 若目標檔案不存在（或舊版檔案缺漏新欄位），從 10 年前到今日拆成每 2 年一段（共 5 段）依序抓取，段與段間隔 0.5 秒。
- 若目標檔案已存在且欄位齊全，僅抓取「最後一筆日期前推 7 天 ～ 今日」，依 date 覆蓋合併。
- 嚴禁假資料：任何 API / 網路 / 資料格式 / 量級防呆錯誤皆直接拋出例外並印出原因。
"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"
STOCK_DATASET = "TaiwanStockTotalInstitutionalInvestors"
FUTURES_DATASET = "TaiwanFuturesInstitutionalInvestors"
FUTURES_DATA_ID = "TX"
MARGIN_DATASET = "TaiwanStockTotalMarginPurchaseShortSale"
MARGIN_NAME = "MarginPurchaseMoney"
MARGIN_MIN_BILLION = 500.0
MARGIN_MAX_BILLION = 10000.0
DEFAULT_OUTPUT_PATH = Path("data/foreign_net_10y.json")
TW_TZ = timezone(timedelta(hours=8))

TOTAL_YEARS = 10
CHUNK_YEARS = 2
CHUNK_SLEEP_SECONDS = 0.5
INCREMENTAL_LOOKBACK_DAYS = 7
REQUEST_TIMEOUT_SECONDS = 60

FOREIGN_INVESTOR_NAMES = frozenset({"Foreign_Investor", "Foreign_Dealer_Self"})
TRUST_INVESTOR_NAME = "Investment_Trust"
TRACKED_STOCK_NAMES = FOREIGN_INVESTOR_NAMES | {TRUST_INVESTOR_NAME}
FOREIGN_FUTURES_NAME = "外資"

UNITS = {
    "foreignNetBillion": "億元",
    "trustNetBillion": "億元",
    "foreignTxNetOi": "口",
    "marginBalanceBillion": "億元",
    "marginChangeBillion": "億元",
}


def subtract_years(d: date, years: int) -> date:
    """安全扣除指定年數，處理閏年 2/29。"""
    try:
        return d.replace(year=d.year - years)
    except ValueError:
        return d.replace(year=d.year - years, day=28)


def build_backfill_ranges(
    today: date,
    total_years: int = TOTAL_YEARS,
    chunk_years: int = CHUNK_YEARS,
) -> list[tuple[date, date]]:
    """將 [today - total_years, today] 拆成連續不重疊的區間（每段 chunk_years 年）。"""
    ranges: list[tuple[date, date]] = []
    for offset in range(0, total_years, chunk_years):
        chunk_start = subtract_years(today, total_years - offset)
        remaining = total_years - offset - chunk_years
        if remaining <= 0:
            chunk_end = today
        else:
            chunk_end = subtract_years(today, remaining) - timedelta(days=1)
        if chunk_start <= chunk_end:
            ranges.append((chunk_start, chunk_end))
    return ranges


def _to_float(value: Any, field_name: str, row_date: str, row_name: str) -> float:
    """將 API 數值欄位轉為有限浮點數；遇到 None 或空字串視為 0.0，其餘非法值拋出例外。"""
    if value is None or value == "":
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            f"FinMind 欄位型別異常：{row_date} {row_name} {field_name}={value!r}"
        ) from exc
    if not math.isfinite(num):
        raise RuntimeError(
            f"FinMind 欄位非有限數值：{row_date} {row_name} {field_name}={value!r}"
        )
    return num


def _to_int(value: Any, field_name: str, row_date: str, row_name: str) -> int:
    """將 API 整數欄位轉為 int；非法或非有限數值拋出例外。"""
    if isinstance(value, bool):
        raise RuntimeError(
            f"FinMind 欄位型別異常：{row_date} {row_name} {field_name}={value!r}"
        )
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            f"FinMind 欄位型別異常：{row_date} {row_name} {field_name}={value!r}"
        ) from exc
    if not math.isfinite(num):
        raise RuntimeError(
            f"FinMind 欄位非有限數值：{row_date} {row_name} {field_name}={value!r}"
        )
    return int(num)


def _to_billion(net: float, row_date: str, label: str) -> float:
    if not math.isfinite(net):
        raise RuntimeError(f"{label}加總結果非有限數值：{row_date} net={net!r}")
    billion = round(net / 1e8, 2)
    return 0.0 if billion == 0.0 else billion


def aggregate_stock_institutional(
    rows: list[dict[str, Any]],
) -> dict[str, dict[str, float | None]]:
    """依交易日整理外資與投信買賣超（億元）。

    - 先依 (date, name) 去重，避免重複列造成雙重計算。
    - 外資：Foreign_Investor + Foreign_Dealer_Self；缺 Foreign_Dealer_Self 視為 0。
    - 投信：Investment_Trust；若當日無紀錄則為 None（JSON 輸出 null）。
    """
    deduped: dict[tuple[str, str], tuple[float, float]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise RuntimeError(f"FinMind 回傳非預期列格式：{row!r}")
        name = row.get("name")
        if name not in TRACKED_STOCK_NAMES:
            continue
        row_date = row.get("date")
        if not isinstance(row_date, str) or not row_date.strip():
            raise RuntimeError(f"FinMind 回傳缺漏或無效的 date：{row!r}")
        row_date = row_date.strip()

        buy = _to_float(row.get("buy"), "buy", row_date, str(name))
        sell = _to_float(row.get("sell"), "sell", row_date, str(name))
        deduped[(row_date, str(name))] = (buy, sell)

    foreign_totals: dict[str, float] = {}
    trust_totals: dict[str, float] = {}
    for (row_date, name), (buy, sell) in deduped.items():
        diff = buy - sell
        if name in FOREIGN_INVESTOR_NAMES:
            foreign_totals[row_date] = foreign_totals.get(row_date, 0.0) + diff
        elif name == TRUST_INVESTOR_NAME:
            trust_totals[row_date] = diff

    result: dict[str, dict[str, float | None]] = {}
    for d, foreign_net in foreign_totals.items():
        trust_val = (
            _to_billion(trust_totals[d], d, "投信買賣超")
            if d in trust_totals
            else None
        )
        result[d] = {
            "foreignNetBillion": _to_billion(foreign_net, d, "外資買賣超"),
            "trustNetBillion": trust_val,
        }
    return result


def aggregate_foreign_net(rows: list[dict[str, Any]]) -> dict[str, float]:
    """保留既有介面：僅回傳 {date: foreignNetBillion}。"""
    return {
        d: float(vals["foreignNetBillion"])  # type: ignore[arg-type]
        for d, vals in aggregate_stock_institutional(rows).items()
    }


def aggregate_futures_foreign_oi(rows: list[dict[str, Any]]) -> dict[str, int]:
    """依交易日整理外資台指期（TX）未平倉淨多空口數（整數）。

    - 相容讀取 `institutional_investors` 或 `identity_type` 欄位，篩選值為「外資」。
    - 若某列缺少多空未平倉口數欄位，跳過該列（最終輸出維持 null，絕不補 0）。
    - 先依 date 去重（後筆覆蓋前筆）。
    """
    result: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise RuntimeError(f"FinMind 期貨回傳非預期列格式：{row!r}")
        row_data_id = row.get("data_id")
        if row_data_id not in (None, FUTURES_DATA_ID):
            continue
        investor = row.get("institutional_investors")
        if investor is None or investor == "":
            investor = row.get("identity_type")
        if not isinstance(investor, str) or investor.strip() != FOREIGN_FUTURES_NAME:
            continue

        row_date = row.get("date")
        if not isinstance(row_date, str) or not row_date.strip():
            raise RuntimeError(f"FinMind 期貨回傳缺漏或無效的 date：{row!r}")
        row_date = row_date.strip()

        long_oi = row.get("long_open_interest_balance_volume")
        short_oi = row.get("short_open_interest_balance_volume")
        if long_oi is None or long_oi == "" or short_oi is None or short_oi == "":
            continue

        long_val = _to_int(
            long_oi, "long_open_interest_balance_volume", row_date, FOREIGN_FUTURES_NAME
        )
        short_val = _to_int(
            short_oi, "short_open_interest_balance_volume", row_date, FOREIGN_FUTURES_NAME
        )
        result[row_date] = long_val - short_val
    return result


def _to_strict_float(value: Any, field_name: str, row_date: str, row_name: str) -> float:
    """將必填 API 數值欄位轉為有限浮點數；非法或非有限數值拋出例外。"""
    if isinstance(value, bool):
        raise RuntimeError(
            f"FinMind 欄位型別異常：{row_date} {row_name} {field_name}={value!r}"
        )
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            f"FinMind 欄位型別異常：{row_date} {row_name} {field_name}={value!r}"
        ) from exc
    if not math.isfinite(num):
        raise RuntimeError(
            f"FinMind 欄位非有限數值：{row_date} {row_name} {field_name}={value!r}"
        )
    return num


def aggregate_margin_purchase_money(
    rows: list[dict[str, Any]],
) -> dict[str, dict[str, float | None]]:
    """依交易日整理上市大盤融資餘額與融資單日增減（億元）。

    - 只取 name == 'MarginPurchaseMoney' 的紀錄。
    - TodayBalance / YesBalance 除以 1e8 換算為億元，四捨五入至小數第 2 位。
    - 量級防呆：marginBalanceBillion 應落在 500 ~ 10,000 億元，明顯偏離則拋出錯誤並印出原始值。
    """
    result: dict[str, dict[str, float | None]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise RuntimeError(f"FinMind 融資回傳非預期列格式：{row!r}")
        if row.get("name") != MARGIN_NAME:
            continue

        row_date = row.get("date")
        if not isinstance(row_date, str) or not row_date.strip():
            raise RuntimeError(f"FinMind 融資回傳缺漏或無效的 date：{row!r}")
        row_date = row_date.strip()

        today_raw = row.get("TodayBalance")
        if today_raw is None or today_raw == "":
            continue
        today_val = _to_strict_float(today_raw, "TodayBalance", row_date, MARGIN_NAME)
        balance_billion = _to_billion(today_val, row_date, "融資餘額")

        if not (MARGIN_MIN_BILLION <= balance_billion <= MARGIN_MAX_BILLION):
            raise RuntimeError(
                f"融資餘額量級異常（預期 {MARGIN_MIN_BILLION:g} ~ {MARGIN_MAX_BILLION:g} 億元）："
                f"{row_date} raw TodayBalance={today_raw!r}, YesBalance={row.get('YesBalance')!r}, "
                f"換算後={balance_billion} 億元"
            )

        yes_raw = row.get("YesBalance")
        if yes_raw is None or yes_raw == "":
            change_billion: float | None = None
        else:
            yes_val = _to_strict_float(yes_raw, "YesBalance", row_date, MARGIN_NAME)
            change_billion = _to_billion(today_val - yes_val, row_date, "融資單日增減")

        result[row_date] = {
            "marginBalanceBillion": balance_billion,
            "marginChangeBillion": change_billion,
        }
    return result


def fetch_finmind_range(
    session: requests.Session,
    start_date: date,
    end_date: date,
    token: str | None = None,
    dataset: str = STOCK_DATASET,
    data_id: str | None = None,
) -> list[dict[str, Any]]:
    """呼叫 FinMind API 抓取指定日期區間的原始資料。"""
    params: dict[str, str] = {
        "dataset": dataset,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
    }
    if data_id:
        params["data_id"] = data_id

    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        resp = session.get(
            FINMIND_URL,
            params=params,
            headers=headers,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise RuntimeError(
            f"FinMind API 請求失敗 ({dataset}, {start_date} ~ {end_date}): {exc}"
        ) from exc

    try:
        payload = resp.json()
    except ValueError as exc:
        snippet = resp.text[:300].replace("\n", " ")
        raise RuntimeError(
            f"FinMind API 回傳非 JSON (HTTP {resp.status_code}, {dataset}, {start_date} ~ {end_date}): {snippet}"
        ) from exc

    if resp.status_code != 200:
        msg = payload.get("msg") if isinstance(payload, dict) else resp.text[:300]
        raise RuntimeError(
            f"FinMind API HTTP 錯誤 {resp.status_code} ({dataset}, {start_date} ~ {end_date}): {msg}"
        )

    if not isinstance(payload, dict):
        raise RuntimeError(
            f"FinMind API 回傳結構異常 ({dataset}, {start_date} ~ {end_date}): {type(payload).__name__}"
        )

    api_status = payload.get("status")
    if api_status != 200:
        msg = payload.get("msg", "unknown error")
        raise RuntimeError(
            f"FinMind API 業務錯誤 status={api_status} ({dataset}, {start_date} ~ {end_date}): {msg}"
        )

    data = payload.get("data")
    if not isinstance(data, list):
        raise RuntimeError(
            f"FinMind API 回傳 data 非陣列 ({dataset}, {start_date} ~ {end_date}): {type(data).__name__}"
        )

    return data


def _fetch_backfill_dataset(
    session: requests.Session,
    ranges: list[tuple[date, date]],
    dataset: str,
    label: str,
    token: str | None = None,
    data_id: str | None = None,
    sleep_before_first: bool = False,
) -> list[dict[str, Any]]:
    all_rows: list[dict[str, Any]] = []
    for idx, (start_d, end_d) in enumerate(ranges, start=1):
        if idx > 1 or sleep_before_first:
            time.sleep(CHUNK_SLEEP_SECONDS)
        print(f"[backfill:{label}] ({idx}/{len(ranges)}) 抓取 {start_d} ~ {end_d} ...")
        rows = fetch_finmind_range(
            session,
            start_d,
            end_d,
            token=token,
            dataset=dataset,
            data_id=data_id,
        )
        print(f"[backfill:{label}] ({idx}/{len(ranges)}) 取得 {len(rows)} 筆原始列")
        all_rows.extend(rows)
    return all_rows


def _validate_optional_number(val: Any, field_name: str, path: Path, item: dict[str, Any]) -> float | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        raise RuntimeError(f"既有檔案包含無效 {field_name} ({path}): {item!r}")
    return float(val)


def _validate_optional_int(val: Any, field_name: str, path: Path, item: dict[str, Any]) -> int | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        raise RuntimeError(f"既有檔案包含無效 {field_name} ({path}): {item!r}")
    return int(val)


def load_existing_data(path: Path) -> tuple[dict[str, dict[str, float | int | None]], bool]:
    """讀取既有 JSON 並回傳 (資料字典, has_all_fields)。

    向下相容缺少新欄位的舊版檔案；若有任何列缺漏任一欄位 key，has_all_fields 為 False。
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"讀取既有檔案失敗 ({path}): {exc}") from exc

    items = raw.get("data") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not items:
        raise RuntimeError(f"既有檔案格式異常或資料為空 ({path})")

    required_keys = (
        "trustNetBillion",
        "foreignTxNetOi",
        "marginBalanceBillion",
        "marginChangeBillion",
    )
    existing: dict[str, dict[str, float | int | None]] = {}
    has_all_fields = True
    for item in items:
        if not isinstance(item, dict):
            raise RuntimeError(f"既有檔案包含無效項目 ({path}): {item!r}")
        d = item.get("date")
        if not isinstance(d, str) or not d.strip():
            raise RuntimeError(f"既有檔案包含無效 date ({path}): {item!r}")
        d = d.strip()
        date.fromisoformat(d)

        if any(k not in item for k in required_keys):
            has_all_fields = False

        foreign_val = _validate_optional_number(
            item.get("foreignNetBillion"), "foreignNetBillion", path, item
        )
        if foreign_val is None:
            raise RuntimeError(f"既有檔案缺漏 foreignNetBillion ({path}): {item!r}")
        trust_val = _validate_optional_number(
            item.get("trustNetBillion"), "trustNetBillion", path, item
        )
        tx_oi_val = _validate_optional_int(
            item.get("foreignTxNetOi"), "foreignTxNetOi", path, item
        )
        margin_bal_val = _validate_optional_number(
            item.get("marginBalanceBillion"), "marginBalanceBillion", path, item
        )
        margin_chg_val = _validate_optional_number(
            item.get("marginChangeBillion"), "marginChangeBillion", path, item
        )
        existing[d] = {
            "foreignNetBillion": foreign_val,
            "trustNetBillion": trust_val,
            "foreignTxNetOi": tx_oi_val,
            "marginBalanceBillion": margin_bal_val,
            "marginChangeBillion": margin_chg_val,
        }
    return existing, has_all_fields


def write_output_json(
    path: Path,
    data_map: dict[str, dict[str, float | int | None]],
    updated_at: datetime,
) -> None:
    """以原子寫入方式輸出靜態 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    sorted_items = [
        {
            "date": d,
            "foreignNetBillion": data_map[d]["foreignNetBillion"],
            "trustNetBillion": data_map[d]["trustNetBillion"],
            "foreignTxNetOi": data_map[d]["foreignTxNetOi"],
            "marginBalanceBillion": data_map[d]["marginBalanceBillion"],
            "marginChangeBillion": data_map[d]["marginChangeBillion"],
        }
        for d in sorted(data_map.keys())
    ]
    payload = {
        "updatedAt": updated_at.isoformat(timespec="seconds"),
        "source": "FinMind",
        "units": dict(UNITS),
        "data": sorted_items,
    }
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    fd, tmp_name = tempfile.mkstemp(prefix=".foreign_net_", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as tmp_file:
            tmp_file.write(content)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def run(output_path: Path = DEFAULT_OUTPUT_PATH) -> None:
    token = os.environ.get("FINMIND_TOKEN", "").strip() or None
    now_tw = datetime.now(TW_TZ)
    today = now_tw.date()

    with requests.Session() as session:
        need_backfill = not output_path.exists()
        existing_map: dict[str, dict[str, float | int | None]] = {}
        if not need_backfill:
            existing_map, has_all_fields = load_existing_data(output_path)
            if not has_all_fields:
                print(
                    f"[backfill] 既有檔案 ({output_path}) 為舊版格式"
                    "（缺漏新欄位），改執行全量回補以補齊 10 年歷史欄位"
                )
                need_backfill = True

        if need_backfill:
            ranges = build_backfill_ranges(today, TOTAL_YEARS, CHUNK_YEARS)
            print(
                f"[backfill] 開始分段回補近 {TOTAL_YEARS} 年"
                f"（共 {len(ranges)} 段，每段 {CHUNK_YEARS} 年，token={'有' if token else '無'}）"
            )
            stock_rows = _fetch_backfill_dataset(
                session,
                ranges,
                dataset=STOCK_DATASET,
                label="stock",
                token=token,
            )
            spot_map = aggregate_stock_institutional(stock_rows)
            if not spot_map:
                raise RuntimeError("回補完成後無任何外資買賣超資料，中止寫入")

            futures_rows = _fetch_backfill_dataset(
                session,
                ranges,
                dataset=FUTURES_DATASET,
                label="futures-TX",
                token=token,
                data_id=FUTURES_DATA_ID,
                sleep_before_first=True,
            )
            futures_map = aggregate_futures_foreign_oi(futures_rows)

            margin_rows = _fetch_backfill_dataset(
                session,
                ranges,
                dataset=MARGIN_DATASET,
                label="margin",
                token=token,
                sleep_before_first=True,
            )
            margin_map = aggregate_margin_purchase_money(margin_rows)

            merged_map: dict[str, dict[str, float | int | None]] = {
                d: {
                    "foreignNetBillion": vals["foreignNetBillion"],
                    "trustNetBillion": vals["trustNetBillion"],
                    "foreignTxNetOi": futures_map.get(d),
                    "marginBalanceBillion": margin_map[d]["marginBalanceBillion"] if d in margin_map else None,
                    "marginChangeBillion": margin_map[d]["marginChangeBillion"] if d in margin_map else None,
                }
                for d, vals in spot_map.items()
            }
        else:
            last_date = date.fromisoformat(max(existing_map.keys()))
            start_d = min(last_date - timedelta(days=INCREMENTAL_LOOKBACK_DAYS), today)
            print(
                f"[incremental] 既有資料共 {len(existing_map)} 筆（最後日期 {last_date}），"
                f"增量抓取 {start_d} ~ {today}（token={'有' if token else '無'}）"
            )
            stock_rows = fetch_finmind_range(
                session,
                start_d,
                today,
                token=token,
                dataset=STOCK_DATASET,
            )
            print(f"[incremental:stock] 取得 {len(stock_rows)} 筆原始列")
            spot_map = aggregate_stock_institutional(stock_rows)

            time.sleep(CHUNK_SLEEP_SECONDS)
            futures_rows = fetch_finmind_range(
                session,
                start_d,
                today,
                token=token,
                dataset=FUTURES_DATASET,
                data_id=FUTURES_DATA_ID,
            )
            print(f"[incremental:futures-TX] 取得 {len(futures_rows)} 筆原始列")
            futures_map = aggregate_futures_foreign_oi(futures_rows)

            time.sleep(CHUNK_SLEEP_SECONDS)
            margin_rows = fetch_finmind_range(
                session,
                start_d,
                today,
                token=token,
                dataset=MARGIN_DATASET,
            )
            print(f"[incremental:margin] 取得 {len(margin_rows)} 筆原始列")
            margin_map = aggregate_margin_purchase_money(margin_rows)

            if not spot_map:
                print("[incremental] 本次區間無新交易日現貨三大法人資料，保留既有紀錄並更新 updatedAt")

            merged_map = {d: dict(vals) for d, vals in existing_map.items()}
            for d, vals in spot_map.items():
                margin_entry = margin_map.get(d)
                merged_map[d] = {
                    "foreignNetBillion": vals["foreignNetBillion"],
                    "trustNetBillion": vals["trustNetBillion"],
                    "foreignTxNetOi": futures_map.get(d),
                    "marginBalanceBillion": margin_entry["marginBalanceBillion"] if margin_entry else None,
                    "marginChangeBillion": margin_entry["marginChangeBillion"] if margin_entry else None,
                }
            for d, tx_oi in futures_map.items():
                if d in merged_map and d not in spot_map:
                    merged_map[d]["foreignTxNetOi"] = tx_oi
            for d, margin_entry in margin_map.items():
                if d in merged_map and d not in spot_map:
                    merged_map[d]["marginBalanceBillion"] = margin_entry["marginBalanceBillion"]
                    merged_map[d]["marginChangeBillion"] = margin_entry["marginChangeBillion"]

    write_output_json(output_path, merged_map, updated_at=now_tw)
    dates_sorted = sorted(merged_map.keys())
    latest = merged_map[dates_sorted[-1]]
    print(
        f"[done] 已寫入 {output_path}：共 {len(dates_sorted)} 筆 "
        f"({dates_sorted[0]} ~ {dates_sorted[-1]})，最新 "
        f"外資={latest['foreignNetBillion']} 億元 / "
        f"投信={latest['trustNetBillion']} 億元 / "
        f"外資台指期未平倉={latest['foreignTxNetOi']} 口 / "
        f"融資餘額={latest['marginBalanceBillion']} 億元 / "
        f"融資增減={latest['marginChangeBillion']} 億元"
    )


def main() -> int:
    output_path = Path(os.environ.get("FOREIGN_NET_JSON_PATH", str(DEFAULT_OUTPUT_PATH)))
    try:
        run(output_path=output_path)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
