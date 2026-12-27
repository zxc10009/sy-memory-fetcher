import json
import os
import time
import urllib.parse
import requests

DEFAULT_MIN_EXPECTED_ITEMS = 18
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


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
    }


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
) -> int:
    updated = 0
    for it in items:
        sku = str(it["sku"]).strip()
        date = str(it["date"]).strip()
        doc_url = f"{base}/memory_price_history/{urllib.parse.quote(sku, safe='')}"

        get_resp = request_with_retry(session, "GET", doc_url, headers=headers, timeout=20)
        existing_points = []
        existing_date = None
        existing_avg = None

        if get_resp.status_code == 200:
            fields = get_resp.json().get("fields", {})
            if "points" in fields:
                existing_points = from_value(fields["points"]) or []
            if "date" in fields:
                existing_date = from_value(fields["date"])
            if "avg" in fields:
                existing_avg = from_value(fields["avg"])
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
            "unit": it.get("unit", "USD"),
            "sku": sku,
        }
        point_map = {
            str(p.get("date")): p
            for p in existing_points
            if isinstance(p, dict) and p.get("date")
        }
        point_map[date] = new_point
        merged_points = sorted(point_map.values(), key=lambda x: str(x["date"]))[-365:]

        # 頂層最新價格維持以最新日期為準，避免較舊資料往回覆寫
        latest_point = merged_points[-1]
        top_date = str(latest_point["date"])
        top_avg = latest_point.get("avg")
        if existing_date and str(existing_date) > top_date and existing_avg is not None:
            top_date = str(existing_date)
            top_avg = existing_avg

        doc_fields = {
            "sku": to_value(sku),
            "label": to_value(it.get("label") or it.get("name") or sku),
            "category": to_value(it.get("category") or ""),
            "unit": to_value(it.get("unit") or "USD"),
            "avg": to_value(top_avg),
            "date": to_value(top_date),
            "source": to_value("dramexchange"),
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
            raise RuntimeError(
                f"寫入 memory_price_history/{sku} 失敗 (HTTP {patch_resp.status_code})"
            )
        updated += 1

    return updated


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
            "date": date,
        }

    fetched_at = payload.get("fetchedAt") or ""
    synced_days = 0
    for date, new_quotes_map in sorted(by_date.items()):
        daily_url = f"{base}/memory_prices_daily/{urllib.parse.quote(date, safe='')}"

        get_resp = request_with_retry(session, "GET", daily_url, headers=headers, timeout=20)
        existing_quotes = {}
        if get_resp.status_code == 200:
            fields = get_resp.json().get("fields", {})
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

        doc_fields = {
            "date": to_value(date),
            "source": to_value("dramexchange"),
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
            raise RuntimeError(
                f"寫入 memory_prices_daily/{date} 失敗 (HTTP {resp.status_code})"
            )
        synced_days += 1

    return synced_days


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

        updated = sync_price_history(session, base, headers, payload, items)
        synced_days = sync_daily_snapshot(session, base, headers, payload, items)

    print(
        f"已同步 {updated} 筆歷史報價至 memory_price_history，"
        f"並合併更新 {synced_days} 份日檔至 memory_prices_daily ({cfg['database_id']})"
    )


if __name__ == "__main__":
    main()
