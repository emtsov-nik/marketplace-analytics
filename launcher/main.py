"""Shared desktop launcher. Uses only the standard library until the venv is ready."""

import argparse
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from datetime import datetime
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener
import webbrowser

WINDOWS = os.name == "nt"
if WINDOWS:
    import msvcrt
    import winreg
else:
    import fcntl


ROOT = Path(__file__).resolve().parents[1]
STATE_DIR = ROOT / (".launch" if WINDOWS else ".launch-linux")
STATE = STATE_DIR / "instance.json"
LOG_DIR = ROOT / "logs"
VENV = ROOT / (".venv" if WINDOWS else ".venv-linux")
VENV_PYTHON = VENV / ("Scripts/python.exe" if WINDOWS else "bin/python")
IDENTITY = sha256(os.path.normcase(str(ROOT)).encode("utf-8")).hexdigest()
OPEN = build_opener(ProxyHandler({}))
CHECK_DEPS = """
from importlib.metadata import version, PackageNotFoundError
from pathlib import Path
from pip._vendor.packaging.requirements import Requirement

for line in Path('requirements.txt').read_text(encoding='utf-8').splitlines():
    if line.strip() and not line.lstrip().startswith('#'):
        req = Requirement(line)
        try:
            assert req.specifier.contains(version(req.name)), str(req)
        except (AssertionError, PackageNotFoundError):
            raise SystemExit('Unsatisfied requirement: ' + str(req))
import fastapi, sqlalchemy, uvicorn, pydantic
"""


class LaunchError(Exception):
    pass


def command(args, *, cwd=ROOT, timeout=180, quiet=False):
    logging.info("Run %s (cwd=%s)", args, cwd)
    result = subprocess.run(args, cwd=cwd, capture_output=True, timeout=timeout,
                            encoding="utf-8", errors="replace")
    if not quiet or result.returncode:
        logging.info("Exit %s\n%s%s", result.returncode, result.stdout, result.stderr)
    return result


def install_command(args):
    logging.info("Installer: %s", args)
    result = subprocess.run(args, cwd=ROOT)
    logging.info("Installer exit code: %s", result.returncode)
    return result.returncode


@contextmanager
def lifecycle_lock(timeout=120):
    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    with (STATE_DIR / "lifecycle.lock").open("a+b") as lock:
        if not lock.seek(0, os.SEEK_END):
            lock.write(b"0")
            lock.flush()
        deadline = time.monotonic() + timeout
        waiting = False
        while True:
            lock.seek(0)
            try:
                if WINDOWS:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise LaunchError("Другая команда ещё работает. Дождитесь её завершения и повторите запуск.")
                if not waiting:
                    print("Ожидание другой команды запуска или остановки…", flush=True)
                    waiting = True
                time.sleep(0.2)
        try:
            yield
        finally:
            lock.seek(0)
            if WINDOWS:
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def read_state():
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
        if (state["instance"] == IDENTITY and type(state["port"]) is int
                and 1 <= state["port"] <= 65535 and type(state["pid"]) is int
                and state["pid"] > 0 and isinstance(state["token"], str) and len(state["token"]) == 64
                and isinstance(state["created_at"], (int, float))):
            return state
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def process_is_live(state):
    if not WINDOWS:
        try:
            stat = Path(f"/proc/{state['pid']}/stat").read_text()
            fields = stat.rsplit(")", 1)[1].split()
            if fields[0] == "Z":
                return False
            uptime = float(Path("/proc/uptime").read_text().split()[0])
            started_at = time.time() - uptime + int(fields[19]) / os.sysconf("SC_CLK_TCK")
            return started_at <= state["created_at"] + 1
        except (FileNotFoundError, ProcessLookupError):
            return False
        except (OSError, ValueError, IndexError):
            # If inspection is unavailable, do not start a potential second server.
            return True
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    handle = kernel.OpenProcess(0x1000, False, state["pid"])
    if not handle:
        return ctypes.get_last_error() == 5
    try:
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        if code.value != 259:
            return False
        creation, exited, system, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, *map(ctypes.byref, (creation, exited, system, user))):
            return True
        windows_ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        started_at = windows_ticks / 10_000_000 - 11_644_473_600
        return started_at <= state["created_at"] + 1
    finally:
        kernel.CloseHandle(handle)


def url(state):
    return f"http://127.0.0.1:{state['port']}"


def control(state, action="status"):
    request = Request(url(state) + "/__expim_launcher/" + action,
                      headers={"Authorization": "Bearer " + state["token"]},
                      method="GET" if action == "status" else "POST")
    try:
        with OPEN.open(request, timeout=0.6) as response:
            value = json.load(response)
        if value["instance"] == IDENTITY and value["pid"] == state["pid"]:
            return value
    except (OSError, URLError, ValueError, KeyError, TypeError):
        pass
    return None


