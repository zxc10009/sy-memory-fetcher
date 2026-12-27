import json
import os
import urllib.parse
import requests

API_KEY = os.environ["FIREBASE_API_KEY"]
EMAIL = os.environ["FIREBASE_EMAIL"]
PASSWORD = os.environ["FIREBASE_PASSWORD"]
PROJECT_ID = os.environ.get("FIREBASE_PROJECT_ID", "genial-landing-3f6vf")
DATABASE_ID = os.environ.get(
    "FIREBASE_DATABASE_ID",
    "ai-studio-56c559bc-2aee-4df2-ba56-c9caaf1350e4",
)
JSON_PATH = os.environ.get("DRAMEX_JSON_PATH", "output/dramexchange_latest.json")


def sign_in() -> str:
    url = f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={API_KEY}"
    resp = requests.post(
        url,
        json={"email": EMAIL, "password": PASSWORD, "returnSecureToken": True},
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json()["idToken"]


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


def sync_daily_snapshot(base: str, headers: dict, payload: dict, items: list):
    # 依日期分組，避免單批跨日或同日重跑產生多餘文件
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
    for date, quotes_map in sorted(by_date.items()):
        daily_url = f"{base}/memory_prices_daily/{urllib.parse.quote(date, safe='')}"
        doc_fields = {
            "date": to_value(date),
            "source": to_value("dramexchange"),
            "updatedAt": to_value(fetched_at),
            "count": to_value(len(quotes_map)),
            "quotes": to_value(quotes_map),
            "items": to_value(list(quotes_map.values())),
        }
        resp = requests.patch(
            daily_url,
            headers=headers,
            json={"fields": doc_fields},
            timeout=20,
        )
        resp.raise_for_status()
        synced_days += 1

    return synced_days


def main():
    with open(JSON_PATH, "r", encoding="utf-8") as f:
        payload = json.load(f)

    items = payload.get("items") or []
    if not items:
        print("沒有可寫入的 items，略過")
        return

    id_token = sign_in()
    headers = {
        "Authorization": f"Bearer {id_token}",
        "Content-Type": "application/json",
    }
    base = (
        f"https://firestore.googleapis.com/v1/projects/{PROJECT_ID}"
        f"/databases/{DATABASE_ID}/documents"
    )

    updated = 0
    for it in items:
        sku = str(it.get("sku") or "").strip()
        date = str(it.get("date") or "").strip()
        if not sku or not date:
            continue

        doc_url = f"{base}/memory_price_history/{urllib.parse.quote(sku, safe='')}"
        existing_points = []
        get_resp = requests.get(doc_url, headers=headers, timeout=20)
        if get_resp.status_code == 200:
            fields = get_resp.json().get("fields", {})
            if "points" in fields:
                existing_points = from_value(fields["points"]) or []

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

        doc_fields = {
            "sku": to_value(sku),
            "label": to_value(it.get("label") or it.get("name") or sku),
            "category": to_value(it.get("category") or ""),
            "unit": to_value(it.get("unit") or "USD"),
            "avg": to_value(it.get("avg")),
            "date": to_value(date),
            "source": to_value("dramexchange"),
            "updatedAt": to_value(payload.get("fetchedAt") or ""),
            "points": to_value(merged_points),
        }

        patch_resp = requests.patch(
            doc_url,
            headers=headers,
            json={"fields": doc_fields},
            timeout=20,
        )
        patch_resp.raise_for_status()
        updated += 1

    synced_days = sync_daily_snapshot(base, headers, payload, items)
    print(
        f"已同步 {updated} 筆歷史報價至 memory_price_history，"
        f"並更新 {synced_days} 份日檔至 memory_prices_daily ({DATABASE_ID})"
    )


if __name__ == "__main__":
    main()
