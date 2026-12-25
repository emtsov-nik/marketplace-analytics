"""Run two real CMD entry points against a disposable extraction of the release on Windows."""

import argparse
from contextlib import closing
import ctypes
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from zipfile import ZipFile


OPENER = build_opener(ProxyHandler({}))


def http(state, path, data=None, headers=None):
    body = None if data is None else json.dumps(data).encode()
    request = Request(f"http://127.0.0.1:{state['port']}" + path, body, headers or {})
    with OPENER.open(request, timeout=5) as response:
        return response.read()


def batch(folder, name, env, *, flag="", stdin=""):
    result = subprocess.run([os.environ["COMSPEC"], "/d", "/c", name, *([flag] if flag else [])],
                            input=stdin, capture_output=True, cwd=folder, env=env,
                            encoding="utf-8", errors="replace", timeout=180)
    print(name, "exit", result.returncode, result.stdout, result.stderr, flush=True)
    return result


def state(folder):
    return json.loads((folder / ".launch/instance.json").read_text(encoding="utf-8"))


def run(archive, wheels):
    with TemporaryDirectory(prefix="expim-v5-smoke-") as directory:
        root = Path(directory)
        folder = root / "Рабочая копия EXPIM"
        folder.mkdir()
        with ZipFile(archive) as package:
            package.extractall(folder)
        system32 = str(Path(os.environ["SystemRoot"]) / "System32")
        without_tools = {**os.environ, "PATH": system32}
        print("Elevated account:", bool(ctypes.windll.shell32.IsUserAnAdmin()), flush=True)
        missing = batch(folder, "START.bat", without_tools, flag="--no-browser", stdin="\n")
        assert missing.returncode and "WinGet не найден" in missing.stdout and "Подходящий Python не найден" in missing.stdout
        ps = Path(system32) / "WindowsPowerShell/v1.0/powershell.exe"
        # The shim exits exactly as the version check would on an incompatible executable.
        shim_dir = root / "shims"
        shim_dir.mkdir()
        subprocess.run([str(ps), "-NoProfile", "-Command",
                        "Add-Type -TypeDefinition 'using System; public class Fake { public static int Main(string[] a) { Console.WriteLine(\"Python 3.9 (QA shim)\");return 1; } }' -OutputAssembly python.exe -OutputType ConsoleApplication"],
                       cwd=shim_dir, check=True, capture_output=True)
        incompatible = batch(folder, "START.bat", {**without_tools, "PATH": str(shim_dir) + os.pathsep + system32},
                             flag="--no-browser", stdin="\n")
        assert incompatible.returncode and "Подходящий Python не найден" in incompatible.stdout
        assert "Python 3.9 (QA shim)" in "".join(p.read_text(encoding="utf-8", errors="replace") for p in (folder / "logs").glob("boot-*/bootstrap.log"))
        (shim_dir / "winget.cmd").write_text("@echo off\necho unexpected>winget-was-called\nexit /b 0\n", encoding="ascii")
        refused = batch(folder, "START.bat", {**without_tools, "PATH": str(shim_dir) + os.pathsep + system32},
                        flag="--no-browser", stdin="n\n\n")
        assert refused.returncode and "Установка не подтверждена" in refused.stdout
        assert not (folder / "winget-was-called").exists()
        working = {**without_tools, "PATH": str(Path(sys.executable).parent) + os.pathsep + system32}
        if wheels:
            working.update(PIP_NO_INDEX="1", PIP_FIND_LINKS=str(wheels.resolve()))
        busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        held_port = False
        try:
            try:
                busy.bind(("127.0.0.1", 8033))
                busy.listen()
                held_port = True
            except OSError:
                print("8033 already reserved by another process; it will not be contacted.", flush=True)
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: batch(folder, "START.bat", working, flag="--no-browser"), range(2)))
            assert all(result.returncode == 0 for result in results)
            assert sum("Установка библиотек проекта" in result.stdout for result in results) == 1
            assert sum("уже запущен" in result.stdout for result in results) == 1
            first = state(folder)
            assert first["port"] not in (8000, 8021, 8033)
            assert b"/assets/" in http(first, "/")
            assert not (folder / "frontend/node_modules").exists()
            report = json.loads(http(first, "/api/analytics/summary"))
            assert tuple(report[key] for key in (
                "revenue_cents", "cogs_cents", "expenses_cents", "profit_cents",
                "margin_percent", "stock_quantity", "stock_value_cents", "receipts_count",
            )) == (690000, 400000, 129000, 161000, 23.33, 4, 280000, 3)
            try:
                http(first, "/__expim_launcher/stop", {})
                raise AssertionError("unauthenticated stop was accepted")
            except HTTPError as exc:
                assert exc.code == 404
            offline = {**working, "PIP_NO_INDEX":"1", "PIP_FIND_LINKS":str(root / "missing-wheels")}
            repeated = batch(folder, "START.bat", offline, flag="--no-browser")
            assert repeated.returncode == 0 and state(folder) == first
            receipt = json.loads(http(first, "/api/receipts", {
                "product_id":1, "occurred_on":"2026-12-18", "quantity":1, "unit_cost_cents":12345,
            }, {"Content-Type":"application/json","Idempotency-Key":"windows-smoke"}))
            assert receipt["id"] == 4
            assert batch(folder, "STOP.bat", offline).returncode == 0
            assert not (folder / ".launch/instance.json").exists()
            if held_port:
                assert busy.getsockname() == ("127.0.0.1", 8033)
                busy.close()
            restored = batch(folder, "START.bat", offline, flag="--no-browser")
            assert restored.returncode == 0 and "Установка библиотек проекта" not in restored.stdout
            second = state(folder)
            assert second["pid"] != first["pid"]
            if held_port:
                assert second["port"] == 8033
            report = json.loads(http(second, "/api/analytics/summary"))
            assert (report["receipts_count"], report["stock_quantity"], report["stock_value_cents"]) == (4, 5, 292345)
            with closing(sqlite3.connect(folder / "data/expim.db")) as db:
                assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            print("PASS first launch, no Node, preferred/fallback port, concurrent launch, authorized stop, offline restart and persistent data", flush=True)
        finally:
            busy.close()
            if (folder / ".launch/instance.json").exists():
                batch(folder, "STOP.bat", working)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--wheels", type=Path)
    args = parser.parse_args()
    run(args.archive, args.wheels)
