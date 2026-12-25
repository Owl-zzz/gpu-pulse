"""Agentless SSH GPU telemetry collector using system `ssh` + compact remote probe."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from server.config import ConfigManager
from server.store import TelemetryStore

logger = logging.getLogger("gpu_monitor.ssh")

_NUM_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")

# Single compact POSIX shell script run remotely over SSH (no Python required on target!).
REMOTE_PROBE_SCRIPT = r"""
echo "===META==="
hostname 2>/dev/null || echo unknown
if [ -r /etc/os-release ]; then
  grep '^PRETTY_NAME=' /etc/os-release | head -n1 | cut -d= -f2- | tr -d '"'
else
  uname -sr
fi
nproc 2>/dev/null || echo 1
cat /proc/loadavg 2>/dev/null || echo "0 0 0"
cat /proc/uptime 2>/dev/null || echo "0 0"
awk '/^MemTotal:|^MemAvailable:|^MemFree:/ {print $1,$2}' /proc/meminfo 2>/dev/null || true
echo "===CPU==="
awk '/^cpu / {print $2,$3,$4,$5,$6,$7,$8}' /proc/stat 2>/dev/null || true
echo "===NVIDIA_HDR==="
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -n1
  nvidia-smi 2>/dev/null | awk -F'CUDA Version: ' '/CUDA Version:/ {print $2}' | awk '{print $1}' | head -n1
  echo "===GPUS==="
  nvidia-smi --query-gpu=index,uuid,name,pci.bus_id,utilization.gpu,utilization.memory,memory.used,memory.total,temperature.gpu,fan.speed,power.draw,power.limit,pstate,clocks.current.sm,clocks.current.memory --format=csv,noheader,nounits 2>/dev/null || true
  echo "===PROCS==="
  nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_gpu_memory --format=csv,noheader,nounits 2>/dev/null || true
  echo "===PS==="
  PIDS=$(nvidia-smi --query-compute-apps=pid --format=csv,noheader,nounits 2>/dev/null | tr -d ' ' | sort -u | paste -sd, -)
  if [ -n "$PIDS" ]; then
    ps -p "$PIDS" -o pid=,user=,args= 2>/dev/null || true
  fi
else
  echo "NO_NVIDIA_SMI"
