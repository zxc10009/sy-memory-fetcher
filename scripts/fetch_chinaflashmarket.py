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
        "sku": "CFM_LPDDR4X_64GB",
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
    {
        "id": "100249",
        "url": "https://www.chinaflashmarket.com/price/ews/100249",
        "sku": "CFM_OEM_SSD_1TB_SATA",
        "label": "SSD 1TB SATA",
        "use_config_label": True,
        "note": "OEM 品牌廠／工控價格",
        "category": "SSD報價",
        "unit": "USD",
        "source": "chinaflashmarket",
    },
    {
        "id": "100253",
        "url": "https://www.chinaflashmarket.com/price/ews/100253",
        "sku": "CFM_OEM_SSD_2TB_PCIE4",
        "label": "SSD 2TB PCIe 4.0",
        "use_config_label": True,
        "note": "OEM 品牌廠／工控價格",
        "category": "SSD報價",
        "unit": "USD",
        "source": "chinaflashmarket",
    },
    {
        "id": "100245",
        "url": "https://www.chinaflashmarket.com/price/ews/100245",
        "sku": "CFM_CHANNEL_SSD_2TB_PCIE4",
        "label": "SSD 2TB PCIe 4.0",
        "use_config_label": True,
        "note": "批發流通現貨",
        "category": "SSD報價",
        "unit": "USD",
        "source": "chinaflashmarket",
    },
    {
        "id": "100179",
        "url": "https://www.chinaflashmarket.com/price/ews/100179",
        "sku": "CFM_CHANNEL_SSD_480GB_SATA",
        "label": "SSD 480GB SATA",
        "use_config_label": True,
        "note": "批發流通現貨",
        "category": "SSD報價",
        "unit": "USD",
        "source": "chinaflashmarket",
    },
]

