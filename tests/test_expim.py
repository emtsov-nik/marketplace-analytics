from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
import unittest
import sqlite3
import subprocess
import sys
import random
from collections import Counter, deque
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from threading import Event, get_ident
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func
from sqlalchemy.orm import sessionmaker

from backend import main
from backend.db import enable_sqlite_foreign_keys
from backend.models import FifoAllocation, Receipt, Sale
from backend.services.fifo import recalculate_fifo
from backend.services.analytics import report
from sqlalchemy import delete, insert, select


class ExpimTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "test.db"
        engine = create_engine("sqlite:///" + self.path.as_posix(), connect_args={"timeout": .15})
        self.addCleanup(engine.dispose)
        event.listen(engine, "connect", enable_sqlite_foreign_keys)
        self.enterContext(patch.object(main, "engine", engine))
        self.enterContext(patch.object(main, "SessionLocal", sessionmaker(
            bind=engine, autoflush=False, expire_on_commit=False,
        )))
        self.client = self.enterContext(TestClient(main.app))

    def summary(self, **filters):
        response = self.client.get("/api/analytics/summary", params=filters)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_existing_empty_inventory_is_not_reseeded(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            for table in ("fifo_allocations", "financial_operations", "sales", "receipts"):
                db.execute(f"DELETE FROM {table}")
        with TestClient(main.app) as restarted:
            snapshot = restarted.get("/api/analytics/summary").json()
            self.assertEqual((snapshot["receipts_count"], snapshot["sales_count"]), (0, 0))
            self.assertEqual(snapshot["stock_quantity"], 0)
        with main.SessionLocal() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Receipt)), 0)

    def test_fifo_consumes_two_layers_at_their_original_costs(self):
        first = self.summary()["sales"][0]
        detail = self.client.get(f"/api/sales/{first['id']}").json()
        self.assertEqual([(a["quantity"], a["unit_cost_cents"]) for a in detail["allocations"]],
                         [(1, 80000), (1, 100000)])
        self.assertEqual(first["cogs_cents"], 180000)
        self.assertEqual(sum(e["amount_cents"] for e in detail["expenses"]), 55000)

    def test_sale_detail_keeps_formula_and_allocations_in_one_snapshot(self):
        base = "/api/sales/1"
        before = self.client.get(base).json()
        self.assertEqual(before["metrics"]["profit_cents"], 65000)
        entered = Event()
        resume = Event()

        def pause_before_allocations(conn, cursor, statement, parameters, context, executemany):
            if "FROM fifo_allocations JOIN receipts" in statement and not entered.is_set():
                entered.set()
                if not resume.wait(8):
                    raise TimeoutError("receipt transaction did not finish")

        event.listen(main.engine, "before_cursor_execute", pause_before_allocations)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.client.get, base)
                try:
                    self.assertTrue(entered.wait(6), "detail did not reach its allocations")
                    receipt = self.client.post("/api/receipts", json={
                        "product_id": 1, "occurred_on": "2026-11-30", "quantity": 1, "unit_cost_cents": 50000,
                    })
                    self.assertEqual(receipt.status_code, 201, receipt.text)
                finally:
                    resume.set()
                overlap = pending.result(timeout=8)
        finally:
            event.remove(main.engine, "before_cursor_execute", pause_before_allocations)
        self.assertEqual(overlap.status_code, 200)
        self.assertEqual(overlap.json(), before)
        fresh = self.client.get(base).json()
        self.assertEqual([layer["total_cents"] for layer in fresh["allocations"]], [50000, 80000])
        self.assertEqual(fresh["metrics"], {
            "revenue_cents": 300000, "cogs_cents": 130000, "expenses_cents": 55000,
            "profit_cents": 115000, "margin_percent": 38.33,
        })

    def test_sale_detail_reports_marketplace_only_change_for_filtered_summary(self):
        endpoint = "/api/sales/1"
        before = self.client.get(endpoint).json()
        update = {"product_id": 1, "marketplace_id": 2, "occurred_on": "2026-12-05",
                  "quantity": 2, "unit_price_cents": 150000, "commission": 30000,
                  "logistics": 10000, "advertising": 15000}
        response = self.client.put(endpoint, json=update)
        self.assertEqual(response.status_code, 200, response.text)
        after = self.client.get(endpoint).json()
        self.assertEqual(before["marketplace_id"], 1)
        self.assertEqual(after, {**before, "marketplace_id": 2})
        ozon = self.summary(marketplace_id=1)
        self.assertEqual([s["id"] for s in ozon["sales"]], [3])
        self.assertEqual((ozon["profit_cents"], ozon["stock_value_cents"]), (76000, 280000))

        # A client can also amend the dimensions and units of the sale.
        update.update(product_id=2, quantity=1, unit_price_cents=300000)
        self.assertEqual(self.client.put(endpoint, json=update).status_code, 200)
        detail = self.client.get(endpoint).json()
        self.assertEqual((detail["product_id"], detail["quantity"], detail["unit_price_cents"]), (2, 1, 300000))
        self.assertEqual(detail["metrics"]["revenue_cents"], after["metrics"]["revenue_cents"])

    def test_sales_list_uses_one_statement_and_no_mixed_snapshot(self):
        endpoint = "/api/sales"
        before = self.client.get(endpoint).json()
        self.assertEqual(before[0]["cogs_cents"], 180000)
        entered = Event()
        resume = Event()
        reader_thread = None
        queries = []

        def pause_after_sales_query(conn, cursor, statement, parameters, context, executemany):
            nonlocal reader_thread
            sql = " ".join(statement.lower().split())
            if reader_thread is None and sql.startswith("select") and " from sales " in sql:
                reader_thread = get_ident()
                queries.append(sql)
                entered.set()
                if not resume.wait(8):
                    raise TimeoutError("sale update did not finish")
            elif get_ident() == reader_thread and sql.startswith("select"):
                queries.append(sql)

        event.listen(main.engine, "after_cursor_execute", pause_after_sales_query)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.client.get, endpoint)
                try:
                    self.assertTrue(entered.wait(6), "reader did not execute its sales query")
                    sale = self.client.put("/api/sales/1", json={
                        "product_id": 1, "marketplace_id": 2, "occurred_on": "2026-12-05",
                        "quantity": 1, "unit_price_cents": 120000, "commission": 5000,
                    })
                    self.assertEqual(sale.status_code, 200, sale.text)
                finally:
                    resume.set()
                overlap = pending.result(timeout=8)
        finally:
            event.remove(main.engine, "after_cursor_execute", pause_after_sales_query)
        self.assertEqual(overlap.status_code, 200)
        self.assertEqual(overlap.json(), before)
        self.assertEqual(len(queries), 1)
        after = self.client.get(endpoint).json()
        self.assertEqual(after[0], {
            **before[0], "quantity": 1, "marketplace_id": 2, "unit_price_cents": 120000, "cogs_cents": 80000,
        })

    def test_nonfinite_json_number_returns_serializable_validation_error(self):
        before = self.summary()
        prefix = '{"product_id":1,"occurred_on":"2026-12-09","unit_cost_cents":1,"quantity":'
        for value in ("1e400", "-1e400", "1.1", "null", "1000001"):
            with self.subTest(value=value):
                response = self.client.post("/api/receipts", content=prefix + value + "}",
                                            headers={"Content-Type": "application/json"})
                self.assertEqual(response.status_code, 422, response.text)
                detail = response.json()["detail"][0]
                self.assertEqual(detail["loc"], ["body", "quantity"])
                self.assertEqual(set(detail), {"loc", "msg", "type"})
        self.assertEqual(self.summary(), before)

    def test_demo_financials(self):
        result = self.summary()
        fields = ("revenue_cents", "cogs_cents", "expenses_cents", "profit_cents",
                  "margin_percent", "stock_quantity", "stock_value_cents")
        self.assertEqual(tuple(result[f] for f in fields),
                         (690000, 400000, 129000, 161000, 23.33, 4, 280000))
        markets = {m["id"]: m["code"] for m in self.client.get("/api/marketplaces").json()}
        self.assertEqual({markets[m["marketplace_id"]]: m["profit_cents"] for m in result["by_marketplace"]},
                         {"ozon": 141000, "wb": 20000})
        products = {p["id"]: p["sku"] for p in self.client.get("/api/products").json()}
        self.assertEqual({products[p["product_id"]]: p["profit_cents"] for p in result["by_product"]},
                         {"A": 85000, "B": 76000})

    def test_backdated_receipt_sale_and_rollback_on_insufficient_stock(self):
        baseline = self.summary()
        first = baseline["sales"][0]
        product = first["product_id"]
        receipt = self.client.post("/api/receipts", json={
            "product_id": product, "occurred_on": "2026-11-30", "quantity": 1, "unit_cost_cents": 50000,
        })
        self.assertEqual(receipt.status_code, 201, receipt.text)
        self.assertEqual(self.summary()["sales"][0]["cogs_cents"], 130000)
        payload = {"product_id": product, "marketplace_id": first["marketplace_id"],
                   "occurred_on": "2026-12-08", "quantity": 2, "unit_price_cents": 150000, "commission": 20000}
        sale = self.client.post("/api/sales", json=payload)
        self.assertEqual(sale.status_code, 201, sale.text)
        updated = self.summary()
        self.assertEqual(updated["sales"][-1]["profit_cents"], 80000)
        self.assertEqual(updated["stock_quantity"], 3)
        rejected = self.client.post("/api/sales", json={**payload, "quantity": 1})
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(self.summary(), updated)

    def test_filters_keep_stock_history_and_platforms_share_stock(self):
        wb_sale = self.summary()["sales"][1]
        result = self.summary(start="2026-12-06", end="2026-12-06",
                              product_id=wb_sale["product_id"], marketplace_id=wb_sale["marketplace_id"])
        self.assertEqual(len(result["sales"]), 1)
        self.assertEqual(result["cogs_cents"], 100000)
        self.assertEqual(result["stock_quantity"], 1)
        self.assertEqual(result["stock_value_cents"], 100000)
        self.assertEqual(result["receipts"], [])
        self.assertEqual(self.summary(end="2026-12-02")["stock_value_cents"], 80000)
        self.assertEqual(self.client.get("/api/analytics/summary?start=2026-12-07&end=2026-12-05").status_code, 422)

    def test_editing_a_historical_receipt_reprices_sales_and_rolls_back_invalid_edit(self):
        first = self.summary()["receipts"][0]
        payload = {key: first[key] for key in ("product_id", "occurred_on", "quantity", "unit_cost_cents")}
        path = f"/api/receipts/{first['id']}"
        self.assertEqual(self.client.put(path, json={**payload, "unit_cost_cents": 90000}).status_code, 200)
        updated = self.summary()
        self.assertEqual(updated["cogs_cents"], 410000)
        self.assertEqual(self.client.put(path, json={**payload, "occurred_on": "2026-12-10"}).status_code, 200)
        self.assertEqual(self.summary()["cogs_cents"], 420000)
        second = updated["receipts"][1]
        second_path = f"/api/receipts/{second['id']}"
        second_payload = {key: second[key] for key in payload}
        before_reject = self.summary()
        self.assertEqual(self.client.put(second_path, json={**second_payload, "quantity": 1}).status_code, 409)
        self.assertEqual(self.summary(), before_reject)

    def test_startup_seed_is_idempotent_and_api_validates_input(self):
        baseline = self.summary()
        with TestClient(main.app) as restarted:
            self.assertEqual(restarted.get("/api/health").json(), {"status": "ok"})
            self.assertEqual(restarted.get("/api/analytics/summary").json(), baseline)
            self.assertEqual(len(restarted.get("/api/receipts").json()), 3)
            self.assertEqual(len(restarted.get("/api/sales").json()), 3)
        payload = {"product_id": 1, "occurred_on": "2026-12-10", "quantity": 1, "unit_cost_cents": 0.5}
        self.assertEqual(self.client.post("/api/receipts", json=payload).status_code, 422)

    def test_reported_same_day_receipt_survives_sale_and_startup(self):
        self.assertEqual(self.client.post("/api/receipts", json={
            "product_id": 1, "occurred_on": "2026-12-17", "quantity": 1, "unit_cost_cents": 120000,
        }).status_code, 201)
        receipt_report = self.summary()
        self.assertEqual((receipt_report["stock_quantity"], receipt_report["stock_value_cents"],
                          receipt_report["profit_cents"]), (5, 400000, 161000))
        response = self.client.post("/api/sales", json={
            "product_id": 1, "marketplace_id": 1, "occurred_on": "2026-12-17", "quantity": 1,
            "unit_price_cents": 150000, "commission": 15000, "logistics": 5000, "advertising": 10000,
        })
        self.assertEqual(response.status_code, 201)
        detail = self.client.get(f"/api/sales/{response.json()['id']}").json()
        self.assertEqual([(row["occurred_on"], row["unit_cost_cents"]) for row in detail["allocations"]],
                         [("2026-12-03", 100000)])
        result = self.summary()
        fields = ("revenue_cents", "cogs_cents", "expenses_cents", "profit_cents",
                  "margin_percent", "stock_quantity", "stock_value_cents")
        self.assertEqual(tuple(result[key] for key in fields), (840000, 500000, 159000, 181000, 21.55, 4, 300000))
        self.assertEqual(result["stock"][0], {"product_id": 1, "quantity": 1, "value_cents": 120000})
        with TestClient(main.app) as restarted:
            self.assertEqual(restarted.get("/api/analytics/summary").json(), result)

    def test_concurrent_sales_compete_for_last_unit_and_rejection_is_atomic(self):
        operation = {"product_id": 1, "marketplace_id": 1, "occurred_on": "2026-12-17",
                     "quantity": 1, "unit_price_cents": 150000, "commission": 15000}
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: self.client.post("/api/sales", json=operation), range(2)))
        self.assertEqual(sorted(r.status_code for r in responses), [201, 409])
        result = self.summary()
        self.assertEqual(len(result["sales"]), 4)
        self.assertEqual(result["expenses_cents"], 144000)
        self.assertEqual(result["stock"][0]["quantity"], 0)
        self.assertEqual(self.client.post("/api/sales", json=operation).status_code, 409)
        self.assertEqual(self.summary(), result)

    def test_invalid_inputs_are_atomic(self):
        baseline = self.summary()
        for field, value in (("quantity", 0), ("quantity", -1), ("occurred_on", "2026-02-31"),
                             ("unit_price_cents", -1), ("unit_price_cents", 1.5), ("commission", -1),
                             ("logistics", -1), ("advertising", -1), ("advertising", 1.5)):
            with self.subTest(field=field, value=value):
                sale = {"product_id": 1, "marketplace_id": 1, "occurred_on": "2026-12-17",
                        "quantity": 1, "unit_price_cents": 150000, field: value}
                self.assertEqual(self.client.post("/api/sales", json=sale).status_code, 422)
        self.assertEqual(self.summary(), baseline)

    def test_empty_period(self):
        result = self.summary(start="2026-01-01", end="2026-01-02")
        self.assertEqual(result["sales"], [])
        self.assertEqual(result["receipts"], [])
        self.assertEqual(result["stock"], [])
        self.assertEqual((result["profit_cents"], result["margin_percent"]), (0, 0))

    def test_integer_cents_and_margin_rounding(self):
        receipt = self.client.post("/api/receipts", json={
            "product_id": 1, "occurred_on": "2026-12-17", "quantity": 1, "unit_cost_cents": 101,
        })
        self.assertEqual(receipt.status_code, 201)
        sale = self.client.post("/api/sales", json={
            "product_id": 1, "marketplace_id": 1, "occurred_on": "2026-12-17", "quantity": 2,
            "unit_price_cents": 120001, "commission": 2,
        })
        self.assertEqual(sale.status_code, 201)
        result = self.summary(start="2026-12-17", end="2026-12-17")
        self.assertEqual((result["revenue_cents"], result["cogs_cents"],
                          result["expenses_cents"], result["profit_cents"], result["margin_percent"]),
                         (240002, 100101, 2, 139899, 58.29))

    def test_concurrent_cold_start_seeds_each_operation_once(self):
        with TemporaryDirectory() as directory:
            database = create_engine("sqlite:///" + (Path(directory) / "cold.db").as_posix())
            event.listen(database, "connect", enable_sqlite_foreign_keys)

            def startup(_):
                with TestClient(main.app) as client:
                    return client.get("/api/analytics/summary").json()

            try:
                with patch.object(main, "engine", database), patch.object(
                    main, "SessionLocal", sessionmaker(bind=database, autoflush=False, expire_on_commit=False),
                ), ThreadPoolExecutor(max_workers=3) as pool:
                    results = list(pool.map(startup, range(3)))
                self.assertTrue(all(result == results[0] for result in results))
                self.assertEqual(len(results[0]["receipts"]), 3)
                self.assertEqual(len(results[0]["sales"]), 3)
                self.assertEqual(results[0]["profit_cents"], 161000)
            finally:
                database.dispose()

    def test_parallel_replay_after_lost_response_and_distinct_identical_sales(self):
        r = {"product_id": 1, "occurred_on": "2026-12-17", "quantity": 4, "unit_cost_cents": 120000}
        def receipt(_):
            return self.client.post("/api/receipts", json=r, headers={"Idempotency-Key": "same-receipt"})
        with ThreadPoolExecutor(max_workers=6) as pool:
            responses = list(pool.map(receipt, range(6)))
        self.assertTrue(all(result.status_code == 201 for result in responses))
        self.assertEqual(len({result.json()["id"] for result in responses}), 1)
        self.assertEqual(len(self.summary()["receipts"]), 4)
        payload = {"product_id": 1, "marketplace_id": 1, "occurred_on": "2026-12-17",
                   "quantity": 1, "unit_price_cents": 150000, "commission": 15000}
        def sale(key, data=payload, client=self.client):
            return client.post("/api/sales", json=data, headers={"Idempotency-Key": key})
        original = sale("sale-1")
        self.assertEqual(original.status_code, 201)
        with TestClient(main.app) as restarted:
            self.assertEqual(sale("sale-1", client=restarted).json(), original.json())
        self.assertEqual(sale("sale-1", {**payload, "quantity": 2}).status_code, 409)
        duplicate_intent = sale("sale-2")
        self.assertEqual(duplicate_intent.status_code, 201)
        self.assertNotEqual(duplicate_intent.json(), original.json())
        self.assertEqual(self.summary()["expenses_cents"], 159000)

    def test_pagination_preserves_financial_totals_and_dates(self):
        full = self.summary()
        page = self.summary(limit=1, sales_offset=1, receipts_offset=2)
        self.assertEqual(page["sales"], full["sales"][1:2])
        self.assertEqual(page["receipts"], full["receipts"][2:3])
        for field in ("profit_cents", "stock", "daily", "by_product", "sales_count", "receipts_count"):
            self.assertEqual(full[field], page[field])
        self.assertEqual(self.client.get("/api/analytics/summary?limit=999").status_code, 422)

    def test_sqlite_busy_recovers_using_same_key(self):
        payload = {"product_id": 1, "occurred_on": "2026-12-18", "quantity": 1, "unit_cost_cents": 1}
        baseline = self.summary()
        with closing(sqlite3.connect(self.path)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            response = self.client.post("/api/receipts", json=payload, headers={"Idempotency-Key": "busy"})
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.headers["retry-after"], "1")
            self.assertEqual(self.summary(), baseline)
        response = self.client.post("/api/receipts", json=payload, headers={"Idempotency-Key": "busy"})
        self.assertEqual(response.status_code, 201)

    def test_abrupt_exit_rolls_back_uncommitted_inventory(self):
        baseline = self.summary()
        result = subprocess.run([sys.executable, "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('BEGIN IMMEDIATE')
db.execute("INSERT INTO receipts(product_id, occurred_on, quantity, unit_cost_cents, source) VALUES(1,'2026-12-18',7,1,'manual')")
db.execute('DELETE FROM fifo_allocations')
os._exit(23)
""", str(self.path)], check=False)
        self.assertEqual(result.returncode, 23)
        with TestClient(main.app) as restarted:
            self.assertEqual(restarted.get("/api/analytics/summary").json(), baseline)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("pragma integrity_check").fetchone(), ("ok",))

    def test_api_rejects_non_numeric_filters_and_keys(self):
        self.assertEqual(self.client.get("/api/analytics/summary", params={"product_id": "1 invalid"}).status_code, 422)
        self.assertEqual(self.client.post("/api/receipts", json={
            "product_id": 1, "occurred_on": "2026-12-17", "quantity": 1, "unit_cost_cents": 1,
        }, headers={"Idempotency-Key": "bad key"}).status_code, 422)
        huge = "1000000000000000000000"
        self.assertEqual(self.client.get("/api/sales/" + huge).status_code, 422)
        self.assertEqual(self.client.get("/api/analytics/summary", params={"product_id": huge}).status_code, 422)
        self.assertEqual(self.client.get("/api/analytics/summary?start=0").status_code, 422)
        self.assertEqual(self.client.post("/api/receipts", json={
            "product_id": 1, "occurred_on": 0, "quantity": 1, "unit_cost_cents": 1,
        }).status_code, 422)

    def test_independent_fifo_unit_ledger_32_random_datasets(self):
        first = date(2027, 1, 1)
        for seed in range(32):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                receipts, sales = [], []
                expected = {}
                for sku in (1, 2):
                    # One remaining A from lot 2, or three remaining B from lot 3, in the seed.
                    ledger = deque([(2, 100000)] if sku == 1 else [(3, 60000)] * 3)
                    for offset in range(18):
                        day = first + timedelta(days=offset)
                        for _ in range(rng.randint(3, 8)):
                            id_ = len(receipts) + 100
                            quantity, cost = rng.randint(1, 9), rng.randint(0, 199900)
                            receipts.append(dict(id=id_, product_id=sku, occurred_on=day, quantity=quantity, unit_cost_cents=cost))
                            ledger.extend([(id_, cost)] * quantity)
                        for _ in range(rng.randint(2, 6)):
                            if not ledger:
                                break
                            id_ = len(sales) + 100
                            quantity = rng.randint(1, min(len(ledger), 22))
                            sales.append(dict(id=id_, product_id=sku, marketplace_id=rng.randint(1, 2),
                                              occurred_on=day, quantity=quantity, unit_price_cents=rng.randint(0, 200000)))
                            for (receipt_id, cost), count in Counter(ledger.popleft() for _ in range(quantity)).items():
                                expected[id_, receipt_id] = (count, cost)
                rng.shuffle(receipts)
                rng.shuffle(sales)
                with main.SessionLocal.begin() as session:
                    session.execute(insert(Receipt), receipts)
                    session.execute(insert(Sale), sales)
                    recalculate_fifo(session, {1, 2})
                    actual = {(item.sale_id,item.receipt_id):(item.quantity,item.unit_cost_cents)
                              for item in session.scalars(select(FifoAllocation).where(FifoAllocation.sale_id >= 100))}
                    self.assertEqual(actual, expected)
                    summary = report(session, first, None, None, None, 3)
                    self.assertEqual(summary["sales_count"], len(sales))
                    self.assertEqual(summary["revenue_cents"], sum(row["quantity"] * row["unit_price_cents"] for row in sales))
                    self.assertEqual(summary["cogs_cents"], sum(quantity * cost for quantity, cost in expected.values()))
                    session.execute(delete(FifoAllocation).where(FifoAllocation.sale_id >= 100))
                    session.execute(delete(Sale).where(Sale.id >= 100))
                    session.execute(delete(Receipt).where(Receipt.id >= 100))

    def test_zero_revenue_and_negative_profit(self):
        response = self.client.post("/api/sales", json={
            "product_id": 1, "marketplace_id": 1, "occurred_on": "2026-12-17",
            "quantity": 1, "unit_price_cents": 0, "commission": 7,
        })
        self.assertEqual(response.status_code, 201)
        result = self.summary(start="2026-12-17")
        self.assertEqual((result["revenue_cents"], result["profit_cents"], result["margin_percent"]), (0,-100007,0))

    def test_large_totals_preserve_single_kopecks_on_the_wire(self):
        for _ in range(5):
            self.assertEqual(self.client.post("/api/receipts", json={
                "product_id": 1, "occurred_on": "2026-12-17", "quantity": 1000000, "unit_cost_cents": 0,
            }).status_code, 201)
            self.assertEqual(self.client.post("/api/sales", json={
                "product_id": 1, "marketplace_id": 1, "occurred_on": "2026-12-17",
                "quantity": 1000000, "unit_price_cents": 2000000000,
            }).status_code, 201)
        self.assertEqual(self.client.post("/api/sales", json={
            "product_id": 1, "marketplace_id": 1, "occurred_on": "2026-12-17",
            "quantity": 1, "unit_price_cents": 1,
        }).status_code, 201)
        report = self.summary(start="2026-12-17", limit=2)
        self.assertEqual(report["revenue_cents"], "10000000000000001")
        self.assertEqual(report["daily"][0]["revenue_cents"], "10000000000000001")
        self.assertEqual(report["sales"][0]["revenue_cents"], 2000000000000000)

    def test_concurrent_receipt_and_sales_keep_stock_and_connection_pool_consistent(self):
        receipt = {"product_id": 1, "occurred_on": "2026-12-17", "quantity": 1, "unit_cost_cents": 120000}
        sale = {"product_id": 1, "marketplace_id": 1, "occurred_on": "2026-12-17",
                "quantity": 1, "unit_price_cents": 150000}
        def submit(index):
            return self.client.post("/api/receipts" if index == 0 else "/api/sales",
                                    json=receipt if index == 0 else sale, headers={"Idempotency-Key": f"mix-{index}"})
        with ThreadPoolExecutor(max_workers=3) as pool:
            responses = list(pool.map(submit, range(3)))
        self.assertEqual(responses[0].status_code, 201)
        for index, response in enumerate(responses[1:], 1):
            self.assertIn(response.status_code, (201, 409))
            if response.status_code == 409:
                self.assertEqual(submit(index).status_code, 201)
        self.assertEqual(len(self.summary()["sales"]), 5)
        self.assertEqual(self.summary()["stock_quantity"], 3)
        self.assertEqual(main.engine.pool.checkedout(), 0)


if __name__ == "__main__":
    unittest.main()
