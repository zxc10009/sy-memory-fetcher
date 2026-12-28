import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

CFM_PRODUCTS = [
    {
        "id": "100229",
        "url": "https://www.chinaflashmarket.com/price/ews/100229",
        "sku": "DRAMEX_LPDDR4X_64GB",
        "label": "LPDDR4X 64Gb",
        "category": "行動記憶體",
        "unit": "USD",
        "source": "chinaflashmarket",
    },
    {
        "id": "100324",
        "url": "https://www.chinaflashmarket.com/price/ews/100324",
        "sku": "DRAMEX_LPDDR5X_128GB",
        "label": "LPDDR5X 128Gb",
        "category": "行動記憶體",
        "unit": "USD",
        "source": "chinaflashmarket",
    },
]


def clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def parse_float(s: str) -> Optional[float]:
    cleaned = clean_text(s).replace("$", "").replace("¥", "").replace(",", "").replace("%", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return None


def fetch_html(url: str, retries: int = 3, timeout: int = 25, backoff: float = 2.0) -> str:
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout)
            if resp.status_code in RETRYABLE_STATUS_CODES:
                raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
            resp.raise_for_status()
            if len(resp.text.strip()) < 500:
                raise RuntimeError(f"目標網頁回應內容異常過短 ({len(resp.text)} bytes)")
            return resp.text
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                sleep_sec = backoff * attempt
                print(f"CFM 抓取失敗 (第 {attempt}/{retries} 次)：{exc}，{sleep_sec:.1f} 秒後重試...")
                time.sleep(sleep_sec)
    raise RuntimeError(f"連續 {retries} 次抓取 {url} 失敗：{last_err}") from last_err


def parse_cfm_product(html: str, product_cfg: dict) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    info_box = soup.select_one(".topprice-info")
    if not info_box:
        raise RuntimeError(f"找不到 {product_cfg['url']} 的報價區塊 (.topprice-info)")

    h1 = info_box.select_one("h1")
    label = clean_text(h1.get_text(" ", strip=True)) if h1 else product_cfg["label"]

    price_el = info_box.select_one(".n-price")
    avg = parse_float(price_el.get_text(" ", strip=True)) if price_el else None
    if avg is None or avg <= 0:
        raise RuntimeError(f"無法解析 {label} 的有效報價")

    date_el = info_box.select_one(".new-price p.l-gray")
    date_text = clean_text(date_el.get_text(" ", strip=True)) if date_el else ""
    date_match = re.search(r"(\d{4}-\d{2}-\d{2})", date_text)
    if not date_match:
        raise RuntimeError(f"無法解析 {label} 的更新日期：{date_text!r}")
    quote_date = date_match.group(1)

    metrics = {}
    for dl in info_box.select("dl"):
        dt = dl.select_one("dt")
        dd = dl.select_one("dd")
        if not dt or not dd:
            continue
        key = clean_text(dt.get_text(" ", strip=True)).rstrip("：:")
        val = parse_float(dd.get_text(" ", strip=True))
        metrics[key] = val

    change_val = metrics.get("涨跌额")
    change_pct = metrics.get("涨跌幅")
    prev_avg = metrics.get("上周价")
    high_val = metrics.get("周高点")
    low_val = metrics.get("周低点")

    # 解析頁面內近半年歷史表格（每個 <td> 含 <i>日期</i> <b>周低點</b> <strong>周高點</strong> <span>本週價</span>）
    raw_history = {}
    for td in soup.select("table td"):
        i_el = td.find("i")
        b_el = td.find("b")
        strong_el = td.find("strong")
        span_el = td.find("span")
        if not (i_el and b_el and strong_el and span_el):
            continue
        pt_date_txt = clean_text(i_el.get_text(" ", strip=True))
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", pt_date_txt):
            continue
        pt_low = parse_float(b_el.get_text(" ", strip=True))
        pt_high = parse_float(strong_el.get_text(" ", strip=True))
        pt_avg = parse_float(span_el.get_text(" ", strip=True))
        if pt_avg is None or pt_avg <= 0:
            continue
        raw_history[pt_date_txt] = {
            "date": pt_date_txt,
            "avg": pt_avg,
            "low": pt_low,
            "high": pt_high,
            "unit": product_cfg["unit"],
            "sku": product_cfg["sku"],
            "source": product_cfg["source"],
        }

    # 確保最新頂部報價一定在歷史點位中
    raw_history[quote_date] = {
        "date": quote_date,
        "avg": avg,
        "low": low_val,
        "high": high_val,
        "changePct": change_pct,
        "unit": product_cfg["unit"],
        "sku": product_cfg["sku"],
        "source": product_cfg["source"],
    }

    sorted_dates = sorted(raw_history.keys())
    history_points = []
    prev_point_avg = None
    for d in sorted_dates:
        pt = dict(raw_history[d])
        if pt.get("changePct") is None and prev_point_avg is not None and prev_point_avg > 0:
            pt["changePct"] = round((pt["avg"] - prev_point_avg) / prev_point_avg * 100.0, 2)
        history_points.append(pt)
        prev_point_avg = pt["avg"]

    return {
        "sku": product_cfg["sku"],
        "label": label,
        "category": product_cfg["category"],
        "unit": product_cfg["unit"],
        "avg": avg,
        "high": high_val,
        "low": low_val,
        "prevAvg": prev_avg,
        "changeVal": change_val,
        "changePct": change_pct,
        "date": quote_date,
        "source": product_cfg["source"],
        "url": product_cfg["url"],
        "historyPoints": history_points,
    }


def write_json_atomic(out_path: str, payload: dict) -> None:
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{out_path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        with open(tmp_path, "r", encoding="utf-8") as f:
            verified = json.load(f)
        if not isinstance(verified.get("items"), list) or len(verified["items"]) != payload["count"]:
            raise RuntimeError("CFM 暫存 JSON 驗證失敗，取消取代舊檔")
        os.replace(tmp_path, out_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def main():
    out_path = os.environ.get("CFM_JSON_PATH", "output/chinaflashmarket_latest.json")
    min_expected = int(os.environ.get("CFM_MIN_EXPECTED_ITEMS", str(len(CFM_PRODUCTS))))
    tw_now = datetime.now(timezone(timedelta(hours=8)))

    items = []
    for idx, cfg in enumerate(CFM_PRODUCTS):
        if idx > 0:
            time.sleep(0.5)
        html = fetch_html(cfg["url"])
        items.append(parse_cfm_product(html, cfg))

    if len(items) < min_expected:
        raise RuntimeError(
            f"CFM 抓取筆數不足：僅取得 {len(items)} 筆（最低門檻 {min_expected} 筆），已保留舊資料不覆寫"
        )

    unique_dates = sorted({it["date"] for it in items})
    output = {
        "source": "chinaflashmarket",
        "fetchedAt": tw_now.strftime("%Y-%m-%d %H:%M:%S"),
        "date": unique_dates[-1] if unique_dates else tw_now.strftime("%Y-%m-%d"),
        "count": len(items),
        "items": items,
    }

    write_json_atomic(out_path, output)
    summary = ", ".join(
        f"{it['sku']}={it['avg']} ({it['date']}, 歷史 {len(it.get('historyPoints') or [])} 筆)"
        for it in items
    )
    print(f"成功抓取 CFM {len(items)} 筆報價：{summary}，已原子寫入 {out_path}")


if __name__ == "__main__":
    main()