fi
"""


def _num(raw: str, default: float = 0.0) -> float:
    cleaned = raw.strip()
    if not cleaned or cleaned.upper() in ("N/A", "[N/A]", "[NOT SUPPORTED]", "NONE"):
        return default
    m = _NUM_RE.search(cleaned)
    if not m:
        return default
    try:
        return float(m.group(0))
    except ValueError:
        return default


def _opt_int(raw: str) -> Optional[int]:
    cleaned = raw.strip()
    if not cleaned or cleaned.upper() in ("N/A", "[N/A]", "[NOT SUPPORTED]", "NONE"):
        return None
    m = _NUM_RE.search(cleaned)
    if not m:
        return None
    try:
        return int(round(float(m.group(0))))
    except ValueError:
        return None


def parse_remote_probe_output(
    node_cfg: Dict[str, Any],
    output: str,
    prev_cpu: Optional[Tuple[int, int]] = None,
) -> Tuple[Dict[str, Any], Optional[Tuple[int, int]]]:
    """Parse stdout from REMOTE_PROBE_SCRIPT into normalized telemetry payload."""
    sections: Dict[str, List[str]] = {}
    current = ""
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("===") and stripped.endswith("==="):
            current = stripped.strip("=")
            sections[current] = []
        elif current:
            sections[current].append(line)

    meta = [l.strip() for l in sections.get("META", []) if l.strip()]
    hostname = meta[0] if len(meta) > 0 else node_cfg.get("name") or node_cfg["host"]
    os_name = meta[1] if len(meta) > 1 else ""
    cpu_cores = int(round(_num(meta[2], 1))) if len(meta) > 2 else 1

    load_parts = meta[3].split() if len(meta) > 3 else []
    load_1m = round(_num(load_parts[0]), 2) if len(load_parts) > 0 else 0.0
    load_5m = round(_num(load_parts[1]), 2) if len(load_parts) > 1 else 0.0
    load_15m = round(_num(load_parts[2]), 2) if len(load_parts) > 2 else 0.0

    uptime_parts = meta[4].split() if len(meta) > 4 else []
    uptime_seconds = int(_num(uptime_parts[0], 0)) if uptime_parts else 0

    mem_map: Dict[str, int] = {}
    for line in meta[5:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            mem_map[parts[0].rstrip(":")] = int(parts[1])
    mem_total_kb = mem_map.get("MemTotal", 0)
    mem_avail_kb = mem_map.get("MemAvailable", mem_map.get("MemFree", 0))
    mem_used_kb = max(0, mem_total_kb - mem_avail_kb)

    cpu_percent = round(min(100.0, (load_1m / max(1, cpu_cores)) * 100.0), 1)
    next_cpu = prev_cpu
    cpu_lines = [l.strip() for l in sections.get("CPU", []) if l.strip()]
    if cpu_lines:
        nums = [int(x) for x in cpu_lines[0].split() if x.isdigit()]
        if len(nums) >= 4:
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total = sum(nums)
            next_cpu = (idle, total)
            if prev_cpu is not None:
                d_idle = idle - prev_cpu[0]
                d_total = total - prev_cpu[1]
                if d_total > 0:
                    cpu_percent = round(max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0)), 1)

    hdr_lines = [l.strip() for l in sections.get("NVIDIA_HDR", []) if l.strip()]
    error: Optional[str] = None
    driver_version = ""
    cuda_version = ""
    gpus: List[Dict[str, Any]] = []

    if hdr_lines and hdr_lines[0] == "NO_NVIDIA_SMI":
        error = "远端未找到 nvidia-smi"
    else:
        if len(hdr_lines) >= 1:
            driver_version = hdr_lines[0]
        if len(hdr_lines) >= 2:
            cuda_version = hdr_lines[1]

        pid_info: Dict[int, Tuple[str, str]] = {}
        for line in sections.get("PS", []):
            stripped = line.strip()
            if not stripped:
                continue
            parts = stripped.split(None, 2)
            if len(parts) >= 2 and parts[0].isdigit():
                pid_info[int(parts[0])] = (parts[1], parts[2][:240] if len(parts) > 2 else "")

        procs_by_uuid: Dict[str, List[Dict[str, Any]]] = {}
        for line in sections.get("PROCS", []):
            if not line.strip():
                continue
            cols = [c.strip() for c in line.split(",")]
            if len(cols) < 4:
                continue
            uuid, pid_s, pname_raw, mem_s = cols[0], cols[1], cols[2], cols[3]
            pid = int(round(_num(pid_s)))
            user, cmd = pid_info.get(pid, ("-", pname_raw[:240]))
            pname = os.path.basename(pname_raw.split()[0]) if pname_raw else "unknown"
            procs_by_uuid.setdefault(uuid, []).append(
                {
                    "pid": pid,
                    "user": user,
                    "name": pname,
                    "command": cmd or pname_raw[:240],
                    "memory_used_mb": int(round(_num(mem_s))),
                    "type": "C",
                }
            )

        for row_idx, line in enumerate(sections.get("GPUS", [])):
            if not line.strip():
                continue
            cols = [c.strip() for c in line.split(",")]
            if len(cols) < 12:
                continue
            idx = int(round(_num(cols[0], row_idx)))
            uuid = cols[1] or f"{node_cfg['id']}-gpu-{idx}"
            gpus.append(
                {
                    "index": idx,
                    "uuid": uuid,
                    "name": cols[2] or "NVIDIA GPU",
                    "vendor": "nvidia",
                    "pci_bus": cols[3],
                    "utilization_gpu": int(round(_num(cols[4]))),
                    "utilization_memory": int(round(_num(cols[5]))),
                    "memory_used_mb": int(round(_num(cols[6]))),
                    "memory_total_mb": int(round(_num(cols[7]))),
                    "temperature_c": int(round(_num(cols[8]))),
                    "fan_speed_pct": _opt_int(cols[9]),
                    "power_draw_w": round(_num(cols[10]), 1),
                    "power_limit_w": round(_num(cols[11]), 1),
                    "pstate": cols[12] if len(cols) > 12 else "",
                    "clock_sm_mhz": int(round(_num(cols[13]))) if len(cols) > 13 else 0,
                    "clock_mem_mhz": int(round(_num(cols[14]))) if len(cols) > 14 else 0,
                    "processes": procs_by_uuid.get(uuid, []),
                }
            )

    payload = {
        "node_id": node_cfg["id"],
        "hostname": hostname,
        "ip": node_cfg["host"],
        "source": "ssh",
        "tags": list(node_cfg.get("tags") or []),
        "timestamp": time.time(),
        "os": os_name,
        "driver_version": driver_version,
        "cuda_version": cuda_version,
        "host": {
            "cpu_percent": cpu_percent,
            "cpu_cores": cpu_cores,
            "memory_used_gb": round(mem_used_kb / (1024 * 1024), 2),
            "memory_total_gb": round(mem_total_kb / (1024 * 1024), 2),
            "load_1m": load_1m,
            "load_5m": load_5m,
            "load_15m": load_15m,
            "uptime_seconds": uptime_seconds,
        },
        "gpus": gpus,
        "error": error,
    }
    return payload, next_cpu


def _resolve_ssh_binary() -> str:
    found = shutil.which("ssh")
    if found:
        return found
    if sys.platform == "win32":
        win_ssh = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe")
        if os.path.exists(win_ssh):
            return win_ssh
    return "ssh"


def _build_ssh_command(node_cfg: Dict[str, Any], timeout_sec: int = 6) -> List[str]:
    cmd = [
        _resolve_ssh_binary(),
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        f"ConnectTimeout={timeout_sec}",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
    ]
    # OpenSSH on Windows does not support Unix ControlMaster multiplexing sockets.
    if sys.platform != "win32":
        cmd.extend(
            [
                "-o",
                "ControlMaster=auto",
                "-o",
                "ControlPersist=120",
                "-o",
                "ControlPath=/tmp/gm-ssh-%C",
            ]
        )
    cmd.extend(["-p", str(int(node_cfg.get("port") or 22))])
    identity = str(node_cfg.get("identity_file") or "").strip()
    if identity:
        cmd.extend(["-i", os.path.expanduser(identity)])
    proxy_jump = str(node_cfg.get("proxy_jump") or "").strip()
    if proxy_jump:
        cmd.extend(["-J", proxy_jump])

    user = str(node_cfg.get("user") or "root").strip()
    host = str(node_cfg["host"]).strip()
    cmd.append(f"{user}@{host}")
    cmd.append("sh -s")
    return cmd


def probe_ssh_node(
    node_cfg: Dict[str, Any],
    prev_cpu: Optional[Tuple[int, int]] = None,
    timeout_sec: int = 8,
) -> Tuple[Dict[str, Any], Optional[Tuple[int, int]]]:
    """Execute one SSH probe against a remote GPU server."""
    cmd = _build_ssh_command(node_cfg, timeout_sec=min(6, timeout_sec))
    run_kwargs: Dict[str, Any] = {}
    if sys.platform == "win32":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        proc = subprocess.run(
            cmd,
            input=REMOTE_PROBE_SCRIPT,
            text=True,
            capture_output=True,
            timeout=timeout_sec,
            check=False,
            **run_kwargs,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            return (
                {
                    "node_id": node_cfg["id"],
                    "hostname": node_cfg.get("name") or node_cfg["host"],
                    "ip": node_cfg["host"],
                    "source": "ssh",
                    "tags": list(node_cfg.get("tags") or []),
                    "timestamp": time.time(),
                    "host": {},
                    "gpus": [],
                    "error": f"SSH 连接失败: {err[:180]}",
                },
                prev_cpu,
            )
        return parse_remote_probe_output(node_cfg, proc.stdout, prev_cpu=prev_cpu)
    except subprocess.TimeoutExpired:
        return (
            {
                "node_id": node_cfg["id"],
                "hostname": node_cfg.get("name") or node_cfg["host"],
                "ip": node_cfg["host"],
                "source": "ssh",
                "tags": list(node_cfg.get("tags") or []),
                "timestamp": time.time(),
                "host": {},
                "gpus": [],
                "error": f"SSH 采集超时 (>{timeout_sec}s)",
            },
            prev_cpu,
        )
    except FileNotFoundError:
        return (
            {
                "node_id": node_cfg["id"],
                "hostname": node_cfg.get("name") or node_cfg["host"],
                "ip": node_cfg["host"],
                "source": "ssh",
                "tags": list(node_cfg.get("tags") or []),
                "timestamp": time.time(),
                "host": {},
                "gpus": [],
                "error": "本机未找到 ssh 客户端命令",
            },
            prev_cpu,
        )


class SSHCollectorManager:
    """Manages one lightweight background polling thread per enabled SSH GPU server."""

    def __init__(self, config: ConfigManager, store: TelemetryStore) -> None:
        self._config = config
        self._store = store
        self._lock = threading.Lock()
        self._workers: Dict[str, Tuple[threading.Event, threading.Thread, Dict[str, Any]]] = {}

    def start(self) -> None:
        self.sync()

    def stop(self) -> None:
        with self._lock:
            items = list(self._workers.items())
            self._workers.clear()
        for _, (stop_ev, _, _) in items:
            stop_ev.set()
        for _, (_, thread, _) in items:
            thread.join(timeout=2.0)

    def sync(self) -> None:
        """Reconcile running SSH poller threads with current config.ssh_nodes."""
        desired = {
            n["id"]: n
            for n in self._config.list_ssh_nodes()
            if n.get("enabled", True)
        }
        to_stop: List[Tuple[threading.Event, threading.Thread]] = []

        with self._lock:
            for nid in list(self._workers.keys()):
                stop_ev, thread, old_cfg = self._workers[nid]
                if nid not in desired or desired[nid] != old_cfg:
                    stop_ev.set()
                    to_stop.append((stop_ev, thread))
                    del self._workers[nid]

            for nid, cfg in desired.items():
                if nid not in self._workers:
                    stop_ev = threading.Event()
                    thread = threading.Thread(
                        target=self._poll_loop,
                        args=(cfg, stop_ev),
                        name=f"ssh-poll-{nid}",
                        daemon=True,
                    )
                    self._workers[nid] = (stop_ev, thread, cfg)
                    thread.start()

        for _, thread in to_stop:
            thread.join(timeout=1.5)

    def _poll_loop(self, node_cfg: Dict[str, Any], stop_ev: threading.Event) -> None:
        interval = max(1.0, float(node_cfg.get("interval_sec") or 3.0))
        prev_cpu: Optional[Tuple[int, int]] = None
        logger.info("SSH collector started for %s (%s@%s)", node_cfg["id"], node_cfg["user"], node_cfg["host"])
        while not stop_ev.is_set():
            started = time.monotonic()
            payload, prev_cpu = probe_ssh_node(node_cfg, prev_cpu=prev_cpu)
            self._store.ingest(payload)
            elapsed = time.monotonic() - started
            stop_ev.wait(max(0.2, interval - elapsed))
        logger.info("SSH collector stopped for %s", node_cfg["id"])
