"""In-memory telemetry store, time-series history, alert engine, and webhook dispatcher."""

from __future__ import annotations

from collections import deque
import copy
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Deque, Dict, List, Optional, Tuple

from server.config import ConfigManager

logger = logging.getLogger("gpu_monitor.store")


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(round(float(val)))
    except (TypeError, ValueError):
        return default


def normalize_payload(payload: Dict[str, Any], remote_ip: str = "") -> Dict[str, Any]:
    """Validate and normalize an incoming telemetry report from an agent, SSH, or local collector."""
    now = time.time()
    hostname = str(payload.get("hostname") or payload.get("node_id") or "unknown-node").strip()
    node_id = str(payload.get("node_id") or hostname).strip()
    if not node_id:
        raise ValueError("Missing node_id or hostname")

    raw_host = payload.get("host") if isinstance(payload.get("host"), dict) else {}
    host = {
        "cpu_percent": round(max(0.0, min(100.0, _safe_float(raw_host.get("cpu_percent")))), 1),
        "cpu_cores": max(0, _safe_int(raw_host.get("cpu_cores"))),
        "memory_used_gb": round(max(0.0, _safe_float(raw_host.get("memory_used_gb"))), 2),
        "memory_total_gb": round(max(0.0, _safe_float(raw_host.get("memory_total_gb"))), 2),
        "load_1m": round(max(0.0, _safe_float(raw_host.get("load_1m"))), 2),
        "load_5m": round(max(0.0, _safe_float(raw_host.get("load_5m"))), 2),
        "load_15m": round(max(0.0, _safe_float(raw_host.get("load_15m"))), 2),
        "uptime_seconds": max(0, _safe_int(raw_host.get("uptime_seconds"))),
    }

    gpus: List[Dict[str, Any]] = []
    raw_gpus = payload.get("gpus") if isinstance(payload.get("gpus"), list) else []
    for idx, g in enumerate(raw_gpus):
        if not isinstance(g, dict):
            continue
        mem_used = max(0, _safe_int(g.get("memory_used_mb")))
        mem_total = max(0, _safe_int(g.get("memory_total_mb")))
        mem_pct = round((mem_used / mem_total) * 100.0, 1) if mem_total > 0 else 0.0

        fan_raw = g.get("fan_speed_pct")
        fan_val: Optional[int] = None if fan_raw is None or fan_raw == "" else max(0, min(100, _safe_int(fan_raw)))

        processes: List[Dict[str, Any]] = []
        raw_procs = g.get("processes") if isinstance(g.get("processes"), list) else []
        for p in raw_procs:
            if not isinstance(p, dict):
                continue
            processes.append(
                {
                    "pid": _safe_int(p.get("pid")),
                    "user": str(p.get("user") or "-").strip(),
                    "name": str(p.get("name") or "unknown").strip(),
                    "command": str(p.get("command") or p.get("name") or "").strip()[:240],
                    "memory_used_mb": max(0, _safe_int(p.get("memory_used_mb"))),
                    "type": str(p.get("type") or "C").strip(),
                }
            )
        processes.sort(key=lambda item: item["memory_used_mb"], reverse=True)

        gpus.append(
            {
                "index": _safe_int(g.get("index"), idx),
                "uuid": str(g.get("uuid") or f"{node_id}-gpu-{idx}"),
                "name": str(g.get("name") or "Unknown GPU").strip(),
                "vendor": str(g.get("vendor") or "nvidia").strip().lower(),
                "pci_bus": str(g.get("pci_bus") or "").strip(),
                "utilization_gpu": max(0, min(100, _safe_int(g.get("utilization_gpu")))),
                "utilization_memory": max(0, min(100, _safe_int(g.get("utilization_memory")))),
                "memory_used_mb": mem_used,
                "memory_total_mb": mem_total,
                "memory_pct": mem_pct,
                "temperature_c": _safe_int(g.get("temperature_c")),
                "fan_speed_pct": fan_val,
                "power_draw_w": round(max(0.0, _safe_float(g.get("power_draw_w"))), 1),
                "power_limit_w": round(max(0.0, _safe_float(g.get("power_limit_w"))), 1),
                "pstate": str(g.get("pstate") or "").strip(),
                "clock_sm_mhz": max(0, _safe_int(g.get("clock_sm_mhz"))),
                "clock_mem_mhz": max(0, _safe_int(g.get("clock_mem_mhz"))),
                "processes": processes,
            }
        )
    gpus.sort(key=lambda item: item["index"])

    raw_tags = payload.get("tags") if isinstance(payload.get("tags"), list) else []
    tags = [str(t).strip() for t in raw_tags if str(t).strip()]

    return {
        "node_id": node_id,
        "hostname": hostname,
        "ip": str(payload.get("ip") or remote_ip or "").strip(),
        "source": str(payload.get("source") or "agent").strip().lower(),
        "tags": tags,
        "timestamp": _safe_float(payload.get("timestamp"), now),
        "os": str(payload.get("os") or "").strip(),
        "driver_version": str(payload.get("driver_version") or "").strip(),
        "cuda_version": str(payload.get("cuda_version") or "").strip(),
        "host": host,
        "gpus": gpus,
        "error": str(payload["error"]).strip() if payload.get("error") else None,
    }