def ready(state):
    status = control(state)
    if not status or status.get("stopping"):
        return False
    try:
        with OPEN.open(url(state) + "/api/health", timeout=0.6) as response:
            return json.load(response) == {"status": "ok"}
    except (OSError, URLError, ValueError):
        return False


def ensure_venv():
    if not VENV_PYTHON.is_file():
        if VENV.exists():
            raise LaunchError(f"Окружение {VENV.name} неполное. Переименуйте только эту папку и повторите запуск.")
        result = command([sys.executable, "-m", "venv", str(VENV)], timeout=90)
        if result.returncode:
            raise LaunchError(f"Не удалось создать {VENV.name}. Проверьте свободное место, доступ на запись и модуль venv.")
    probe = "import sys,pathlib; sys.exit(pathlib.Path(sys.prefix).resolve()!=pathlib.Path(sys.argv[1]).resolve())"
    if command([str(VENV_PYTHON), "-c", probe, str(VENV)], timeout=15, quiet=True).returncode:
        raise LaunchError(f"Окружение {VENV.name} повреждено или перенесено. Переименуйте только эту папку и запустите снова.")


def dependencies_ok():
    python = str(VENV_PYTHON)
    return (command([python, "-c", CHECK_DEPS], timeout=20, quiet=True).returncode == 0
            and command([python, "-m", "pip", "check"], timeout=20, quiet=True).returncode == 0)


def prepare_dependencies():
    print("Проверка зависимостей…", flush=True)
    ensure_venv()
    if dependencies_ok():
        logging.info("Python dependencies are complete; no installation")
        return
    print(f"Установка библиотек проекта в {VENV.name}…", flush=True)
    result = command([str(VENV_PYTHON), "-m", "pip", "install", "--disable-pip-version-check",
                      "--timeout", "15", "--retries", "1", "-r", "requirements.txt"], timeout=300)
    if result.returncode or not dependencies_ok():
        raise LaunchError("Не удалось установить библиотеки Python. Проверьте интернет и доступ к PyPI, затем повторите запуск.")


def refresh_windows_path():
    parts = []
    for hive, key in (
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, "Environment"),
    ):
        try:
            with winreg.OpenKey(hive, key) as handle:
                parts.extend(os.path.expandvars(winreg.QueryValueEx(handle, "Path")[0]).split(os.pathsep))
        except FileNotFoundError:
            pass
    old = os.environ.get("PATH", "").split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join(dict.fromkeys(part for part in old + parts if part))


def find_node():
    directories = os.environ.get("PATH", "").split(os.pathsep)
    directories.extend(str(Path(os.environ[key]) / "nodejs") for key in ("ProgramFiles", "ProgramFiles(x86)")
                       if key in os.environ)
    for directory in dict.fromkeys(filter(None, directories)):
        node, npm = Path(directory) / "node.exe", Path(directory) / "npm.cmd"
        if not (node.is_file() and npm.is_file()):
            continue
        os.environ["PATH"] = str(node.parent) + os.pathsep + os.environ.get("PATH", "")
        node_version = command([str(node), "-p", "process.versions.node"], timeout=10, quiet=True)
        npm_version = command([str(npm), "--version"], timeout=15, quiet=True)
        if (node_version.returncode == npm_version.returncode == 0
                and node_version.stdout.split(".")[0].strip().isdigit()
                and npm_version.stdout.split(".")[0].strip().isdigit()
                and int(node_version.stdout.split(".")[0]) >= 22 and int(npm_version.stdout.split(".")[0]) >= 9):
            return npm
    return None


def prepare_frontend():
    print("Подготовка приложения…", flush=True)
    frontend = ROOT / "frontend"
    dist = frontend / "dist"
    if (dist / "index.html").is_file() and any((dist / "assets").glob("*.js")):
        logging.info("Using compiled frontend; Node.js is not needed")
        return
    if not WINDOWS:
        raise LaunchError("Готовый интерфейс отсутствует. Распакуйте полный архив или выполните npm ci и npm run build в папке frontend.")
    npm = find_node()
    if not npm:
        message = "Для сборки нужны Node.js 22+ и npm 9+. Скачайте LTS с https://nodejs.org/ или распакуйте полный архив."
        print("Готовая сборка интерфейса отсутствует. Совместимые Node.js и npm не найдены.", flush=True)
        winget = shutil.which("winget.exe")
        if not winget:
            raise LaunchError("WinGet не найден. " + message)
        try:
            answer = input("Установить Node.js LTS через WinGet? [y/N]: ").strip().casefold()
        except EOFError:
            answer = ""
        if answer not in {"y", "yes", "д", "да"}:
            raise LaunchError("Установка отменена. " + message)
        if install_command([winget, "install", "--id", "OpenJS.NodeJS.LTS", "--exact", "--source", "winget",
                            "--log", str(LOG_DIR / "winget-node.log")]):
            raise LaunchError("WinGet не установил Node.js. Проверьте интернет и logs/winget-node.log. " + message)
        refresh_windows_path()
        npm = find_node()
        if not npm:
            raise LaunchError("Node.js после установки не найден. Перезапустите START.bat. " + message)
    print("Сборка интерфейса…", flush=True)
    if (command([str(npm), "ci", "--no-audit", "--no-fund"], cwd=frontend, timeout=300).returncode
            or command([str(npm), "run", "build"], cwd=frontend, timeout=180).returncode
            or not (dist / "index.html").is_file()):
        raise LaunchError("Не удалось собрать интерфейс. Проверьте интернет или распакуйте полный архив с готовой сборкой.")


