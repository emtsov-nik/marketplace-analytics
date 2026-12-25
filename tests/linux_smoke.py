"""Exercise the real Bash launchers against a clean, disposable release extraction."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError
from zipfile import ZipFile

from windows_smoke import http


def shell(folder, script, env, *args):
    result = subprocess.run(["bash", str(folder / script), *args], cwd=folder.parent, env=env,
                            capture_output=True, encoding="utf-8", timeout=180, check=True)
    print(script, result.stdout, flush=True)
    return result.stdout


def run(archive):
    with TemporaryDirectory(prefix="expim-v5-linux-") as directory:
        root = Path(directory)
        folder = root / "Рабочая копия EXPIM"
        with ZipFile(archive) as package:
            package.extractall(folder)
        state_path = folder / ".launch-linux/instance.json"
        env = {**os.environ, "DISPLAY": "", "WAYLAND_DISPLAY": ""}
        offline = {**env, "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(root / "no-wheels")}
        try:
            with socket.socket() as busy:
                busy.bind(("127.0.0.1", 8033))
                busy.listen()
                with ThreadPoolExecutor(max_workers=2) as pool:
                    launches = list(pool.map(lambda _: shell(folder, "START.sh", env, "--no-browser"), range(2)))
                assert sum("Установка библиотек проекта" in log for log in launches) == 1
                assert sum("уже запущен" in log for log in launches) == 1
                first = json.loads(state_path.read_text())
                assert first["port"] != 8033
                assert b"/assets/" in http(first, "/")
                assert not (folder / "frontend/node_modules").exists()
                report = json.loads(http(first, "/api/analytics/summary"))
                assert tuple(report[key] for key in (
                    "revenue_cents", "cogs_cents", "expenses_cents", "profit_cents", "margin_percent",
                    "stock_quantity", "stock_value_cents", "receipts_count",
                )) == (690000, 400000, 129000, 161000, 23.33, 4, 280000, 3)
                try:
                    http(first, "/__expim_launcher/stop", {})
                except HTTPError as exc:
                    assert exc.code == 404
                else:
                    raise AssertionError("unauthenticated stop was accepted")
                receipt = json.loads(http(first, "/api/receipts", {
                    "product_id": 1, "occurred_on": "2026-12-18", "quantity": 1, "unit_cost_cents": 12345,
                }, {"Content-Type": "application/json", "Idempotency-Key": "linux-smoke"}))
                assert receipt["id"] == 4
                shell(folder, "STOP.sh", offline)
                assert not state_path.exists()
                with socket.create_connection(("127.0.0.1", 8033), timeout=2):
                    pass
            log = shell(folder, "START.sh", offline, "--no-browser")
            assert "Установка библиотек проекта" not in log
            second = json.loads(state_path.read_text())
            assert second["port"] == 8033
            report = json.loads(http(second, "/api/analytics/summary"))
            assert (report["receipts_count"], report["stock_quantity"], report["stock_value_cents"]) == (4, 5, 292345)

            opener = root / "xdg-open"
            opener.write_text('#!/usr/bin/env bash\nprintf "%s" "$1" > "$EXPIM_BROWSER_CAPTURE"\n')
            opener.chmod(0o755)
            capture = root / "open-url"
            gui = {**offline, "DISPLAY": ":99", "EXPIM_BROWSER_CAPTURE": str(capture),
                   "PATH": str(root) + os.pathsep + offline["PATH"]}
            assert "уже запущен" in shell(folder, "START.sh", gui)
            deadline = time.monotonic() + 3
            while not capture.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert capture.read_text() == "http://127.0.0.1:8033"
        finally:
            shell(folder, "STOP.sh", offline)
        assert "нет запущенного" in shell(folder, "STOP.sh", offline)
        print("Linux launcher smoke passed", flush=True)


if __name__ == "__main__":
    run(Path(sys.argv[1]))