class TelemetryStore:
    """Central thread-safe repository for live node telemetry, ring-buffer histories, and alerts."""

    def __init__(self, config: ConfigManager) -> None:
        self._config = config
        self._lock = threading.RLock()
        self._history_size = max(60, int(config.get("server", "history_size", 300)))
        self._nodes: Dict[str, Dict[str, Any]] = {}
        self._node_last_seen: Dict[str, float] = {}
        self._gpu_history: Dict[str, Dict[int, Deque[Dict[str, Any]]]] = {}
        self._node_history: Dict[str, Deque[Dict[str, Any]]] = {}
        self._cluster_history: Deque[Dict[str, Any]] = deque(maxlen=self._history_size)
        self._alert_history: Deque[Dict[str, Any]] = deque(maxlen=150)
        self._active_alert_keys: Dict[str, Dict[str, Any]] = {}
        self._webhook_last_sent: Dict[str, float] = {}
        self._last_cluster_sample_ts: float = 0.0

    def ingest(
        self,
        payload: Dict[str, Any],
        remote_ip: str = "",
        sample_time: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Store normalized node metrics and update per-GPU / per-node history."""
        norm = normalize_payload(payload, remote_ip=remote_ip)
        now = time.time() if sample_time is None else float(sample_time)
        node_id = norm["node_id"]

        with self._lock:
            self._nodes[node_id] = norm
            self._node_last_seen[node_id] = now

            gpus = norm["gpus"]
            node_gpu_hist = self._gpu_history.setdefault(node_id, {})
            for g in gpus:
                gidx = g["index"]
                buf = node_gpu_hist.get(gidx)
                if buf is None:
                    buf = deque(maxlen=self._history_size)
                    node_gpu_hist[gidx] = buf
                buf.append(
                    {
                        "t": round(now, 1),
                        "util": g["utilization_gpu"],
                        "mem_pct": g["memory_pct"],
                        "mem_used_mb": g["memory_used_mb"],
                        "temp": g["temperature_c"],
                        "power": g["power_draw_w"],
                    }
                )

            avg_util = round(sum(g["utilization_gpu"] for g in gpus) / len(gpus), 1) if gpus else 0.0
            total_mem_used = sum(g["memory_used_mb"] for g in gpus)
            total_mem_total = sum(g["memory_total_mb"] for g in gpus)
            vram_pct = round((total_mem_used / total_mem_total) * 100.0, 1) if total_mem_total > 0 else 0.0
            total_power = round(sum(g["power_draw_w"] for g in gpus), 1)
            max_temp = max((g["temperature_c"] for g in gpus), default=0)

            nbuf = self._node_history.get(node_id)
            if nbuf is None:
                nbuf = deque(maxlen=self._history_size)
                self._node_history[node_id] = nbuf
            nbuf.append(
                {
                    "t": round(now, 1),
                    "avg_util": avg_util,
                    "vram_pct": vram_pct,
                    "power_w": total_power,
                    "max_temp": max_temp,
                    "cpu_pct": norm["host"]["cpu_percent"],
                }
            )
        return norm

    def remove_node(self, node_id: str) -> bool:
        with self._lock:
            existed = node_id in self._nodes
            self._nodes.pop(node_id, None)
            self._node_last_seen.pop(node_id, None)
            self._gpu_history.pop(node_id, None)
            self._node_history.pop(node_id, None)
            return existed

    def remove_nodes_by_source(self, source: str) -> int:
        with self._lock:
            to_delete = [nid for nid, node in self._nodes.items() if node.get("source") == source]
            for nid in to_delete:
                self._nodes.pop(nid, None)
                self._node_last_seen.pop(nid, None)
                self._gpu_history.pop(nid, None)
                self._node_history.pop(nid, None)
            return len(to_delete)

    def _is_gpu_free(self, gpu: Dict[str, Any], alerts_cfg: Dict[str, Any]) -> bool:
        util_max = _safe_float(alerts_cfg.get("free_gpu_util_max"), 10.0)
        vram_max = _safe_float(alerts_cfg.get("free_gpu_vram_max_pct"), 10.0)
        return gpu["utilization_gpu"] <= util_max and gpu["memory_pct"] <= vram_max

    def _evaluate_alerts(
        self,
        nodes_out: List[Dict[str, Any]],
        alerts_cfg: Dict[str, Any],
        now: float,
    ) -> List[Dict[str, Any]]:
        temp_warn = _safe_float(alerts_cfg.get("temp_warn_c"), 80.0)
        temp_crit = _safe_float(alerts_cfg.get("temp_crit_c"), 88.0)
        vram_warn = _safe_float(alerts_cfg.get("vram_warn_pct"), 95.0)

        current: Dict[str, Dict[str, Any]] = {}

        for node in nodes_out:
            nid = node["node_id"]
            label = node["display_name"]
            status = node["status"]

            if status == "offline":
                key = f"{nid}:offline"
                current[key] = {
                    "id": key,
                    "severity": "critical",
                    "category": "offline",
                    "node_id": nid,
                    "node_name": label,
                    "gpu_index": None,
                    "message": f"节点 {label} 已离线（{int(node['seconds_since_seen'])}s 未上报）",
                    "timestamp": now,
                }
                continue

            if node.get("error"):
                key = f"{nid}:error"
                current[key] = {
                    "id": key,
                    "severity": "warning",
                    "category": "collector",
                    "node_id": nid,
                    "node_name": label,
                    "gpu_index": None,
                    "message": f"节点 {label} 采集异常：{node['error']}",
                    "timestamp": now,
                }

            for gpu in node["gpus"]:
                gidx = gpu["index"]
                temp = gpu["temperature_c"]
                if temp >= temp_crit:
                    key = f"{nid}:gpu{gidx}:temp"
                    current[key] = {
                        "id": key,
                        "severity": "critical",
                        "category": "temperature",
                        "node_id": nid,
                        "node_name": label,
                        "gpu_index": gidx,
                        "message": f"{label} GPU {gidx} ({gpu['name']}) 温度过高：{temp}°C (阈值 {int(temp_crit)}°C)",
                        "timestamp": now,
                    }
                elif temp >= temp_warn:
                    key = f"{nid}:gpu{gidx}:temp"
                    current[key] = {
                        "id": key,
                        "severity": "warning",
                        "category": "temperature",
                        "node_id": nid,
                        "node_name": label,
                        "gpu_index": gidx,
                        "message": f"{label} GPU {gidx} ({gpu['name']}) 温度偏高：{temp}°C (阈值 {int(temp_warn)}°C)",
                        "timestamp": now,
                    }

                if gpu["memory_pct"] >= vram_warn and gpu["memory_total_mb"] > 0:
                    key = f"{nid}:gpu{gidx}:vram"
                    current[key] = {
                        "id": key,
                        "severity": "warning",
                        "category": "vram",
                        "node_id": nid,
                        "node_name": label,
                        "gpu_index": gidx,
                        "message": f"{label} GPU {gidx} 显存占用 {gpu['memory_pct']}% ({gpu['memory_used_mb']}/{gpu['memory_total_mb']} MiB)",
                        "timestamp": now,
                    }

        new_alerts: List[Dict[str, Any]] = []
        for key, alert in current.items():
            prev = self._active_alert_keys.get(key)
            if prev is None or prev.get("severity") != alert["severity"]:
                alert["first_seen"] = now
                self._alert_history.appendleft(copy.deepcopy(alert))
                new_alerts.append(alert)
            else:
                alert["first_seen"] = prev.get("first_seen", now)

        self._active_alert_keys = current

        if new_alerts:
            self._maybe_send_webhooks(new_alerts, alerts_cfg, now)

        severity_rank = {"critical": 0, "warning": 1, "info": 2}
        result = sorted(
            current.values(),
            key=lambda a: (severity_rank.get(a["severity"], 9), -a["timestamp"]),
        )
        return result

    def _maybe_send_webhooks(
        self,
        alerts: List[Dict[str, Any]],
        alerts_cfg: Dict[str, Any],
        now: float,
    ) -> None:
        webhook_url = str(alerts_cfg.get("webhook_url") or "").strip()
        if not webhook_url:
            return
        webhook_type = str(alerts_cfg.get("webhook_type") or "generic").strip().lower()
        cooldown = max(10.0, _safe_float(alerts_cfg.get("webhook_cooldown_sec"), 300.0))

        to_send: List[Dict[str, Any]] = []
        for alert in alerts:
            last_sent = self._webhook_last_sent.get(alert["id"], 0.0)
            if now - last_sent >= cooldown:
                self._webhook_last_sent[alert["id"]] = now
                to_send.append(alert)

        if not to_send:
            return

        threading.Thread(
            target=self._dispatch_webhook,
            args=(webhook_url, webhook_type, to_send),
            daemon=True,
        ).start()

    @staticmethod
    def _dispatch_webhook(webhook_url: str, webhook_type: str, alerts: List[Dict[str, Any]]) -> None:
        lines = [f"[{a['severity'].upper()}] {a['message']}" for a in alerts]
        summary_text = "GPU 集群监控告警\n" + "\n".join(lines)

        if webhook_type == "feishu":
            body: Dict[str, Any] = {"msg_type": "text", "content": {"text": summary_text}}
        elif webhook_type == "dingtalk":
            body = {"msgtype": "text", "text": {"content": summary_text}}
        elif webhook_type == "slack":
            body = {"text": summary_text}
        elif webhook_type == "wecom":
            body = {"msgtype": "text", "text": {"content": summary_text}}
        else:
            body = {"event": "gpu_monitor_alert", "text": summary_text, "alerts": alerts}

        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            webhook_url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                resp.read(256)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Webhook delivery failed (%s): %s", webhook_url, exc)

    def get_snapshot(
        self,
        include_history: bool = True,
        sparkline_points: int = 30,
        record_cluster_point: bool = True,
        now_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Compute a complete live snapshot of cluster, nodes, GPUs, and active alerts."""
        now = time.time() if now_override is None else float(now_override)
        offline_timeout = max(5.0, float(self._config.get("server", "offline_timeout_sec", 15.0)))
        alerts_cfg = self._config.get_alerts()
        demo_enabled = bool(self._config.get("server", "demo_mode", False))

        with self._lock:
            nodes_out: List[Dict[str, Any]] = []
            cluster_gpus_total = 0
            cluster_gpus_free = 0
            cluster_util_sum = 0.0
            cluster_util_count = 0
            cluster_vram_used = 0
            cluster_vram_total = 0
            cluster_power_draw = 0.0
            cluster_power_limit = 0.0
            cluster_max_temp = 0
            cluster_processes = 0
            nodes_online = 0
            nodes_offline = 0

            for node_id in sorted(self._nodes.keys()):
                raw = self._nodes[node_id]
                last_seen = self._node_last_seen.get(node_id, 0.0)
                age = max(0.0, round(now - last_seen, 1))

                if age > offline_timeout:
                    status = "offline"
                    nodes_offline += 1
                elif raw.get("error"):
                    status = "error"
                    nodes_online += 1
                elif age > offline_timeout * 0.6:
                    status = "stale"
                    nodes_online += 1
                else:
                    status = "online"
                    nodes_online += 1

                alias = self._config.get_node_alias(node_id)
                display_name = alias or raw["hostname"] or node_id

                gpus_out: List[Dict[str, Any]] = []
                node_free_gpus = 0
                node_vram_used = 0
                node_vram_total = 0
                node_power = 0.0
                node_power_limit = 0.0
                node_max_temp = 0
                node_proc_count = 0

                node_gpu_hist = self._gpu_history.get(node_id, {})
                for g in raw["gpus"]:
                    is_free = (status != "offline") and self._is_gpu_free(g, alerts_cfg)
                    if is_free:
                        node_free_gpus += 1
                    node_vram_used += g["memory_used_mb"]
                    node_vram_total += g["memory_total_mb"]
                    node_power += g["power_draw_w"]
                    node_power_limit += g["power_limit_w"]
                    node_max_temp = max(node_max_temp, g["temperature_c"])
                    node_proc_count += len(g["processes"])

                    g_copy = copy.deepcopy(g)
                    g_copy["is_free"] = is_free
                    if sparkline_points > 0:
                        gbuf = node_gpu_hist.get(g["index"])
                        if gbuf:
                            pts = list(gbuf)[-sparkline_points:]
                            g_copy["sparkline"] = [p["util"] for p in pts]
                        else:
                            g_copy["sparkline"] = []
                    gpus_out.append(g_copy)

                gpu_count = len(gpus_out)
                node_avg_util = (
                    round(sum(g["utilization_gpu"] for g in gpus_out) / gpu_count, 1)
                    if gpu_count > 0
                    else 0.0
                )
                node_vram_pct = (
                    round((node_vram_used / node_vram_total) * 100.0, 1) if node_vram_total > 0 else 0.0
                )

                if status != "offline":
                    cluster_gpus_total += gpu_count
                    cluster_gpus_free += node_free_gpus
                    cluster_util_sum += sum(g["utilization_gpu"] for g in gpus_out)
                    cluster_util_count += gpu_count
                    cluster_vram_used += node_vram_used
                    cluster_vram_total += node_vram_total
                    cluster_power_draw += node_power
                    cluster_power_limit += node_power_limit
                    cluster_max_temp = max(cluster_max_temp, node_max_temp)
                    cluster_processes += node_proc_count
                else:
                    cluster_gpus_total += gpu_count
                    cluster_vram_total += node_vram_total
                    cluster_power_limit += node_power_limit

                node_out = {
                    "node_id": node_id,
                    "hostname": raw["hostname"],
                    "display_name": display_name,
                    "alias": alias or "",
                    "ip": raw["ip"],
                    "source": raw["source"],
                    "tags": list(raw["tags"]),
                    "status": status,
                    "last_seen": round(last_seen, 1),
                    "seconds_since_seen": age,
                    "os": raw["os"],
                    "driver_version": raw["driver_version"],
                    "cuda_version": raw["cuda_version"],
                    "host": copy.deepcopy(raw["host"]),
                    "gpus": gpus_out,
                    "error": raw["error"],
                    "summary": {
                        "gpu_count": gpu_count,
                        "free_gpu_count": node_free_gpus,
                        "avg_gpu_util": node_avg_util,
                        "vram_used_mb": node_vram_used,
                        "vram_total_mb": node_vram_total,
                        "vram_pct": node_vram_pct,
                        "power_draw_w": round(node_power, 1),
                        "power_limit_w": round(node_power_limit, 1),
                        "max_temp_c": node_max_temp,
                        "process_count": node_proc_count,
                    },
                }
                nodes_out.append(node_out)

            avg_cluster_util = (
                round(cluster_util_sum / cluster_util_count, 1) if cluster_util_count > 0 else 0.0
            )
            cluster_vram_pct = (
                round((cluster_vram_used / cluster_vram_total) * 100.0, 1) if cluster_vram_total > 0 else 0.0
            )

            cluster_summary = {
                "nodes_total": len(nodes_out),
                "nodes_online": nodes_online,
                "nodes_offline": nodes_offline,
                "gpus_total": cluster_gpus_total,
                "gpus_free": cluster_gpus_free,
                "avg_gpu_util": avg_cluster_util,
                "vram_used_mb": cluster_vram_used,
                "vram_total_mb": cluster_vram_total,
                "vram_pct": cluster_vram_pct,
                "power_draw_w": round(cluster_power_draw, 1),
                "power_limit_w": round(cluster_power_limit, 1),
                "max_temp_c": cluster_max_temp,
                "active_processes": cluster_processes,
            }

            cluster_point = {
                "t": round(now, 1),
                "avg_util": avg_cluster_util,
                "vram_pct": cluster_vram_pct,
                "power_w": round(cluster_power_draw, 1),
                "max_temp": cluster_max_temp,
            }
            min_sample_gap = max(0.4, float(self._config.get("server", "stream_interval_sec", 2.0)) * 0.8)
            if record_cluster_point and (now - self._last_cluster_sample_ts >= min_sample_gap):
                self._cluster_history.append(cluster_point)
                self._last_cluster_sample_ts = now

            active_alerts = self._evaluate_alerts(nodes_out, alerts_cfg, now)

            result: Dict[str, Any] = {
                "server_time": round(now, 1),
                "demo_enabled": demo_enabled,
                "cluster": cluster_summary,
                "cluster_point": cluster_point,
                "alerts": active_alerts,
                "alert_config": alerts_cfg,
                "nodes": nodes_out,
            }
            if include_history:
                result["cluster_history"] = list(self._cluster_history)
                result["alert_history"] = list(self._alert_history)[:50]
            return result

    def get_node_history(self, node_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            if node_id not in self._nodes:
                return None
            gpu_hist = self._gpu_history.get(node_id, {})
            return {
                "node_id": node_id,
                "node_history": list(self._node_history.get(node_id, [])),
                "gpu_history": {str(idx): list(buf) for idx, buf in sorted(gpu_hist.items())},
            }

    def get_alert_history(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._alert_history)
