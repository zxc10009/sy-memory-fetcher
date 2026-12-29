import json
import os
import time
import urllib.parse
import requests

DEFAULT_MIN_EXPECTED_ITEMS = 18
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def parse_prune_dates(raw: str) -> set:
    return {d.strip() for d in (raw or "").split(",") if d.strip()}


def load_config() -> dict:
    required_keys = [
        "FIREBASE_API_KEY",
        "FIREBASE_EMAIL",
        "FIREBASE_PASSWORD",
        "FIREBASE_PROJECT_ID",
        "FIREBASE_DATABASE_ID",
    ]
    missing = [k for k in required_keys if not (os.environ.get(k) or "").strip()]
    if missing:
        raise RuntimeError(f"缺少必要環境變數：{', '.join(missing)}")

    return {
        "api_key": os.environ["FIREBASE_API_KEY"].strip(),
        "email": os.environ["FIREBASE_EMAIL"].strip(),
        "password": os.environ["FIREBASE_PASSWORD"].strip(),
        "project_id": os.environ["FIREBASE_PROJECT_ID"].strip(),
        "database_id": os.environ["FIREBASE_DATABASE_ID"].strip(),
        "json_path": os.environ.get("DRAMEX_JSON_PATH", "output/dramexchange_latest.json"),
        "min_expected_items": int(
            os.environ.get("MIN_EXPECTED_ITEMS", str(DEFAULT_MIN_EXPECTED_ITEMS))
        ),
        "prune_dates": parse_prune_dates(os.environ.get("PRUNE_DATES", "")),
        "prune_skus": parse_prune_dates(os.environ.get("PRUNE_SKUS", "")),
    }


def format_firestore_error(resp: requests.Response) -> str:
    try:
        err = resp.json().get("error", {})
        status = err.get("status") or ""
        msg = err.get("message") or ""
        if status or msg:
            return f"{status}: {msg}".strip(": ")
    except Exception:
        pass
    return (getattr(resp, "text", "") or "")[:200].strip()


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    retries: int = 3,
    backoff: float = 1.5,
    **kwargs,
) -> requests.Response:
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            resp = session.request(method, url, **kwargs)
            if resp.status_code in RETRYABLE_STATUS_CODES and attempt < retries:
                time.sleep(backoff * attempt)
                continue
            return resp
        except requests.RequestException as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(backoff * attempt)
    raise RuntimeError(f"HTTP {method} 連續 {retries} 次失敗：{last_err}") from last_err


def sign_in(session: requests.Session, api_key: str, email: str, password: str) -> str:
    url = f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={api_key}"
    try:
        resp = request_with_retry(
            session,
            "POST",
            url,
            json={"email": email, "password": password, "returnSecureToken": True},
            timeout=20,
        )
    except Exception as exc:
        # 避免錯誤訊息外洩含 API key 的 URL
        msg = str(exc).replace(api_key, "***")
        raise RuntimeError(f"Firebase 登入連線失敗：{msg}") from None

    if resp.status_code != 200:
        err_msg = ""
        try:
            err_msg = resp.json().get("error", {}).get("message", "")
        except ValueError:
            err_msg = resp.text[:200]
        raise RuntimeError(f"Firebase 登入失敗 (HTTP {resp.status_code}): {err_msg}")

    data = resp.json()
    id_token = data.get("idToken")
    if not id_token:
        raise RuntimeError("Firebase 登入回應缺少 idToken")
    return id_token


def to_value(v):
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, (int, float)):
        return {"doubleValue": float(v)}
    if isinstance(v, list):
        return {"arrayValue": {"values": [to_value(x) for x in v]}}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {k: to_value(val) for k, val in v.items()}}}
    return {"stringValue": str(v)}


def from_value(val: dict):
    if not isinstance(val, dict):
        return None
    if "doubleValue" in val:
        return val["doubleValue"]
    if "integerValue" in val:
        return int(val["integerValue"])
    if "booleanValue" in val:
        return val["booleanValue"]
    if "stringValue" in val:
        return val["stringValue"]
    if "arrayValue" in val:
        return [from_value(x) for x in val["arrayValue"].get("values", [])]
    if "mapValue" in val:
        return {k: from_value(v) for k, v in val["mapValue"].get("fields", {}).items()}
    return None


