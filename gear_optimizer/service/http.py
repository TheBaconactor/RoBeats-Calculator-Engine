"""HTTP routes, listener handoff and service lifecycle."""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import os
import shutil
import signal
import socket
import sys
import threading
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import msgspec

from gear_optimizer.service.updater import ServiceUpdater
from gear_optimizer.settings import inherited_listener, pass_listener, paths, service_settings
from gear_optimizer.store import schema

from .catalog import clear_official_charts, list_official_songs
from .errors import RequestError, RequestTooLarge, ServiceNotReady
from .rebuild import catalog_rebuild_status, refresh_data, start_catalog_rebuild
from .runtime import runtime
from .solves import solve_bytes, warm_lookups
from .validation import parse_lookup, parse_prepare
from .workers import REPO_ROOT, _run_root


class RoBeatsMetaServiceHandler(BaseHTTPRequestHandler):
    server_version = "RoBeatsMetaOptimizer/3.0"
    timeout = 60  # a client that stalls mid-body must not pin a thread for the life of the process

    def _authorized(self) -> bool:
        token = service_settings().api_token
        return not token or hmac.compare_digest(self.headers.get("Authorization", ""), f"Bearer {token}")

    def do_GET(self) -> None:
        path = self.path.rstrip("/")
        if path not in {"/songs", "/catalog/rebuild"}:
            self._send(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        elif not self._authorized():
            self._send(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
        elif path == "/catalog/rebuild":
            self._send(HTTPStatus.OK, catalog_rebuild_status())
        else:
            try:
                self._send(HTTPStatus.OK, {"songs": list_official_songs()})
            except Exception as exc:  # noqa: BLE001 - HTTP boundary
                self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_POST(self) -> None:
        path = self.path.rstrip("/")
        if path not in {"/optimize", "/reverse", "/reverse/prepare", "/frontiers/refresh", "/catalog/rebuild"}:
            self._send(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        elif not self._authorized():
            self._send(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
        elif path == "/frontiers/refresh":
            clear_official_charts()
            self.server.updater.request_check()  # type: ignore[attr-defined]  # main() sets it before serving
            self._send(HTTPStatus.ACCEPTED, {"queued": True})
        elif path == "/catalog/rebuild":
            try:
                self._send(HTTPStatus.ACCEPTED, start_catalog_rebuild())
            except Exception as exc:  # noqa: BLE001 - HTTP boundary
                self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
        elif path == "/reverse":
            self._answer(lambda request: runtime().lookups.lookup(parse_lookup(request)))
        elif path == "/reverse/prepare":
            self._answer(lambda request: runtime().lookups.lookup(parse_prepare(request)))
        else:
            self._answer(solve_bytes)

    def _answer(self, work: Callable[[dict[str, Any]], dict[str, Any] | bytes]) -> None:
        try:
            self._send(HTTPStatus.OK, work(self._read_json()))
        except RequestTooLarge as exc:
            self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": str(exc)})
        except RequestError as exc:
            self._send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except ServiceNotReady as exc:
            self._send(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - HTTP boundary
            self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def _read_json(self) -> dict[str, Any]:
        length = self.headers.get("Content-Length")
        if not length or not length.isdigit():
            raise RequestError("missing Content-Length")
        limit = service_settings().max_body_bytes
        if int(length) > limit:
            raise RequestTooLarge(f"request body exceeds {limit} bytes")
        try:
            request = msgspec.json.decode(self.rfile.read(int(length)))
        except (UnicodeDecodeError, msgspec.DecodeError) as exc:
            raise RequestError(f"invalid JSON body: {exc}") from exc
        if not isinstance(request, dict):
            raise RequestError("request body must be a JSON object")
        return request

    def _send(self, status: HTTPStatus, payload: dict[str, Any] | bytes) -> None:
        body = payload if isinstance(payload, bytes) else msgspec.json.encode(payload)
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("[robeatsmeta-service] " + (fmt % args) + "\n")


def _http_server(host: str, port: int) -> ThreadingHTTPServer:
    """The service's HTTP server. After a self-update exec it serves on the socket the previous image handed over: the
    port is never unbound, so a supervisor watching the port owner never starts a second service."""
    inherited = inherited_listener()
    if not inherited:
        return ThreadingHTTPServer((host, port), RoBeatsMetaServiceHandler)
    server = ThreadingHTTPServer((host, port), RoBeatsMetaServiceHandler, bind_and_activate=False)
    server.socket.close()
    server.socket = socket.socket(fileno=int(inherited))
    server.server_address = server.socket.getsockname()
    server.server_name, server.server_port = host, port
    return server


def main(argv: list[str] | None = None) -> int:
    settings = service_settings()
    parser = argparse.ArgumentParser(description="RoBeatsMeta optimizer service")
    parser.add_argument("--host", default=settings.host)
    parser.add_argument("--port", type=int, default=settings.port)
    args = parser.parse_args(argv)
    try:
        loopback_bind = ipaddress.ip_address(args.host).is_loopback
    except ValueError:
        loopback_bind = args.host.strip().lower() == "localhost"
    if not loopback_bind and not settings.api_token:
        raise RuntimeError("ROBEATSMETA_OPTIMIZER_API_TOKEN is required for a non-loopback bind")
    # launchd runs a single instance, so anything here was orphaned by a crash.
    shutil.rmtree(_run_root(), ignore_errors=True)
    schema.ensure(paths().database)
    server = _http_server(args.host, args.port)
    server.daemon_threads = True
    restart_revision: list[str] = []
    serving = threading.Event()

    def restart(commit: str) -> None:
        restart_revision[:] = [commit]

        def shutdown_when_serving() -> None:
            if serving.wait(timeout=30):
                server.shutdown()

        threading.Thread(target=shutdown_when_serving, name="service-restart", daemon=True).start()

    def handle_shutdown_signal(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, name="service-signal-shutdown", daemon=True).start()

    signal.signal(signal.SIGINT, handle_shutdown_signal)
    signal.signal(signal.SIGTERM, handle_shutdown_signal)
    updater = ServiceUpdater(REPO_ROOT, drain=runtime().drain, resume=runtime().resume, restart=restart, refresh=refresh_data)
    server.updater = updater  # type: ignore[attr-defined]
    threading.Thread(target=updater.serve_forever, name="service-updater", daemon=True).start()
    threading.Thread(target=warm_lookups, name="lookup-warmup", daemon=True).start()
    print(f"[robeatsmeta-service] listening on http://{args.host}:{args.port}", flush=True)
    try:
        serving.set()
        server.serve_forever()  # SIGINT/SIGTERM shut it down through handle_shutdown_signal
    finally:
        runtime().stop()
        updater.stop()
        if not restart_revision:
            server.server_close()
    if restart_revision:
        print(f"[robeatsmeta-service] restarting into fetched revision {restart_revision[0][:12]}", flush=True)
        # The next image serves on this listening socket (connections wait in its backlog meanwhile).
        server.socket.set_inheritable(True)
        pass_listener(server.socket.fileno())
        command = list(sys.argv[1:] if argv is None else argv)
        os.execv(sys.executable, [sys.executable, "-m", "gear_optimizer.robeatsmeta_service", *command])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