CFM_INDEX_URL = "https://www.chinaflashmarket.com/price"
CFM_INDICES = [
    {
        "pane_id": "index-type1",
        "js_var": "data",
        "sku": "CFM_NAND_INDEX",
        "label": "NAND 價格指數",
        "category": "價格指數",
        "unit": "pt",
        "source": "chinaflashmarket",
    },
    {
        "pane_id": "index-type2",
        "js_var": "data1",
        "sku": "CFM_DRAM_INDEX",
        "label": "DRAM 價格指數",
        "category": "價格指數",
        "unit": "pt",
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


def resolve_mmdd_dates(mmdd_list: list, latest_full_date: str) -> list:
    """將圖表中的 MM-DD 日期序列依最新完整日期（YYYY-MM-DD）由後往前反推正確年份（處理跨年）。"""
    latest_dt = datetime.strptime(latest_full_date, "%Y-%m-%d")
    year = latest_dt.year
    prev_month = None
    resolved_rev = []

    for raw in reversed(mmdd_list):
        m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", clean_text(raw))
        if not m:
            resolved_rev.append(None)
            continue
        month, day = int(m.group(1)), int(m.group(2))
        if prev_month is None:
            # 若最後一點月份大於 latest_dt.month（例如 latest 是 1 月、最後一點是 12 月），退回前一年
            if month > latest_dt.month:
                year -= 1
        elif month > prev_month:
            # 由後往前走時月份反而變大，代表跨回了前一年
            year -= 1
        prev_month = month
        try:
            resolved_rev.append(datetime(year, month, day).strftime("%Y-%m-%d"))
        except ValueError:
            resolved_rev.append(None)

    resolved_rev.reverse()
    return resolved_rev


def parse_cfm_product(html: str, product_cfg: dict) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    info_box = soup.select_one(".topprice-info")
    if not info_box:
        raise RuntimeError(f"找不到 {product_cfg['url']} 的報價區塊 (.topprice-info)")

    h1 = info_box.select_one("h1")
    if product_cfg.get("use_config_label"):
        base_label = clean_text(product_cfg["label"])
    else:
        base_label = clean_text(h1.get_text(" ", strip=True)) if h1 else product_cfg["label"]
    note = clean_text(product_cfg.get("note") or "")
    label = f"{base_label}（{note}）" if note else base_label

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

    item = {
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
    if note:
        item["note"] = note
    return item


def parse_cfm_indices(html: str, index_configs: list = None, url: str = CFM_INDEX_URL) -> list:
    """解析 https://www.chinaflashmarket.com/price 的 NAND 與 DRAM 價格指數（以整數保存，含歷史走勢）。"""
    configs = index_configs if index_configs is not None else CFM_INDICES
    soup = BeautifulSoup(html, "html.parser")
    results = []

    for cfg in configs:
        pane = soup.select_one(f"#{cfg['pane_id']}")
        if not pane:
            raise RuntimeError(f"找不到 CFM 指數區塊 #{cfg['pane_id']} ({cfg['sku']})")

        b_el = pane.select_one(".index-info b")
        header_val = parse_float(b_el.get_text(" ", strip=True)) if b_el else None

        time_el = pane.select_one(".index-info .time span")
        time_txt = clean_text(time_el.get_text(" ", strip=True)) if time_el else ""
        date_match = re.search(r"(\d{4}-\d{2}-\d{2})", time_txt)
        if not date_match:
            raise RuntimeError(f"無法解析 {cfg['sku']} 更新日期：{time_txt!r}")
        quote_date = date_match.group(1)

        info_text = clean_text(pane.select_one(".index-info").get_text(" ", strip=True))
        pct_match = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", info_text)
        change_pct = float(pct_match.group(1)) if pct_match else None

        # 解析嵌入的圖表陣列 var data = [...] / var data1 = [...]
        js_match = re.search(rf"\bvar\s+{re.escape(cfg['js_var'])}\s*=\s*(\[.*?\])\s*;", html, re.DOTALL)
        history_map = {}
        raw_prev = None
        if js_match:
            raw_series = json.loads(js_match.group(1))
            mmdd_list = [str(row.get("date") or "") for row in raw_series]
            full_dates = resolve_mmdd_dates(mmdd_list, quote_date)
            for row, full_d in zip(raw_series, full_dates):
                raw_idx = parse_float(str(row.get("index")))
                if not full_d or raw_idx is None or raw_idx <= 0:
                    continue
                int_val = int(round(raw_idx))
                pt_chg = None
                if raw_prev is not None and raw_prev > 0:
                    pt_chg = round((raw_idx - raw_prev) / raw_prev * 100.0, 2)
                history_map[full_d] = {
                    "date": full_d,
                    "avg": int_val,
                    "low": None,
                    "high": None,
                    "changePct": pt_chg,
                    "unit": cfg["unit"],
                    "sku": cfg["sku"],
                    "source": cfg["source"],
                }
                raw_prev = raw_idx

        if header_val is not None and header_val > 0:
            latest_int = int(round(header_val))
        elif quote_date in history_map:
            latest_int = history_map[quote_date]["avg"]
        else:
            raise RuntimeError(f"無法解析 {cfg['sku']} 的有效指數值")

        history_map[quote_date] = {
            "date": quote_date,
            "avg": latest_int,
            "low": None,
            "high": None,
            "changePct": change_pct if change_pct is not None else history_map.get(quote_date, {}).get("changePct"),
            "unit": cfg["unit"],
            "sku": cfg["sku"],
            "source": cfg["source"],
        }

        history_points = [history_map[d] for d in sorted(history_map.keys())]
        results.append({
            "sku": cfg["sku"],
            "label": cfg["label"],
            "category": cfg["category"],
            "unit": cfg["unit"],
            "avg": latest_int,
            "high": None,
            "low": None,
            "changePct": history_map[quote_date]["changePct"],
            "date": quote_date,
            "source": cfg["source"],
            "url": url,
            "historyPoints": history_points,
        })

    return results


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
    default_expected = len(CFM_PRODUCTS) + len(CFM_INDICES)
    min_expected = int(os.environ.get("CFM_MIN_EXPECTED_ITEMS", str(default_expected)))
    tw_now = datetime.now(timezone(timedelta(hours=8)))

    items = []
    for idx, cfg in enumerate(CFM_PRODUCTS):
        if idx > 0:
            time.sleep(0.5)
        html = fetch_html(cfg["url"])
        items.append(parse_cfm_product(html, cfg))

    time.sleep(0.5)
    index_html = fetch_html(CFM_INDEX_URL)
    items.extend(parse_cfm_indices(index_html))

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
    print(f"成功抓取 CFM {len(items)} 筆報價與指數：{summary}，已原子寫入 {out_path}")


if __name__ == "__main__":
    main()