def validate_items(items: list, min_expected_items: int) -> list:
    if not isinstance(items, list):
        raise RuntimeError("報價 JSON 的 items 格式錯誤，已中止同步")

    valid = []
    for it in items:
        if not isinstance(it, dict):
            continue
        sku = str(it.get("sku") or "").strip()
        date = str(it.get("date") or "").strip()
        avg = it.get("avg")
        if not sku or not date:
            continue
        if not isinstance(avg, (int, float)) or avg <= 0:
            continue
        valid.append(it)

    if len(valid) < min_expected_items:
        raise RuntimeError(
            f"有效報價筆數不足（{len(valid)} 筆，最低門檻 {min_expected_items} 筆），"
            "已中止 Firestore 同步以保留舊資料"
        )
    return valid


def sync_price_history(
    session: requests.Session,
    base: str,
    headers: dict,
    payload: dict,
    items: list,
    prune_dates: set = None,
) -> int:
    prune_dates = set(prune_dates or ())
    updated = 0
    pruned_points_count = 0

    for it in items:
        sku = str(it["sku"]).strip()
        date = str(it["date"]).strip()
        source = str(it.get("source") or "dramexchange").strip()
        doc_url = f"{base}/memory_price_history/{urllib.parse.quote(sku, safe='')}"

        get_resp = request_with_retry(session, "GET", doc_url, headers=headers, timeout=20)
        existing_points = []
        existing_date = None
        existing_avg = None
        existing_high = None
        existing_low = None
        existing_change_pct = None

        if get_resp.status_code == 200:
            fields = get_resp.json().get("fields", {})
            if "points" in fields:
                existing_points = from_value(fields["points"]) or []
            if "date" in fields:
                existing_date = from_value(fields["date"])
            if "avg" in fields:
                existing_avg = from_value(fields["avg"])
            if "high" in fields:
                existing_high = from_value(fields["high"])
            if "low" in fields:
                existing_low = from_value(fields["low"])
            if "changePct" in fields:
                existing_change_pct = from_value(fields["changePct"])
        elif get_resp.status_code == 404:
            existing_points = []
        else:
            raise RuntimeError(
                f"讀取 memory_price_history/{sku} 失敗 (HTTP {get_resp.status_code})，"
                "為避免清空既有歷史資料已中止同步"
            )

        new_point = {
            "date": date,
            "avg": it.get("avg"),
            "low": it.get("low"),
            "high": it.get("high"),
            "changePct": it.get("changePct"),
            "unit": it.get("unit", "USD"),
            "sku": sku,
            "source": source,
        }
        point_map = {}
        for p in existing_points:
            if not isinstance(p, dict) or not p.get("date"):
                continue
            p_date = str(p["date"])
            if p_date in prune_dates and p_date != date:
                pruned_points_count += 1
                continue
            point_map[p_date] = p

        # 若來源提供歷史點位（例如 CFM 近半年週報），先合併回補歷史，再由最新報價覆蓋當日
        extra_history = it.get("historyPoints") or []
        if isinstance(extra_history, list):
            for hp in extra_history:
                if not isinstance(hp, dict):
                    continue
                hp_date = str(hp.get("date") or "").strip()
                hp_avg = hp.get("avg")
                if not hp_date or not isinstance(hp_avg, (int, float)) or hp_avg <= 0:
                    continue
                if hp_date in prune_dates and hp_date != date:
                    continue
                point_map[hp_date] = {
                    "date": hp_date,
                    "avg": hp_avg,
                    "low": hp.get("low"),
                    "high": hp.get("high"),
                    "changePct": hp.get("changePct"),
                    "unit": hp.get("unit") or it.get("unit", "USD"),
                    "sku": sku,
                    "source": str(hp.get("source") or source).strip(),
                }

        point_map[date] = new_point
        merged_points = sorted(point_map.values(), key=lambda x: str(x["date"]))[-365:]

        # 頂層最新價格維持以最新日期為準，避免較舊資料往回覆寫（若舊日期在本次清理清單中則忽略）
        latest_point = merged_points[-1]
        top_date = str(latest_point["date"])
        top_avg = latest_point.get("avg")
        top_high = latest_point.get("high")
        top_low = latest_point.get("low")
        top_change_pct = latest_point.get("changePct")

        if (
            existing_date
            and str(existing_date) not in prune_dates
            and str(existing_date) > top_date
            and existing_avg is not None
        ):
            top_date = str(existing_date)
            top_avg = existing_avg
            top_high = existing_high
            top_low = existing_low
            top_change_pct = existing_change_pct

        if top_date > date:
            recent_dates = [p.get("date") for p in merged_points[-3:]]
            print(
                f"  ℹ️ 注意：{sku} 頂層日期 {top_date} 新於本次官網日期 {date}"
                f"（points 尾端：{recent_dates}）"
            )

        doc_fields = {
            "sku": to_value(sku),
            "label": to_value(it.get("label") or it.get("name") or sku),
            "category": to_value(it.get("category") or ""),
            "unit": to_value(it.get("unit") or "USD"),
            "avg": to_value(top_avg),
            "high": to_value(top_high),
            "low": to_value(top_low),
            "changePct": to_value(top_change_pct),
            "date": to_value(top_date),
            "source": to_value(source),
            "updatedAt": to_value(payload.get("fetchedAt") or ""),
            "points": to_value(merged_points),
        }

        patch_resp = request_with_retry(
            session,
            "PATCH",
            doc_url,
            headers=headers,
            json={"fields": doc_fields},
            timeout=20,
        )
        if not (200 <= patch_resp.status_code < 300):
            detail = format_firestore_error(patch_resp)
            raise RuntimeError(
                f"寫入 memory_price_history/{sku} 失敗 (HTTP {patch_resp.status_code})"
                + (f": {detail}" if detail else "")
            )
        updated += 1

    if prune_dates:
        print(
            f"歷史點位清理完成（目標日期：{sorted(prune_dates)}），"
            f"共移除 {pruned_points_count} 筆誤寫歷史點位"
        )

    return updated


