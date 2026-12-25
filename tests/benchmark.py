"""Isolated in-process HTTP benchmark. Run from the project or pass a source tree."""
import ctypes
from ctypes import wintypes
from datetime import date, timedelta
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time


def memory():
    if os.name == "nt":
        class Counters(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
                (name, ctypes.c_size_t) for name in ("peak", "rss", "q1", "q2", "q3", "q4", "p1", "p2")
            ]
        counter = Counters()
        counter.size = ctypes.sizeof(counter)
        kernel = ctypes.windll.kernel32
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        read = ctypes.windll.psapi.GetProcessMemoryInfo
        read.argtypes = (wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD)
        if not read(kernel.GetCurrentProcess(), ctypes.byref(counter), counter.size):
            raise RuntimeError("GetProcessMemoryInfo failed")
        return round(counter.peak / 2**20, 1)
    import resource
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (2**20 if sys.platform == "darwin" else 1024), 1)


def fixture(engine, count):
    import sqlite3
    db = sqlite3.connect(engine.url.database)
    products = [(1, "A", "A"), (2, "B", "B")]
    db.executemany("INSERT INTO products(id,sku,name,is_active) VALUES (?,?,?,1)", products)
    db.executemany("INSERT INTO marketplaces(id,code,name) VALUES (?,?,?)", [(1,"o","Ozon"), (2,"w","Wildberries")])
    rows = [(i, 1 + i % 2, (date(2027,1,1) + timedelta(days=(i - 1) // 100)).isoformat(), 90000 + i % 12000)
            for i in range(1, count // 2 + 1)]
    db.executemany("INSERT INTO receipts(id,product_id,occurred_on,unit_cost_cents,quantity,source) VALUES (?,?,?,?,1,'fixture')", rows)
    db.executemany("INSERT INTO sales(id,product_id,occurred_on,marketplace_id,quantity,unit_price_cents,source) VALUES (?,?,?,?,1,150000,'fixture')",
                   [(i,p,d,1 + (i // 2) % 2) for i,p,d,_ in rows])
    db.executemany("INSERT INTO fifo_allocations(sale_id,receipt_id,quantity,unit_cost_cents) VALUES (?,?,1,?)",
                   [(i,i,c) for i,_,_,c in rows])
    db.executemany("INSERT INTO financial_operations(sale_id,occurred_on,kind,amount_cents,source) VALUES (?,?,'commission',10000,'fixture')",
                   [(i,d) for i,_,d,_ in rows])
    db.commit()
    db.close()


def stats(samples):
    return [round(value, 2) for value in (statistics.median(samples), sorted(samples)[math.ceil(.95 * len(samples))-1], max(samples))]


def run(root, count, optimized):
    sys.path.insert(0, root)
    from fastapi.testclient import TestClient
    from backend import main
    from backend.db import Base, engine
    Base.metadata.create_all(engine)
    fixture(engine, count)
    result = {}
    timings = []
    for name in ("recalculate_fifo", "allocate_latest_sale"):
        original = getattr(main, name, None)
        if original is None:
            continue

        def measure(*args, original=original, **kwargs):
            start = time.perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                timings.append((time.perf_counter()-start)*1000)

        setattr(main, name, measure)
    with TestClient(main.app) as api:
        suffix = "?limit=50" if optimized else ""
        filtered = "&" if optimized else "?"
        calls = {
            "report": lambda: api.get("/api/analytics/summary"+suffix),
            "filter": lambda: api.get("/api/analytics/summary"+suffix+filtered+"product_id=1&start=2027-01-01&end=2027-01-02"),
            "receipt": lambda: api.post("/api/receipts", json=dict(product_id=1, occurred_on="2030-01-01", quantity=1, unit_cost_cents=120000)),
            "sale": lambda: api.post("/api/sales", json=dict(product_id=1, marketplace_id=1, occurred_on="2030-01-01", quantity=1, unit_price_cents=150000)),
            "history": lambda: api.put("/api/receipts/1", json=dict(product_id=2, occurred_on="2027-01-01", quantity=1, unit_cost_cents=121000)),
        }
        only = os.environ.get("EXPIM_BENCH_KEYS", "").split(",")
        if only != [""]:
            calls = {key: call for key, call in calls.items() if key in only}
        for key, call in calls.items():
            timings.clear()
            wall, cpu = [], []
            samples = int(os.environ.get("EXPIM_BENCH_SAMPLES") or
                          (5 if key == "history" else 8 if key in ("receipt", "sale") else 12))
            for _ in range(samples):
                start, started_cpu = time.perf_counter(), time.process_time()
                response = call()
                wall.append((time.perf_counter()-start)*1000)
                cpu.append((time.process_time()-started_cpu)*1000)
                assert response.is_success, response.text
            result[key] = dict(ms=stats(wall), cpu_ms=round(statistics.median(cpu),2),
                               bytes=len(response.content), fifo_ms=stats(timings) if timings else None)
        payload = dict(product_id=1, occurred_on="2030-01-01", quantity=1, unit_cost_cents=120000)
        headers = {"Idempotency-Key":"benchmark-replay"}
        result["repeat_ids"] = [api.post("/api/receipts", json=payload, headers=headers).json()["id"] for _ in range(2)]
        result["peak_rss_mib"] = memory()
    print(json.dumps(result))


if __name__ == "__main__":
    if len(sys.argv) > 3 and sys.argv[3] == "seed":
        sys.path.insert(0, sys.argv[1])
        from backend import models
        from backend.db import Base, engine
        Base.metadata.create_all(engine)
        fixture(engine, int(sys.argv[2]))
    elif len(sys.argv) > 3:
        run(sys.argv[1], int(sys.argv[2]), sys.argv[3] == "v2")
    else:
        root = str(Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve())
        for count in (100, 1000, 10000, 100000):
            with tempfile.TemporaryDirectory(prefix="expim-perf-") as directory:
                output = subprocess.check_output([sys.executable, __file__, root, str(count),
                                                   "baseline" if len(sys.argv) > 1 else "v2"],
                                                  env={**os.environ, "EXPIM_DATA_DIR": directory}, text=True)
                print(count, output.strip(), flush=True)
