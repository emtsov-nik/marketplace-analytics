"""Private supervisor for the desktop launcher. The application remains a normal ASGI app."""

import errno
import hmac
import json
import os
import socket
import time

import uvicorn

from launcher.main import ROOT, STATE


PREFERRED_PORT = 8033
STATUS = "/__expim_launcher/status"
STOP = "/__expim_launcher/stop"


def listener():
    server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server_socket.bind(("127.0.0.1", PREFERRED_PORT))
        except OSError as exc:
            # Windows can report EACCES instead of EADDRINUSE for exclusive binds.
            if exc.errno not in (errno.EADDRINUSE, errno.EACCES, 10048, 10013):
                raise
            server_socket.bind(("127.0.0.1", 0))
        server_socket.listen(socket.SOMAXCONN)
        return server_socket
    except BaseException:
        server_socket.close()
        raise


def control(app, server, token, identity):
    async def wrapped(scope, receive, send):
        path = scope.get("path")
        if scope["type"] != "http" or path not in (STATUS, STOP):
            return await app(scope, receive, send)
        auth = dict(scope["headers"]).get(b"authorization", b"")
        trusted = hmac.compare_digest(auth, b"Bearer " + token.encode("ascii"))
        expected_method = "GET" if path == STATUS else "POST"
        if not trusted or scope["method"] != expected_method:
            await send({"type": "http.response.start", "status": 404, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        if path == STOP:
            server.should_exit = True
        payload = json.dumps({"instance": identity, "pid": os.getpid(), "stopping": server.should_exit}).encode()
        await send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", b"application/json"), (b"cache-control", b"no-store"),
        ]})
        await send({"type": "http.response.body", "body": payload})
    return wrapped


def main():
    # Load these before the FastAPI app because db.py resolves its data directory on import.
    os.environ["EXPIM_DATA_DIR"] = str(ROOT / "data")
    token = os.environ.pop("EXPIM_LAUNCH_TOKEN")
    identity = os.environ.pop("EXPIM_LAUNCH_INSTANCE")
    state = STATE

    with listener() as server_socket:
        port = server_socket.getsockname()[1]
        initial = {"port": port, "pid": os.getpid(), "token": token,
                   "instance": identity, "created_at": time.time()}
        pending = state.with_name(f"instance-{os.getpid()}.tmp")
        pending.write_text(json.dumps(initial), encoding="utf-8")
        pending.replace(state)
        try:
            from backend.main import app

            config = uvicorn.Config(app, host="127.0.0.1", port=port,
                                    timeout_graceful_shutdown=10, proxy_headers=False)
            server = uvicorn.Server(config)
            config.app = control(app, server, token, identity)
            server.run(sockets=[server_socket])
            if not server.started:
                raise RuntimeError("Uvicorn did not complete application startup")
        finally:
            try:
                if json.loads(state.read_text(encoding="utf-8")) == initial:
                    state.unlink()
            except FileNotFoundError:
                pass


if __name__ == "__main__":
    main()