def prune_daily_snapshots(
    session: requests.Session,
    base: str,
    headers: dict,
    payload: dict,
    items: list,
    prune_dates: set,
) -> int:
    if not prune_dates:
        return 0

    item_dates_by_sku = {str(it["sku"]).strip(): str(it["date"]).strip() for it in items}
    fetched_at = payload.get("fetchedAt") or ""
    cleaned_docs = 0

    for p_date in sorted(prune_dates):
        daily_url = f"{base}/memory_prices_daily/{urllib.parse.quote(p_date, safe='')}"
        get_resp = request_with_retry(session, "GET", daily_url, headers=headers, timeout=20)
        if get_resp.status_code == 404:
            print(f"  日檔清理：memory_prices_daily/{p_date} 不存在，略過")
            continue
        if get_resp.status_code != 200:
            raise RuntimeError(
                f"讀取待清理日檔 memory_prices_daily/{p_date} 失敗 (HTTP {get_resp.status_code})"
            )

        fields = get_resp.json().get("fields", {})
        existing_quotes = {}
        raw_quotes = from_value(fields.get("quotes")) if "quotes" in fields else None
        if isinstance(raw_quotes, dict):
            existing_quotes = raw_quotes
        elif "items" in fields:
            for entry in from_value(fields.get("items")) or []:
                if isinstance(entry, dict) and entry.get("sku"):
                    existing_quotes[str(entry["sku"])] = entry

        # 僅移除本 repo 管理的 DRAMEX_* 且官網日期不等於 p_date 的誤寫項目，保留其他來源資料
        remaining = {}
        removed_skus = []
        for sku_key, entry in existing_quotes.items():
            if sku_key in item_dates_by_sku and item_dates_by_sku[sku_key] != p_date:
                removed_skus.append(sku_key)
            else:
                remaining[sku_key] = entry

        if not removed_skus:
            print(f"  日檔清理：memory_prices_daily/{p_date} 無需移除的 DRAMEX SKU")
            continue

        if not remaining:
            del_resp = request_with_retry(session, "DELETE", daily_url, headers=headers, timeout=20)
            if not (200 <= del_resp.status_code < 300):
                raise RuntimeError(
                    f"刪除空日檔 memory_prices_daily/{p_date} 失敗 (HTTP {del_resp.status_code})"
                )
            print(
                f"  日檔清理：已刪除 memory_prices_daily/{p_date}"
                f"（移除 {len(removed_skus)} 筆誤寫 SKU，無其他來源資料）"
            )
        else:
            remaining_items = [remaining[k] for k in sorted(remaining.keys())]
            doc_fields = {
                "date": to_value(p_date),
                "source": to_value(from_value(fields.get("source")) or "dramexchange"),
                "updatedAt": to_value(fetched_at),
                "count": to_value(len(remaining)),
                "quotes": to_value(remaining),
                "items": to_value(remaining_items),
            }
            patch_resp = request_with_retry(
                session,
                "PATCH",
                daily_url,
                headers=headers,
                json={"fields": doc_fields},
                timeout=20,
            )
            if not (200 <= patch_resp.status_code < 300):
                raise RuntimeError(
                    f"更新清理後日檔 memory_prices_daily/{p_date} 失敗 (HTTP {patch_resp.status_code})"
                )
            print(
                f"  日檔清理：已從 memory_prices_daily/{p_date} 移除 {len(removed_skus)} 筆誤寫 SKU，"
                f"保留其餘 {len(remaining)} 筆非本來源資料"
            )
        cleaned_docs += 1

    return cleaned_docs


