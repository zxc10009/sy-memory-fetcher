import base64
import json
import os
import time
import urllib.parse
import requests

DEFAULT_MIN_EXPECTED_ITEMS = 18
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
ALLOWED_HISTORY_KEYS = {"sku", "label", "category", "unit", "updatedAt", "points"}
ALLOWED_DAILY_KEYS = {"date", "updatedAt", "items"}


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


def inspect_token_email_verified(id_token: str):
    """安全解析 JWT payload 中的 email_verified 布林值（不輸出任何敏感資訊）。"""
    try:
        parts = id_token.split(".")
        if len(parts) < 2:
            return None
        pad = "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + pad).decode("utf-8"))
        return payload.get("email_verified")
    except Exception:
        return None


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

    email_verified = inspect_token_email_verified(id_token)
    if email_verified is False:
        print("⚠️ 警告：Firebase Auth 登入帳號的 email_verified 為 false，若 Firestore Rules 檢查 email_verified == true 將導致寫入 403")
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


def safe_number(val, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return float(default)
    if isinstance(val, (int, float)):
        return float(val)
    try:
        return float(val)
    except (TypeError, ValueError):
        return float(default)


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


def normalize_daily_item(entry: dict, fallback_date: str = "") -> dict:
    sku = str(entry.get("sku") or "").strip()
    item = {
        "sku": sku,
        "label": str(entry.get("label") or entry.get("name") or sku).strip(),
        "category": str(entry.get("category") or "").strip(),
        "unit": str(entry.get("unit") or "USD").strip(),
        "avg": safe_number(entry.get("avg")),
        "changePct": safe_number(entry.get("changePct"), 0.0),
        "low": entry.get("low"),
        "high": entry.get("high"),
        "date": str(entry.get("date") or fallback_date).strip(),
        "source": str(entry.get("source") or "dramexchange").strip(),
    }
    note = str(entry.get("note") or "").strip()
    if note:
        item["note"] = note
    return item


def extract_existing_daily_quotes(fields: dict, date: str) -> dict:
    existing_quotes = {}
    if "items" in fields:
        for entry in from_value(fields.get("items")) or []:
            if isinstance(entry, dict) and entry.get("sku"):
                sku = str(entry["sku"]).strip()
                existing_quotes[sku] = normalize_daily_item(entry, fallback_date=date)
    if not existing_quotes and "quotes" in fields:
        raw_quotes = from_value(fields.get("quotes"))
        if isinstance(raw_quotes, dict):
            for sku_k, entry in raw_quotes.items():
                if isinstance(entry, dict):
                    merged_entry = dict(entry)
                    merged_entry.setdefault("sku", sku_k)
                    existing_quotes[str(merged_entry["sku"]).strip()] = normalize_daily_item(
                        merged_entry, fallback_date=date
                    )
    return existing_quotes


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
    migrated = 0
    pruned_points_count = 0
    updated_at = str(payload.get("fetchedAt") or "unknown").strip() or "unknown"

    for it in items:
        sku = str(it["sku"]).strip()
        date = str(it["date"]).strip()
        source = str(it.get("source") or "dramexchange").strip()
        doc_url = f"{base}/memory_price_history/{urllib.parse.quote(sku, safe='')}"

        get_resp = request_with_retry(session, "GET", doc_url, headers=headers, timeout=20)
        existing_points = []
        needs_recreate = False

        if get_resp.status_code == 200:
            fields = get_resp.json().get("fields", {})
            if "points" in fields:
                existing_points = from_value(fields["points"]) or []
            # 若既有文件殘留舊版額外頂層欄位，需 DELETE 後以合規 6 欄位重建，避免觸發 update affectedKeys 規則
            if not set(fields.keys()).issubset(ALLOWED_HISTORY_KEYS):
                needs_recreate = True
        elif get_resp.status_code == 404:
            existing_points = []
        else:
            detail = format_firestore_error(get_resp)
            raise RuntimeError(
                f"讀取 memory_price_history/{sku} 失敗 (HTTP {get_resp.status_code})"
                + (f": {detail}" if detail else "")
                + "，為避免清空既有歷史資料已中止同步"
            )

        new_point = {
            "date": date,
            "avg": safe_number(it.get("avg")),
            "low": it.get("low"),
            "high": it.get("high"),
            "changePct": safe_number(it.get("changePct"), 0.0),
            "unit": str(it.get("unit") or "USD").strip(),
            "sku": sku,
            "source": source,
        }
        point_map = {}
        for p in existing_points:
            if not isinstance(p, dict) or not p.get("date"):
                continue
            p_date = str(p["date"]).strip()
            p_avg = p.get("avg")
            if not isinstance(p_avg, (int, float)) or p_avg <= 0:
                continue
            if p_date in prune_dates and p_date != date:
                pruned_points_count += 1
                continue
            point_map[p_date] = p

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
                    "avg": safe_number(hp_avg),
                    "low": hp.get("low"),
                    "high": hp.get("high"),
                    "changePct": safe_number(hp.get("changePct"), 0.0),
                    "unit": str(hp.get("unit") or it.get("unit") or "USD").strip(),
                    "sku": sku,
                    "source": str(hp.get("source") or source).strip(),
                }

        point_map[date] = new_point
        merged_points = sorted(point_map.values(), key=lambda x: str(x["date"]))[-365:]

        latest_point_date = str(merged_points[-1]["date"])
        if latest_point_date > date:
            recent_dates = [p.get("date") for p in merged_points[-3:]]
            print(
                f"  ℹ️ 注意：{sku} 最新歷史點位日期 {latest_point_date} 新於本次官網日期 {date}"
                f"（points 尾端：{recent_dates}）"
            )

        # 嚴格符合 Firestore Rules isValidMemoryPriceHistory 的 6 個頂層欄位
        doc_fields = {
            "sku": to_value(sku),
            "label": to_value(str(it.get("label") or it.get("name") or sku).strip()),
            "category": to_value(str(it.get("category") or "").strip()),
            "unit": to_value(str(it.get("unit") or "USD").strip()),
            "updatedAt": to_value(updated_at),
            "points": to_value(merged_points),
        }

        if needs_recreate:
            del_resp = request_with_retry(session, "DELETE", doc_url, headers=headers, timeout=20)
            if not (200 <= del_resp.status_code < 300):
                detail = format_firestore_error(del_resp)
                raise RuntimeError(
                    f"遷移舊格式 memory_price_history/{sku} 刪除失敗 (HTTP {del_resp.status_code})"
                    + (f": {detail}" if detail else "")
                )
            migrated += 1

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

    if migrated:
        print(f"已完成 {migrated} 份舊格式 memory_price_history 文件遷移至嚴格 6 欄位結構")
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
    updated_at = str(payload.get("fetchedAt") or "unknown").strip() or "unknown"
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
        existing_quotes = extract_existing_daily_quotes(fields, p_date)
        needs_recreate = not set(fields.keys()).issubset(ALLOWED_DAILY_KEYS)

        remaining = {}
        removed_skus = []
        for sku_key, entry in existing_quotes.items():
            if sku_key in item_dates_by_sku and item_dates_by_sku[sku_key] != p_date:
                removed_skus.append(sku_key)
            else:
                remaining[sku_key] = entry

        if not removed_skus:
            print(f"  日檔清理：memory_prices_daily/{p_date} 無需移除的本來源 SKU")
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
            if needs_recreate:
                del_resp = request_with_retry(session, "DELETE", daily_url, headers=headers, timeout=20)
                if not (200 <= del_resp.status_code < 300):
                    raise RuntimeError(
                        f"遷移清理日檔 memory_prices_daily/{p_date} 刪除失敗 (HTTP {del_resp.status_code})"
                    )
            remaining_items = [remaining[k] for k in sorted(remaining.keys())]
            doc_fields = {
                "date": to_value(p_date),
                "updatedAt": to_value(updated_at),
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
                detail = format_firestore_error(patch_resp)
                raise RuntimeError(
                    f"更新清理後日檔 memory_prices_daily/{p_date} 失敗 (HTTP {patch_resp.status_code})"
                    + (f": {detail}" if detail else "")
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
        by_date.setdefault(date, {})[sku] = normalize_daily_item(it, fallback_date=date)

    updated_at = str(payload.get("fetchedAt") or "unknown").strip() or "unknown"
    synced_days = 0
    migrated_days = 0

    for date, new_quotes_map in sorted(by_date.items()):
        daily_url = f"{base}/memory_prices_daily/{urllib.parse.quote(date, safe='')}"

        get_resp = request_with_retry(session, "GET", daily_url, headers=headers, timeout=20)
        existing_quotes = {}
        needs_recreate = False
        if get_resp.status_code == 200:
            fields = get_resp.json().get("fields", {})
            existing_quotes = extract_existing_daily_quotes(fields, date)
            if not set(fields.keys()).issubset(ALLOWED_DAILY_KEYS):
                needs_recreate = True
        elif get_resp.status_code == 404:
            existing_quotes = {}
        else:
            detail = format_firestore_error(get_resp)
            raise RuntimeError(
                f"讀取 memory_prices_daily/{date} 失敗 (HTTP {get_resp.status_code})"
                + (f": {detail}" if detail else "")
                + "，為避免覆寫既有日檔已中止同步"
            )

        merged_quotes = dict(existing_quotes)
        merged_quotes.update(new_quotes_map)
        merged_items = [merged_quotes[k] for k in sorted(merged_quotes.keys())]

        # 嚴格符合 Firestore Rules isValidMemoryPriceDaily 的 3 個頂層欄位
        doc_fields = {
            "date": to_value(date),
            "updatedAt": to_value(updated_at),
            "items": to_value(merged_items),
        }

        if needs_recreate:
            del_resp = request_with_retry(session, "DELETE", daily_url, headers=headers, timeout=20)
            if not (200 <= del_resp.status_code < 300):
                detail = format_firestore_error(del_resp)
                raise RuntimeError(
                    f"遷移舊格式 memory_prices_daily/{date} 刪除失敗 (HTTP {del_resp.status_code})"
                    + (f": {detail}" if detail else "")
                )
            migrated_days += 1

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

    if migrated_days:
        print(f"已完成 {migrated_days} 份舊格式 memory_prices_daily 文件遷移至嚴格 3 欄位結構")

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
            detail = format_firestore_error(del_resp)
            raise RuntimeError(
                f"刪除重複文件 memory_price_history/{sku} 失敗 (HTTP {del_resp.status_code})"
                + (f": {detail}" if detail else "")
            )

    dates_to_check = sorted({str(it.get("date") or "").strip() for it in items if it.get("date")})
    updated_at = str(payload.get("fetchedAt") or "unknown").strip() or "unknown"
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
        existing_quotes = extract_existing_daily_quotes(fields, d)
        needs_recreate = not set(fields.keys()).issubset(ALLOWED_DAILY_KEYS)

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
            if needs_recreate:
                del_resp = request_with_retry(session, "DELETE", daily_url, headers=headers, timeout=20)
                if not (200 <= del_resp.status_code < 300):
                    raise RuntimeError(
                        f"遷移日檔 memory_prices_daily/{d} 刪除失敗 (HTTP {del_resp.status_code})"
                    )
            remaining_items = [remaining[k] for k in sorted(remaining.keys())]
            doc_fields = {
                "date": to_value(d),
                "updatedAt": to_value(updated_at),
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
                detail = format_firestore_error(patch_resp)
                raise RuntimeError(
                    f"更新日檔 memory_prices_daily/{d} 移除重複 SKU 失敗 (HTTP {patch_resp.status_code})"
                    + (f": {detail}" if detail else "")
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
