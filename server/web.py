"""HTTP server providing REST API, Server-Sent Events (SSE) stream, and static Web UI."""

from __future__ import annotations

import hmac
import json
import logging
import mimetypes
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import unquote, urlparse

from server.config import ConfigManager
from server.demo import DemoSimulator
from server.ssh_collector import SSHCollectorManager, probe_ssh_node
from server.store import TelemetryStore

logger = logging.getLogger("gpu_monitor.web")

MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB


class AppContext:
    """Shared application state passed to HTTP request handlers."""

    def __init__(
        self,
        config: ConfigManager,
        store: TelemetryStore,
        ssh_manager: SSHCollectorManager,
        demo_sim: DemoSimulator,
        project_root: Path,
    ) -> None:
        self.config = config
        self.store = store
        self.ssh_manager = ssh_manager
        self.demo_sim = demo_sim
        self.project_root = project_root
        self.web_dir = project_root / "web"
        self.agent_file = project_root / "agent" / "gpu_agent.py"
        self.shutdown_event = threading.Event()


class MonitorHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], app: AppContext) -> None:
        self.app = app
        super().__init__(server_address, MonitorRequestHandler)


class MonitorRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Suppress noisy per-request stderr logs unless DEBUG is enabled
        logger.debug("%s - %s", self.address_string(), fmt % args)

    @property
    def app(self) -> AppContext:
        return self.server.app  # type: ignore[attr-defined]

    def _send_bytes(
        self,
        data: bytes,
        content_type: str,
        status: int = HTTPStatus.OK,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", status=status)

    def _send_error_json(self, message: str, status: int = HTTPStatus.BAD_REQUEST) -> None:
        self._send_json({"ok": False, "error": message}, status=status)

    def _read_json_body(self) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError:
            raise ValueError("Invalid Content-Length header")
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise ValueError("Request body too large")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _check_report_token(self) -> bool:
        expected = str(self.app.config.get("server", "api_token", "") or "").strip()
        if not expected:
            return True
        provided = (self.headers.get("X-API-Token") or "").strip()
        if not provided:
            auth = (self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                provided = auth[7:].strip()
        if not provided:
            return False
        return hmac.compare_digest(provided, expected)

    def _serve_file(self, file_path: Path, content_type_override: Optional[str] = None) -> None:
        if not file_path.exists() or not file_path.is_file():
            self._send_error_json("Not found", status=HTTPStatus.NOT_FOUND)
            return
        data = file_path.read_bytes()
        ctype = content_type_override or mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype = f"{ctype}; charset=utf-8"
        self._send_bytes(data, ctype, status=HTTPStatus.OK)

    def _handle_sse_stream(self) -> None:
        interval = max(0.5, float(self.app.config.get("server", "stream_interval_sec", 2.0)))
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def write_event(event_name: str, payload: Dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            frame = f"event: {event_name}\ndata: {encoded}\n\n".encode("utf-8")
            self.wfile.write(frame)
            self.wfile.flush()

        try:
            init_snap = self.app.store.get_snapshot(include_history=True, sparkline_points=30)
            write_event("init", init_snap)

            while not self.app.shutdown_event.is_set():
                if self.app.shutdown_event.wait(interval):
                    break
                tick_snap = self.app.store.get_snapshot(include_history=False, sparkline_points=0)
                write_event("update", tick_snap)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/health":
            snap = self.app.store.get_snapshot(include_history=False, sparkline_points=0, record_cluster_point=False)
            self._send_json(
                {
                    "ok": True,
                    "status": "healthy",
                    "server_time": time.time(),
                    "demo_enabled": self.app.demo_sim.running,
                    "nodes_total": snap["cluster"]["nodes_total"],
                    "gpus_total": snap["cluster"]["gpus_total"],
                }
            )
            return

        if path == "/api/stream":
            self._handle_sse_stream()
            return

        if path == "/api/snapshot":
            snap = self.app.store.get_snapshot(include_history=True, sparkline_points=30)
            self._send_json(snap)
            return

        if path == "/api/config":
            self._send_json({"ok": True, "config": self.app.config.get_all(mask_secrets=True)})
            return

        if path == "/api/ssh-nodes":
            self._send_json({"ok": True, "ssh_nodes": self.app.config.list_ssh_nodes()})
            return

        if path == "/api/alerts/history":
            self._send_json({"ok": True, "alerts": self.app.store.get_alert_history()})
            return

        if path.startswith("/api/nodes/") and path.endswith("/history"):
            node_id = unquote(path[len("/api/nodes/") : -len("/history")]).strip("/")
            hist = self.app.store.get_node_history(node_id)
            if hist is None:
                self._send_error_json(f"Node '{node_id}' not found", status=HTTPStatus.NOT_FOUND)
                return
            self._send_json({"ok": True, **hist})
            return

        if path == "/agent/gpu_agent.py":
            self._serve_file(self.app.agent_file, content_type_override="text/x-python")
            return

        # Static web files
        if path == "/" or path == "/index.html":
            self._serve_file(self.app.web_dir / "index.html", content_type_override="text/html")
            return

        rel = path.lstrip("/")
        if rel and ".." not in rel and "/" not in rel:
            candidate = (self.app.web_dir / rel).resolve()
            if candidate.parent == self.app.web_dir.resolve() and candidate.exists():
                self._serve_file(candidate)
                return

        self._send_error_json("Endpoint not found", status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/report":
            if not self._check_report_token():
                self._send_error_json("Unauthorized: invalid or missing API token", status=HTTPStatus.UNAUTHORIZED)
                return
            try:
                remote_ip = self.client_address[0] if self.client_address else ""
                node = self.app.store.ingest(body, remote_ip=remote_ip)
                self._send_json({"ok": True, "node_id": node["node_id"], "gpus": len(node["gpus"])})
            except ValueError as exc:
                self._send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/ssh-nodes":
            try:
                saved = self.app.config.upsert_ssh_node(body)
                self.app.ssh_manager.sync()
                self._send_json({"ok": True, "node": saved})
            except ValueError as exc:
                self._send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/ssh-nodes/test":
            host = str(body.get("host") or "").strip()
            if not host:
                self._send_error_json("请填写服务器地址 (host)", status=HTTPStatus.BAD_REQUEST)
                return
            test_cfg = {
                "id": str(body.get("id") or body.get("name") or host).strip(),
                "name": str(body.get("name") or host).strip(),
                "host": host,
                "port": int(body.get("port") or 22),
                "user": str(body.get("user") or "root").strip(),
                "identity_file": str(body.get("identity_file") or "").strip(),
                "proxy_jump": str(body.get("proxy_jump") or "").strip(),
                "tags": [],
            }
            payload, _ = probe_ssh_node(test_cfg, timeout_sec=8)
            ok = not bool(payload.get("error"))
            self._send_json(
                {
                    "ok": ok,
                    "error": payload.get("error"),
                    "hostname": payload.get("hostname"),
                    "os": payload.get("os"),
                    "driver_version": payload.get("driver_version"),
                    "gpu_count": len(payload.get("gpus") or []),
                    "gpus": [g.get("name") for g in (payload.get("gpus") or [])],
                }
            )
            return

        if path == "/api/demo":
            enabled = bool(body.get("enabled"))
            if enabled:
                self.app.config.set_server_option("demo_mode", True, persist=False)
                self.app.demo_sim.start(prefill_points=20)
            else:
                self.app.config.set_server_option("demo_mode", False, persist=False)
                self.app.demo_sim.stop(clear_nodes=True)
            self._send_json({"ok": True, "demo_enabled": self.app.demo_sim.running})
            return

        self._send_error_json("Endpoint not found", status=HTTPStatus.NOT_FOUND)

    def do_PUT(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/alerts/config":
            updated = self.app.config.update_alerts(body)
            self._send_json({"ok": True, "alerts": updated})
            return

        if path.startswith("/api/nodes/") and path.endswith("/alias"):
            node_id = unquote(path[len("/api/nodes/") : -len("/alias")]).strip("/")
            alias = str(body.get("alias") or "")
            self.app.config.set_node_alias(node_id, alias)
            self._send_json({"ok": True, "node_id": node_id, "alias": alias.strip()})
            return

        self._send_error_json("Endpoint not found", status=HTTPStatus.NOT_FOUND)

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path.startswith("/api/ssh-nodes/"):
            node_id = unquote(path[len("/api/ssh-nodes/") :]).strip("/")
            removed = self.app.config.delete_ssh_node(node_id)
            self.app.ssh_manager.sync()
            self.app.store.remove_node(node_id)
            self._send_json({"ok": True, "removed": removed, "node_id": node_id})
            return

        if path.startswith("/api/nodes/"):
            node_id = unquote(path[len("/api/nodes/") :]).strip("/")
            removed = self.app.store.remove_node(node_id)
            self._send_json({"ok": True, "removed": removed, "node_id": node_id})
            return

        self._send_error_json("Endpoint not found", status=HTTPStatus.NOT_FOUND)