def sync_daily_snapshot(
    session: requests.Session,
    base: str,
    headers: dict,
    payload: dict,
    items: list,
) -> int:
    # 依日期分組，並於寫入前先讀取該日既有文件做 SKU 合併，避免覆蓋掉同日其他區塊報價
    by_date = {}
    for it in items:
        sku = str(it.get("sku") or "").strip()
        date = str(it.get("date") or "").strip()
        if not sku or not date:
            continue
        by_date.setdefault(date, {})[sku] = {
            "sku": sku,
            "label": it.get("label") or it.get("name") or sku,
            "category": it.get("category") or "",
            "unit": it.get("unit") or "USD",
            "avg": it.get("avg"),
            "low": it.get("low"),
            "high": it.get("high"),
            "changePct": it.get("changePct"),
            "date": date,
            "source": str(it.get("source") or "dramexchange").strip(),
        }

    fetched_at = payload.get("fetchedAt") or ""
    synced_days = 0
    for date, new_quotes_map in sorted(by_date.items()):
        daily_url = f"{base}/memory_prices_daily/{urllib.parse.quote(date, safe='')}"

        get_resp = request_with_retry(session, "GET", daily_url, headers=headers, timeout=20)
        existing_quotes = {}
        existing_doc_source = None
        if get_resp.status_code == 200:
            fields = get_resp.json().get("fields", {})
            if "source" in fields:
                existing_doc_source = from_value(fields.get("source"))
            raw_quotes = from_value(fields.get("quotes")) if "quotes" in fields else None
            if isinstance(raw_quotes, dict):
                existing_quotes = raw_quotes
            elif "items" in fields:
                raw_items = from_value(fields.get("items")) or []
                for entry in raw_items:
                    if isinstance(entry, dict) and entry.get("sku"):
                        existing_quotes[str(entry["sku"])] = entry
        elif get_resp.status_code == 404:
            existing_quotes = {}
        else:
            raise RuntimeError(
                f"讀取 memory_prices_daily/{date} 失敗 (HTTP {get_resp.status_code})，"
                "為避免覆寫既有日檔已中止同步"
            )

        merged_quotes = dict(existing_quotes)
        merged_quotes.update(new_quotes_map)
        merged_items = [merged_quotes[k] for k in sorted(merged_quotes.keys())]
        doc_source = existing_doc_source or str(payload.get("source") or "dramexchange")

        doc_fields = {
            "date": to_value(date),
            "source": to_value(doc_source),
            "updatedAt": to_value(fetched_at),
            "count": to_value(len(merged_quotes)),
            "quotes": to_value(merged_quotes),
            "items": to_value(merged_items),
        }
        resp = request_with_retry(
            session,
            "PATCH",
            daily_url,
            headers=headers,
            json={"fields": doc_fields},
            timeout=20,
        )
        if not (200 <= resp.status_code < 300):
            detail = format_firestore_error(resp)
            raise RuntimeError(
                f"寫入 memory_prices_daily/{date} 失敗 (HTTP {resp.status_code})"
                + (f": {detail}" if detail else "")
            )
        synced_days += 1

    return synced_days


