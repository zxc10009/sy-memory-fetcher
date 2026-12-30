import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))

import fetch_chinaflashmarket as cfm_fetcher
import fetch_dramexchange as fetcher
import sync_firestore as syncer


def make_sample_html(num_skus: int = 23, zero_avg_first: bool = False) -> str:
    rows = []
    sku_names = list(fetcher.SKU_MAP.keys())[:num_skus]
    for idx, name in enumerate(sku_names):
        avg = "0.0" if (zero_avg_first and idx == 0) else f"{10.5 + idx:.3f}"
        rows.append(
            f"<tr><td>{name}</td><td>20.0</td><td>5.0</td><td>20.0</td><td>5.0</td><td>{avg}</td><td>0.5%</td></tr>"
        )
    return (
        "<html><body>"
        "<div>DRAM Spot Price Last Update: Dec.24 2026 18:10 (GMT+8)</div>"
        "<div>Module Spot Price Last Update: Dec.14 2026 14:40</div>"
        "<div>Flash Spot Price Last Update: Dec.14 2026 14:40</div>"
        "<div>GDDR Spot Price Last Update: Dec.14 2026 14:40</div>"
        "<div>Wafer Spot Price Last Update: Dec.14 2026 14:40</div>"
        "<div>Memory Card Price Last Update: Dec.14 2026 14:40</div>"
        f"<table>{''.join(rows)}</table>"
        + ("<!-- padding -->" * 40)
        + "</body></html>"
    )


class TestFetchDramexchange(unittest.TestCase):
    def test_parse_last_update_date_year_rollover(self):
        jan_2027 = datetime(2027, 1, 2, 10, 0, tzinfo=timezone(timedelta(hours=8)))
        self.assertEqual(
            fetcher.parse_last_update_date("Last Update: Dec.24 18:10", jan_2027),
            "2026-12-24",
        )
        self.assertEqual(
            fetcher.parse_last_update_date("Last Update: Dec.24 2026 18:10", jan_2027),
            "2026-12-24",
        )
        self.assertEqual(
            fetcher.parse_last_update_date("Last Update: Jan.02 18:10", jan_2027),
            "2027-01-02",
        )

    def test_parse_snapshot_rejects_below_threshold(self):
        tw_now = datetime(2026, 12, 28, 18, 30, tzinfo=timezone(timedelta(hours=8)))
        html = make_sample_html(num_skus=10)
        with self.assertRaises(RuntimeError) as ctx:
            fetcher.parse_snapshot(html, tw_now, min_expected_items=18)
        self.assertIn("抓取筆數不足", str(ctx.exception))

    def test_parse_snapshot_accepts_threshold_and_skips_zero_avg(self):
        tw_now = datetime(2026, 12, 28, 18, 30, tzinfo=timezone(timedelta(hours=8)))
        html = make_sample_html(num_skus=19, zero_avg_first=True)
        result = fetcher.parse_snapshot(html, tw_now, min_expected_items=18)
        self.assertEqual(result["count"], 18)
        self.assertEqual(len(result["items"]), 18)

    def test_failed_fetch_does_not_overwrite_existing_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "dramexchange_latest.json")
            original = {"count": 23, "items": [{"sku": "OLD"}]}
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(original, f)

            with patch.dict(
                os.environ,
                {"DRAMEX_JSON_PATH": out_path, "MIN_EXPECTED_ITEMS": "18"},
                clear=False,
            ), patch.object(fetcher, "fetch_html", return_value=make_sample_html(num_skus=5)):
                with self.assertRaises(RuntimeError):
                    fetcher.main()

            with open(out_path, "r", encoding="utf-8") as f:
                preserved = json.load(f)
            self.assertEqual(preserved, original)
            self.assertFalse(os.path.exists(f"{out_path}.tmp"))


