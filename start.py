"""Build the frontend and serve it alongside the API on Windows, Linux and macOS."""
import os
import shutil
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path


ROOT = Path(__file__).resolve().parent
FRONTEND = ROOT / "frontend"


def main() -> int:
    if any(find_spec(package) is None for package in ("fastapi", "sqlalchemy", "uvicorn", "pydantic")):
        print("Установите зависимости: python -m pip install -r requirements.txt")
        return 2

    env = os.environ.copy()
    portable = next((ROOT / ".node-runtime").glob("node-v*"), None) if os.name == "nt" else None
    if portable:
        env["PATH"] = str(portable) + os.pathsep + env["PATH"]
    npm = shutil.which("npm", path=env["PATH"]) or shutil.which("npm.cmd", path=env["PATH"])
    node = shutil.which("node", path=env["PATH"])
    if not (FRONTEND / "dist" / "index.html").is_file():
        if not npm or not node:
            print("Для первой сборки нужны Node.js 22+ и npm. Также доступен запуск через Docker Compose.")
            return 2
        try:
            subprocess.run([npm, "ci" if (FRONTEND / "package-lock.json").is_file() else "install"],
                           cwd=FRONTEND, env=env, check=True)
            subprocess.run([npm, "run", "build"], cwd=FRONTEND, env=env, check=True)
        except subprocess.CalledProcessError as exc:
            return exc.returncode

    try:
        return subprocess.call([sys.executable, "-m", "uvicorn", "backend.main:app",
                                "--host", "127.0.0.1", "--port", env.get("EXPIM_PORT", "8000")], cwd=ROOT)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