def prune_skus_from_firestore(
    session: requests.Session,
    base: str,
    headers: dict,
    payload: dict,
    items: list,
    prune_skus: set,
) -> int:
    if not prune_skus:
        return 0

    active_skus = {str(it["sku"]).strip() for it in items}
    target_skus = sorted(s for s in prune_skus if s not in active_skus)
    if not target_skus:
        return 0

    removed_history = 0
    for sku in target_skus:
        doc_url = f"{base}/memory_price_history/{urllib.parse.quote(sku, safe='')}"
        del_resp = request_with_retry(session, "DELETE", doc_url, headers=headers, timeout=20)
        if del_resp.status_code == 404:
            print(f"  SKU 清理：memory_price_history/{sku} 不存在，略過")
        elif 200 <= del_resp.status_code < 300:
            print(f"  SKU 清理：已刪除重複文件 memory_price_history/{sku}")
            removed_history += 1
        else:
            raise RuntimeError(
                f"刪除重複文件 memory_price_history/{sku} 失敗 (HTTP {del_resp.status_code})"
            )

    dates_to_check = sorted({str(it.get("date") or "").strip() for it in items if it.get("date")})
    fetched_at = payload.get("fetchedAt") or ""
    for d in dates_to_check:
        daily_url = f"{base}/memory_prices_daily/{urllib.parse.quote(d, safe='')}"
        get_resp = request_with_retry(session, "GET", daily_url, headers=headers, timeout=20)
        if get_resp.status_code == 404:
            continue
        if get_resp.status_code != 200:
            raise RuntimeError(
                f"讀取日檔 memory_prices_daily/{d} 進行 SKU 清理失敗 (HTTP {get_resp.status_code})"
            )

        fields = get_resp.json().get("fields", {})
        existing_quotes = {}
        raw_quotes = from_value(fields.get("quotes")) if "quotes" in fields else None
        if isinstance(raw_quotes, dict):
            existing_quotes = raw_quotes
        elif "items" in fields:
            for entry in from_value(fields.get("items")) or []:
                if isinstance(entry, dict) and entry.get("sku"):
                    existing_quotes[str(entry["sku"])] = entry

        removed_in_day = [s for s in target_skus if s in existing_quotes]
        if not removed_in_day:
            continue

        remaining = {k: v for k, v in existing_quotes.items() if k not in target_skus}
        if not remaining:
            del_resp = request_with_retry(session, "DELETE", daily_url, headers=headers, timeout=20)
            if not (200 <= del_resp.status_code < 300):
                raise RuntimeError(
                    f"刪除空日檔 memory_prices_daily/{d} 失敗 (HTTP {del_resp.status_code})"
                )
            print(f"  SKU 清理：已刪除清空後日檔 memory_prices_daily/{d}")
        else:
            remaining_items = [remaining[k] for k in sorted(remaining.keys())]
            doc_fields = {
                "date": to_value(d),
                "source": to_value(from_value(fields.get("source")) or "dramexchange"),
                "updatedAt": to_value(fetched_at),
                "count": to_value(len(remaining)),
                "quotes": to_value(remaining),
                "items": to_value(remaining_items),
            }
            patch_resp = request_with_retry(
                session,
                "PATCH",
                daily_url,
                headers=headers,
                json={"fields": doc_fields},
                timeout=20,
            )
            if not (200 <= patch_resp.status_code < 300):
                raise RuntimeError(
                    f"更新日檔 memory_prices_daily/{d} 移除重複 SKU 失敗 (HTTP {patch_resp.status_code})"
                )
            print(
                f"  SKU 清理：已從 memory_prices_daily/{d} 移除 {removed_in_day}，"
                f"保留其餘 {len(remaining)} 筆"
            )

    return removed_history


def main():
    cfg = load_config()
    with open(cfg["json_path"], "r", encoding="utf-8") as f:
        payload = json.load(f)

    items = validate_items(payload.get("items"), cfg["min_expected_items"])

    with requests.Session() as session:
        id_token = sign_in(session, cfg["api_key"], cfg["email"], cfg["password"])
        headers = {
            "Authorization": f"Bearer {id_token}",
            "Content-Type": "application/json",
        }
        base = (
            f"https://firestore.googleapis.com/v1/projects/{cfg['project_id']}"
            f"/databases/{cfg['database_id']}/documents"
        )

        updated = sync_price_history(
            session, base, headers, payload, items, prune_dates=cfg["prune_dates"]
        )
        if cfg["prune_dates"]:
            prune_daily_snapshots(
                session, base, headers, payload, items, prune_dates=cfg["prune_dates"]
            )
        if cfg["prune_skus"]:
            prune_skus_from_firestore(
                session, base, headers, payload, items, prune_skus=cfg["prune_skus"]
            )
        synced_days = sync_daily_snapshot(session, base, headers, payload, items)

    print(
        f"已同步 {updated} 筆歷史報價至 memory_price_history，"
        f"並合併更新 {synced_days} 份日檔至 memory_prices_daily ({cfg['database_id']})"
    )


if __name__ == "__main__":
    main()