class TestSyncFirestore(unittest.TestCase):
    def test_load_config_requires_project_and_database_env(self):
        env = {
            "FIREBASE_API_KEY": "fake-key",
            "FIREBASE_EMAIL": "a@b.com",
            "FIREBASE_PASSWORD": "pw",
        }
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                syncer.load_config()
            self.assertIn("FIREBASE_PROJECT_ID", str(ctx.exception))
            self.assertIn("FIREBASE_DATABASE_ID", str(ctx.exception))

    def test_sign_in_masks_api_key_on_connection_error(self):
        session = MagicMock()
        session.request.side_effect = syncer.requests.ConnectionError(
            "Failed url https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key=SECRET_KEY_123"
        )
        with patch.object(syncer.time, "sleep", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                syncer.sign_in(session, "SECRET_KEY_123", "a@b.com", "pw")
        self.assertNotIn("SECRET_KEY_123", str(ctx.exception))

    def test_validate_items_rejects_too_few(self):
        with self.assertRaises(RuntimeError):
            syncer.validate_items([], min_expected_items=18)
        with self.assertRaises(RuntimeError):
            syncer.validate_items([{"sku": "A", "date": "2026-12-24", "avg": 0}], min_expected_items=1)

    def test_price_history_aborts_on_get_500_without_patching(self):
        session = MagicMock()
        resp_500 = MagicMock(status_code=500)
        session.request.return_value = resp_500

        items = [{"sku": "DRAMEX_DDR5_16GB", "date": "2026-12-24", "avg": 50.0, "low": 40.0, "high": 60.0}]
        with patch.object(syncer.time, "sleep", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                syncer.sync_price_history(session, "https://example.test", {}, {"fetchedAt": "2026-12-28 00:00:00"}, items)
        self.assertIn("HTTP 500", str(ctx.exception))
        # 確認沒有任何 PATCH 呼叫
        methods = [call.args[0] for call in session.request.call_args_list]
        self.assertEqual(set(methods), {"GET"})

    def test_price_history_migrates_legacy_keys_and_writes_strict_6_fields(self):
        session = MagicMock()
        existing_doc = {
            "fields": {
                "date": syncer.to_value("2026-12-25"),
                "avg": syncer.to_value(55.0),
                "points": syncer.to_value([
                    {"date": "2026-12-25", "avg": 55.0, "low": 50.0, "high": 60.0, "unit": "USD", "sku": "DRAMEX_DDR5_16GB"}
                ]),
            }
        }
        get_resp = MagicMock(status_code=200)
        get_resp.json.return_value = existing_doc
        del_resp = MagicMock(status_code=200)
        patch_resp = MagicMock(status_code=200)
        session.request.side_effect = [get_resp, del_resp, patch_resp]

        items = [{"sku": "DRAMEX_DDR5_16GB", "label": "DDR5 16Gb", "category": "晶粒現貨", "unit": "USD", "date": "2026-12-24", "avg": 49.0, "low": 40.0, "high": 55.0}]
        updated = syncer.sync_price_history(session, "https://example.test", {}, {"fetchedAt": "2026-12-28 00:00:00"}, items)
        self.assertEqual(updated, 1)

        self.assertEqual([c.args[0] for c in session.request.call_args_list], ["GET", "DELETE", "PATCH"])
        fields = session.request.call_args_list[2].kwargs["json"]["fields"]
        self.assertEqual(set(fields.keys()), syncer.ALLOWED_HISTORY_KEYS)
        pts = syncer.from_value(fields["points"])
        self.assertEqual([p["date"] for p in pts], ["2026-12-24", "2026-12-25"])

    def test_daily_snapshot_merges_existing_and_writes_strict_3_fields(self):
        session = MagicMock()
        existing_daily_doc = {
            "fields": {
                "date": syncer.to_value("2026-12-14"),
                "updatedAt": syncer.to_value("2026-12-28 00:00:00"),
                "items": syncer.to_value([
                    {
                        "sku": "DRAMEX_DDR5_16GB",
                        "label": "DDR5 16Gb",
                        "category": "晶粒現貨",
                        "unit": "USD",
                        "avg": 48.0,
                        "changePct": 0.0,
                        "low": 34.0,
                        "high": 60.0,
                        "date": "2026-12-14",
                    }
                ]),
            }
        }
        get_resp = MagicMock(status_code=200)
        get_resp.json.return_value = existing_daily_doc
        patch_resp = MagicMock(status_code=200)
        session.request.side_effect = [get_resp, patch_resp]

        items = [{
            "sku": "DRAMEX_MICROSD_16GB",
            "label": "MicroSD 16GB",
            "category": "記憶卡",
            "unit": "USD",
            "avg": 2.05,
            "low": 1.7,
            "high": 2.4,
            "changePct": -3.7,
            "date": "2026-12-14",
            "source": "dramexchange",
        }]
        synced = syncer.sync_daily_snapshot(session, "https://example.test", {}, {"fetchedAt": "2026-12-28 00:00:00"}, items)
        self.assertEqual(synced, 1)

        self.assertEqual([c.args[0] for c in session.request.call_args_list], ["GET", "PATCH"])
        fields = session.request.call_args_list[1].kwargs["json"]["fields"]
        self.assertEqual(set(fields.keys()), syncer.ALLOWED_DAILY_KEYS)
        out_items = syncer.from_value(fields["items"])
        by_sku = {x["sku"]: x for x in out_items}
        self.assertIn("DRAMEX_DDR5_16GB", by_sku)
        self.assertIn("DRAMEX_MICROSD_16GB", by_sku)
        self.assertEqual(by_sku["DRAMEX_MICROSD_16GB"]["changePct"], -3.7)
        self.assertEqual(by_sku["DRAMEX_MICROSD_16GB"]["source"], "dramexchange")

    def test_price_history_prune_dates_unblocks_newer_real_quote(self):
        session = MagicMock()
        existing_doc = {
            "fields": {
                "sku": syncer.to_value("DRAMEX_DDR5_UDIMM_16GB"),
                "label": syncer.to_value("DDR5 UDIMM 16GB"),
                "category": syncer.to_value("模組報價"),
                "unit": syncer.to_value("USD"),
                "updatedAt": syncer.to_value("2026-12-27 21:00:00"),
                "points": syncer.to_value([
                    {"date": "2026-12-14", "avg": 243.6, "low": 225.0, "high": 278.0, "unit": "USD", "sku": "DRAMEX_DDR5_UDIMM_16GB"},
                    {"date": "2026-12-27", "avg": 243.6, "low": 225.0, "high": 278.0, "unit": "USD", "sku": "DRAMEX_DDR5_UDIMM_16GB"},
                ]),
            }
        }
        get_resp = MagicMock(status_code=200)
        get_resp.json.return_value = existing_doc
        patch_resp = MagicMock(status_code=200)
        session.request.side_effect = [get_resp, patch_resp]

        items = [{
            "sku": "DRAMEX_DDR5_UDIMM_16GB",
            "label": "DDR5 UDIMM 16GB",
            "category": "模組報價",
            "unit": "USD",
            "date": "2026-12-21",
            "avg": 243.267,
            "low": 225.0,
            "high": 276.0,
            "changePct": -0.14,
            "source": "dramexchange",
        }]
        updated = syncer.sync_price_history(
            session, "https://example.test", {}, {"fetchedAt": "2026-12-28 20:00:00"},
            items, prune_dates={"2026-12-27"},
        )
        self.assertEqual(updated, 1)

        fields = session.request.call_args_list[1].kwargs["json"]["fields"]
        self.assertEqual(set(fields.keys()), syncer.ALLOWED_HISTORY_KEYS)
        pts = syncer.from_value(fields["points"])
        self.assertEqual([p["date"] for p in pts], ["2026-12-14", "2026-12-21"])
        self.assertEqual(pts[-1]["avg"], 243.267)
        self.assertEqual(pts[-1]["changePct"], -0.14)

    def test_prune_daily_snapshots_preserves_other_sources_and_migrates_legacy(self):
        session = MagicMock()
        existing_daily_doc = {
            "fields": {
                "source": syncer.to_value("mixed"),
                "quotes": syncer.to_value({
                    "DRAMEX_DDR5_UDIMM_16GB": {"sku": "DRAMEX_DDR5_UDIMM_16GB", "avg": 243.6, "date": "2026-12-27"},
                    "OTHER_SOURCE_SKU": {"sku": "OTHER_SOURCE_SKU", "avg": 99.0, "category": "行動記憶體", "date": "2026-12-27"},
                }),
            }
        }
        get_resp = MagicMock(status_code=200)
        get_resp.json.return_value = existing_daily_doc
        del_resp = MagicMock(status_code=200)
        patch_resp = MagicMock(status_code=200)
        session.request.side_effect = [get_resp, del_resp, patch_resp]

        items = [{"sku": "DRAMEX_DDR5_UDIMM_16GB", "date": "2026-12-21", "avg": 243.267}]
        cleaned = syncer.prune_daily_snapshots(
            session, "https://example.test", {}, {"fetchedAt": "2026-12-28 20:00:00"},
            items, prune_dates={"2026-12-27"},
        )
        self.assertEqual(cleaned, 1)
        self.assertEqual([c.args[0] for c in session.request.call_args_list], ["GET", "DELETE", "PATCH"])
        fields = session.request.call_args_list[2].kwargs["json"]["fields"]
        self.assertEqual(set(fields.keys()), syncer.ALLOWED_DAILY_KEYS)
        skus = [x["sku"] for x in syncer.from_value(fields["items"])]
        self.assertNotIn("DRAMEX_DDR5_UDIMM_16GB", skus)
        self.assertIn("OTHER_SOURCE_SKU", skus)

    def test_daily_snapshot_aborts_on_get_error(self):
        session = MagicMock()
        session.request.return_value = MagicMock(status_code=503)
        items = [{"sku": "DRAMEX_MICROSD_16GB", "date": "2026-12-14", "avg": 2.05}]
        with patch.object(syncer.time, "sleep", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                syncer.sync_daily_snapshot(session, "https://example.test", {}, {}, items)
        self.assertIn("HTTP 503", str(ctx.exception))
        methods = [call.args[0] for call in session.request.call_args_list]
        self.assertEqual(set(methods), {"GET"})

    def test_price_history_backfills_history_points(self):
        session = MagicMock()
        get_resp = MagicMock(status_code=404)
        patch_resp = MagicMock(status_code=200)
        session.request.side_effect = [get_resp, patch_resp]

        items = [{
            "sku": "CFM_LPDDR4X_64GB",
            "label": "LPDDR4X 64Gb",
            "category": "行動記憶體",
            "unit": "USD",
            "date": "2026-12-22",
            "avg": 84.0,
            "low": 82.0,
            "high": 86.0,
            "changePct": 0.0,
            "source": "chinaflashmarket",
            "historyPoints": [
                {"date": "2026-12-08", "avg": 86.0, "low": 84.0, "high": 88.0, "changePct": -2.27},
                {"date": "2026-12-15", "avg": 84.0, "low": 82.0, "high": 86.0, "changePct": -2.33},
                {"date": "2026-12-22", "avg": 84.0, "low": 82.0, "high": 86.0, "changePct": 0.0},
            ],
        }]
        updated = syncer.sync_price_history(
            session, "https://example.test", {}, {"fetchedAt": "2026-12-28 20:10:00"}, items
        )
        self.assertEqual(updated, 1)
        fields = session.request.call_args_list[1].kwargs["json"]["fields"]
        self.assertEqual(set(fields.keys()), syncer.ALLOWED_HISTORY_KEYS)
        self.assertEqual(syncer.from_value(fields["category"]), "行動記憶體")
        pts = syncer.from_value(fields["points"])
        self.assertEqual([p["date"] for p in pts], ["2026-12-08", "2026-12-15", "2026-12-22"])
        self.assertEqual(pts[-1]["source"], "chinaflashmarket")


class TestFetchChinaFlashMarket(unittest.TestCase):
    SAMPLE_HTML = """
    <html><body>
      <div class="topprice-info white-box">
        <h1>LPDDR4X 64Gb</h1>
        <div class="new-price">
          <h3><span class="n-price">$84.00</span></h3>
          <p class="l-gray">2026-12-22 11:00</p>
        </div>
        <div class="change">
          <dl><dt>涨跌额：</dt><dd><span>0.00</span></dd></dl>
          <dl><dt>涨跌幅：</dt><dd><span>0.00%</span></dd></dl>
          <dl><dt>上周价：</dt><dd><span>84.00</span></dd></dl>
          <dl><dt>周高点：</dt><dd><span>86.00</span></dd></dl>
          <dl><dt>周低点：</dt><dd><span>82.00</span></dd></dl>
        </div>
      </div>
      <table>
        <tr>
          <td><i>2026-12-22</i><b>82.00</b><strong>86.00</strong><span>84.00</span></td>
          <td><i>2026-12-15</i><b>82.00</b><strong>86.00</strong><span>84.00</span></td>
          <td><i>2026-12-08</i><b>84.00</b><strong>88.00</strong><span>86.00</span></td>
        </tr>
      </table>
    </body></html>
    """

    def test_parse_cfm_product_and_history(self):
        cfg = cfm_fetcher.CFM_PRODUCTS[0]
        item = cfm_fetcher.parse_cfm_product(self.SAMPLE_HTML, cfg)
        self.assertEqual(item["sku"], "CFM_LPDDR4X_64GB")
        self.assertEqual(item["category"], "行動記憶體")
        self.assertEqual(item["avg"], 84.0)
        self.assertEqual(item["high"], 86.0)
        self.assertEqual(item["low"], 82.0)
        self.assertEqual(item["changePct"], 0.0)
        self.assertEqual(item["date"], "2026-12-22")
        self.assertEqual(len(item["historyPoints"]), 3)
        self.assertEqual(item["historyPoints"][0]["date"], "2026-12-08")
        self.assertEqual(item["historyPoints"][1]["changePct"], -2.33)
        self.assertEqual(item["historyPoints"][2]["changePct"], 0.0)

    def test_cfm_products_config_contains_expected_skus(self):
        skus = [p["sku"] for p in cfm_fetcher.CFM_PRODUCTS]
        self.assertIn("CFM_LPDDR4X_64GB", skus)
        self.assertIn("DRAMEX_LPDDR5X_128GB", skus)
        self.assertIn("CFM_OEM_SSD_1TB_SATA", skus)
        self.assertIn("CFM_OEM_SSD_2TB_PCIE4", skus)
        self.assertIn("CFM_CHANNEL_SSD_2TB_PCIE4", skus)
        self.assertIn("CFM_CHANNEL_SSD_480GB_SATA", skus)
        for p in cfm_fetcher.CFM_PRODUCTS:
            if p["sku"].startswith("CFM_OEM_SSD_"):
                self.assertEqual(p["note"], "OEM 品牌廠／工控價格")
                self.assertEqual(p["category"], "SSD報價")
                self.assertTrue(p.get("use_config_label"))
                self.assertFalse(p["label"].startswith("OEM "))
            elif p["sku"].startswith("CFM_CHANNEL_SSD_"):
                self.assertEqual(p["note"], "批發流通現貨")
                self.assertEqual(p["category"], "SSD報價")
                self.assertTrue(p.get("use_config_label"))
                self.assertFalse(p["label"].startswith("Channel "))
        idx_skus = [i["sku"] for i in cfm_fetcher.CFM_INDICES]
        self.assertEqual(idx_skus, ["CFM_NAND_INDEX", "CFM_DRAM_INDEX"])

    def test_parse_cfm_product_appends_note_to_label(self):
        cfg = {
            "id": "100249",
            "url": "https://www.chinaflashmarket.com/price/ews/100249",
            "sku": "CFM_OEM_SSD_1TB_SATA",
            "label": "SSD 1TB SATA",
            "use_config_label": True,
            "note": "OEM 品牌廠／工控價格",
            "category": "SSD報價",
            "unit": "USD",
            "source": "chinaflashmarket",
        }
        item = cfm_fetcher.parse_cfm_product(self.SAMPLE_HTML, cfg)
        self.assertEqual(item["note"], "OEM 品牌廠／工控價格")
        self.assertEqual(item["label"], "SSD 1TB SATA（OEM 品牌廠／工控價格）")

    def test_resolve_mmdd_dates_handles_year_rollover(self):
        dates = cfm_fetcher.resolve_mmdd_dates(["12-15", "12-22", "12-29", "01-05"], "2027-01-05")
        self.assertEqual(dates, ["2026-12-15", "2026-12-22", "2026-12-29", "2027-01-05"])

    def test_parse_cfm_indices_rounds_to_integers_and_keeps_history(self):
        sample_index_html = """
        <html><body>
          <div id="index-type1">
            <div class="index-info">
              <ul>
                <li>当前指数: <span><b>2435</b> -0.98%</span></li>
                <li class="time"><span>2026-12-22</span></li>
              </ul>
            </div>
          </div>
          <div id="index-type2">
            <div class="index-info">
              <ul>
                <li>当前指数: <span><b>4448</b> 0%</span></li>
                <li class="time"><span>2026-12-22</span></li>
              </ul>
            </div>
          </div>
          <script>
            var data = [{"date":"12-15","index":2458.57},{"date":"12-22","index":2434.73}];
            var data1 = [{"date":"12-15","index":4447.74},{"date":"12-22","index":4447.74}];
          </script>
        </body></html>
        """
        items = cfm_fetcher.parse_cfm_indices(sample_index_html)
        self.assertEqual(len(items), 2)
        nand, dram = items
        self.assertEqual(nand["sku"], "CFM_NAND_INDEX")
        self.assertEqual(nand["avg"], 2435)
        self.assertIsInstance(nand["avg"], int)
        self.assertEqual(nand["changePct"], -0.98)
        self.assertEqual(nand["unit"], "pt")
        self.assertEqual([p["avg"] for p in nand["historyPoints"]], [2459, 2435])
        self.assertEqual([p["date"] for p in nand["historyPoints"]], ["2026-12-15", "2026-12-22"])

        self.assertEqual(dram["sku"], "CFM_DRAM_INDEX")
        self.assertEqual(dram["avg"], 4448)
        self.assertIsInstance(dram["avg"], int)
        self.assertEqual(dram["changePct"], 0.0)
        self.assertEqual([p["avg"] for p in dram["historyPoints"]], [4448, 4448])

    def test_prune_skus_removes_duplicate_from_history_and_daily(self):
        session = MagicMock()
        del_resp = MagicMock(status_code=200)
        daily_get = MagicMock(status_code=200)
        daily_get.json.return_value = {
            "fields": {
                "date": syncer.to_value("2026-12-22"),
                "updatedAt": syncer.to_value("2026-12-28 20:00:00"),
                "items": syncer.to_value([
                    {"sku": "DRAMEX_LPDDR4X_64GB", "label": "LPDDR4X 64Gb", "category": "行動記憶體", "unit": "USD", "avg": 84.0, "changePct": 0.0},
                    {"sku": "CFM_LPDDR4X_64GB", "label": "LPDDR4X 64Gb", "category": "行動記憶體", "unit": "USD", "avg": 84.0, "changePct": 0.0},
                ]),
            }
        }
        daily_patch = MagicMock(status_code=200)
        session.request.side_effect = [del_resp, daily_get, daily_patch]

        items = [{"sku": "CFM_LPDDR4X_64GB", "date": "2026-12-22", "avg": 84.0}]
        removed = syncer.prune_skus_from_firestore(
            session, "https://example.test", {}, {"fetchedAt": "2026-12-28 20:20:00"},
            items, prune_skus={"DRAMEX_LPDDR4X_64GB"},
        )
        self.assertEqual(removed, 1)
        self.assertEqual(session.request.call_args_list[0].args[0], "DELETE")
        self.assertIn("DRAMEX_LPDDR4X_64GB", session.request.call_args_list[0].args[1])
        patch_fields = session.request.call_args_list[2].kwargs["json"]["fields"]
        self.assertEqual(set(patch_fields.keys()), syncer.ALLOWED_DAILY_KEYS)
        skus = [x["sku"] for x in syncer.from_value(patch_fields["items"])]
        self.assertNotIn("DRAMEX_LPDDR4X_64GB", skus)
        self.assertIn("CFM_LPDDR4X_64GB", skus)

    def test_failed_cfm_fetch_preserves_existing_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "chinaflashmarket_latest.json")
            original = {"count": 1, "items": [{"sku": "OLD"}]}
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(original, f)

            with patch.dict(os.environ, {"CFM_JSON_PATH": out_path}, clear=False), \
                 patch.object(cfm_fetcher, "fetch_html", side_effect=RuntimeError("timeout")):
                with self.assertRaises(RuntimeError):
                    cfm_fetcher.main()

            with open(out_path, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), original)


if __name__ == "__main__":
    unittest.main()