def show(state, no_browser):
    address = url(state)
    print(f"Приложение готово. Адрес: {address}", flush=True)
    if no_browser:
        return
    if WINDOWS:
        if not webbrowser.open(address, new=2):
            print("Не удалось открыть браузер. Скопируйте адрес выше в адресную строку.", flush=True)
    elif (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and shutil.which("xdg-open"):
        try:
            with (LOG_DIR / "browser.log").open("ab") as output:
                subprocess.Popen(["xdg-open", address], stdin=subprocess.DEVNULL,
                                 stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError:
            logging.exception("xdg-open failed")
            print("Не удалось открыть браузер. Скопируйте адрес выше в адресную строку.", flush=True)


def start(no_browser):
    existing = read_state()
    if existing and ready(existing):
        print("Этот экземпляр EXPIM уже запущен.", flush=True)
        show(existing, no_browser)
        return
    if existing and process_is_live(existing):
        raise LaunchError("Предыдущий экземпляр ещё запускается или завершает работу. Повторите команду позже.")
    prepare_dependencies()
    prepare_frontend()
    print("Запуск сервера…", flush=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    server_log = LOG_DIR / f"server-{stamp}.log"
    token = secrets.token_hex(32)
    env = dict(os.environ, EXPIM_LAUNCH_TOKEN=token, EXPIM_LAUNCH_INSTANCE=IDENTITY, PYTHONUTF8="1")
    with server_log.open("wb") as output:
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {"start_new_session": True}
        process = subprocess.Popen([str(VENV_PYTHON), "-u", "-m", "launcher.server"], cwd=ROOT, env=env,
                                   stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, **options)
    logging.info("Started Python pid %s; details in %s", process.pid, server_log)
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise LaunchError(f"Сервер завершился при запуске. Подробности: logs/{server_log.name}.")
        state = read_state()
        # The Windows venv redirector can spawn the real interpreter with another PID.
        if state and state["token"] == token and ready(state):
            show(state, no_browser)
            return
        time.sleep(0.2)
    raise LaunchError(f"Сервер не подтвердил готовность вовремя. Проверьте logs/{server_log.name}, затем повторите запуск.")


def stop():
    state = read_state()
    if not state or not process_is_live(state):
        print("У этой папки нет запущенного экземпляра EXPIM.", flush=True)
        return
    status = control(state)
    if not status:
        raise LaunchError("Не удалось подтвердить принадлежность сервера. Остановка не выполнена.")
    if not status.get("stopping") and not control(state, "stop"):
        raise LaunchError("Сервер не подтвердил остановку. Повторите команду остановки позже.")
    deadline = time.monotonic() + 18
    while time.monotonic() < deadline:
        if read_state() is None or not process_is_live(state):
            print("Этот экземпляр EXPIM остановлен. Данные сохранены.", flush=True)
            return
        time.sleep(0.2)
    raise LaunchError("Сервер ещё завершает текущие запросы. Повторите команду остановки позже.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("start", "stop"))
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not WINDOWS and os.geteuid() == 0:
        print("Запустите EXPIM от обычного пользователя, без sudo.", flush=True)
        return 1
    LOG_DIR.mkdir(exist_ok=True)
    logging.basicConfig(filename=LOG_DIR / "launcher.log", encoding="utf-8", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        with lifecycle_lock():
            if args.action == "start":
                start(args.no_browser)
            else:
                stop()
        return 0
    except LaunchError as exc:
        logging.error("%s", exc)
        print(f"Ошибка: {exc}\nЖурнал: logs/launcher.log", flush=True)
        return 1
    except Exception:
        logging.exception("Unexpected launcher failure")
        print("Не удалось выполнить команду. Проверьте права на папку, свободное место и logs/launcher.log.", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
