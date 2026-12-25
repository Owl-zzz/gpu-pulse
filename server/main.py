"""Central multi-server GPU monitor server entry point."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

from agent.gpu_agent import collect_snapshot
from server.config import ConfigManager
from server.demo import DemoSimulator
from server.ssh_collector import SSHCollectorManager
from server.store import TelemetryStore
from server.web import AppContext, MonitorHTTPServer


def _start_local_collector(
    store: TelemetryStore,
    stop_event: threading.Event,
    interval_sec: float,
) -> threading.Thread:
    def _loop() -> None:
        while not stop_event.is_set():
            started = time.monotonic()
            payload = collect_snapshot(source="local", tags=["本机"])
            store.ingest(payload)
            elapsed = time.monotonic() - started
            stop_event.wait(max(0.2, interval_sec - elapsed))

    thread = threading.Thread(target=_loop, name="local-gpu-collector", daemon=True)
    thread.start()
    return thread


def _resolve_paths() -> tuple[Path, Path]:
    """Return (resource_root, writable_root), supporting PyInstaller frozen builds."""
    if getattr(sys, "frozen", False):
        resource_root = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        writable_root = Path(sys.executable).resolve().parent
        return resource_root, writable_root
    project_root = Path(__file__).resolve().parent.parent
    return project_root, project_root


def create_server(
    config_path: Optional[str] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
    token: Optional[str] = None,
    demo: Optional[bool] = None,
    local: Optional[bool] = None,
    interval: Optional[float] = None,
) -> MonitorHTTPServer:
    resource_root, writable_root = _resolve_paths()
    resolved_config = config_path or str(writable_root / "config.json")
    config = ConfigManager(resolved_config)

    if host is not None:
        config.set_server_option("host", host)
    if port is not None:
        config.set_server_option("port", port)
    if token is not None:
        config.set_server_option("api_token", token)
    if demo is not None:
        config.set_server_option("demo_mode", demo)
    if local is not None:
        config.set_server_option("local_collect", local)
    if interval is not None:
        config.set_server_option("stream_interval_sec", max(0.5, interval))

    store = TelemetryStore(config)
    ssh_manager = SSHCollectorManager(config, store)
    demo_sim = DemoSimulator(store, interval_sec=float(config.get("server", "stream_interval_sec", 2.0)))

    app = AppContext(
        config=config,
        store=store,
        ssh_manager=ssh_manager,
        demo_sim=demo_sim,
        project_root=resource_root,
    )

    bind_host = str(config.get("server", "host", "0.0.0.0"))
    bind_port = int(config.get("server", "port", 8765))
    httpd = MonitorHTTPServer((bind_host, bind_port), app)

    ssh_manager.start()
    if config.get("server", "demo_mode", False):
        demo_sim.start(prefill_points=20)
    if config.get("server", "local_collect", False):
        _start_local_collector(
            store,
            app.shutdown_event,
            float(config.get("server", "local_interval_sec", 2.0)),
        )
    return httpd


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Multi-Server Real-Time GPU Monitor Web Server")
    parser.add_argument("--config", default=None, help="Path to config.json (default: ./config.json)")
    parser.add_argument("--host", default=None, help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default: 8765)")
    parser.add_argument("--token", default=os.environ.get("GPU_MONITOR_TOKEN"), help="Optional API token for agent reports")
    parser.add_argument("--demo", action="store_true", default=None, help="Start with realistic simulated 4-server GPU cluster")
    parser.add_argument("--local", action="store_true", default=None, help="Also collect GPUs on this local machine")
    parser.add_argument("--interval", type=float, default=None, help="SSE push interval in seconds (default: 2.0)")
    parser.add_argument("--debug", action="store_true", help="Enable verbose debug logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    httpd = create_server(
        config_path=args.config,
        host=args.host,
        port=args.port,
        token=args.token,
        demo=args.demo,
        local=args.local,
        interval=args.interval,
    )

    def _shutdown(_signum: int, _frame: object) -> None:
        logging.getLogger("gpu_monitor").info("Shutting down server...")
        httpd.app.shutdown_event.set()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    bound_host, bound_port = httpd.server_address[:2]
    display_host = "127.0.0.1" if bound_host in ("0.0.0.0", "") else bound_host
    print(f"============================================================", flush=True)
    print(f"  GPU Cluster Monitor Web Dashboard", flush=True)
    print(f"  URL       : http://{display_host}:{bound_port}", flush=True)
    print(f"  Agent URL : http://{display_host}:{bound_port}/agent/gpu_agent.py", flush=True)
    print(f"  Demo Mode : {'ON (4 simulated nodes, 18 GPUs)' if httpd.app.demo_sim.running else 'OFF'}", flush=True)
    print(f"  SSH Nodes : {len(httpd.app.config.list_ssh_nodes())} configured", flush=True)
    print(f"============================================================", flush=True)

    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.app.shutdown_event.set()
        httpd.app.demo_sim.stop(clear_nodes=False)
        httpd.app.ssh_manager.stop()
        httpd.server_close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
