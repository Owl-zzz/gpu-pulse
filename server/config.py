"""Configuration management with JSON persistence."""

from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional


DEFAULT_CONFIG: Dict[str, Any] = {
    "server": {
        "host": "0.0.0.0",
        "port": 8765,
        "api_token": "",
        "stream_interval_sec": 2.0,
        "history_size": 300,
        "offline_timeout_sec": 15.0,
        "demo_mode": False,
        "local_collect": False,
        "local_interval_sec": 2.0,
    },
    "alerts": {
        "temp_warn_c": 80,
        "temp_crit_c": 88,
        "vram_warn_pct": 95,
        "free_gpu_util_max": 10,
        "free_gpu_vram_max_pct": 10,
        "webhook_url": "",
        "webhook_type": "generic",
        "webhook_cooldown_sec": 300,
    },
    "ssh_nodes": [],
    "node_aliases": {},
}


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


class ConfigManager:
    """Thread-safe configuration store backed by a JSON file."""

    def __init__(self, config_path: Optional[str] = None) -> None:
        self._lock = threading.RLock()
        self.path = Path(config_path).expanduser().resolve() if config_path else None
        self._data: Dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        if self.path and self.path.exists():
            self.load()

    def load(self) -> None:
        if not self.path or not self.path.exists():
            return
        with self._lock:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data = _deep_merge(DEFAULT_CONFIG, raw)

    def save(self) -> None:
        if not self.path:
            return
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.path.with_suffix(".json.tmp")
            tmp_path.write_text(
                json.dumps(self._data, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_path, self.path)

    def get_all(self, mask_secrets: bool = False) -> Dict[str, Any]:
        with self._lock:
            data = copy.deepcopy(self._data)
        if mask_secrets:
            token = data.get("server", {}).get("api_token", "")
            if token:
                data["server"]["api_token_configured"] = True
                data["server"]["api_token"] = "***"
            else:
                data["server"]["api_token_configured"] = False
        return data

    def get(self, section: str, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._data.get(section, {}).get(key, default)

    def set_server_option(self, key: str, value: Any, persist: bool = False) -> None:
        with self._lock:
            self._data.setdefault("server", {})[key] = value
            if persist:
                self.save()

    def update_alerts(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        allowed = {
            "temp_warn_c": (int, float),
            "temp_crit_c": (int, float),
            "vram_warn_pct": (int, float),
            "free_gpu_util_max": (int, float),
            "free_gpu_vram_max_pct": (int, float),
            "webhook_url": (str,),
            "webhook_type": (str,),
            "webhook_cooldown_sec": (int, float),
        }
        with self._lock:
            alerts = self._data.setdefault("alerts", {})
            for key, expected_types in allowed.items():
                if key in updates and isinstance(updates[key], expected_types):
                    alerts[key] = updates[key]
            self.save()
            return copy.deepcopy(alerts)

    def get_alerts(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data.get("alerts", {}))

    def list_ssh_nodes(self) -> List[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._data.get("ssh_nodes", []))

    def upsert_ssh_node(self, node_cfg: Dict[str, Any]) -> Dict[str, Any]:
        node_id = str(node_cfg.get("id") or node_cfg.get("name") or node_cfg.get("host", "")).strip()
        host = str(node_cfg.get("host", "")).strip()
        if not node_id or not host:
            raise ValueError("SSH node requires non-empty 'id' (or 'name') and 'host'.")

        normalized: Dict[str, Any] = {
            "id": node_id,
            "name": str(node_cfg.get("name") or node_id).strip(),
            "host": host,
            "port": int(node_cfg.get("port") or 22),
            "user": str(node_cfg.get("user") or "root").strip(),
            "identity_file": str(node_cfg.get("identity_file") or "").strip(),
            "proxy_jump": str(node_cfg.get("proxy_jump") or "").strip(),
            "interval_sec": max(1.0, float(node_cfg.get("interval_sec") or 3.0)),
            "tags": [str(t).strip() for t in (node_cfg.get("tags") or []) if str(t).strip()],
            "enabled": bool(node_cfg.get("enabled", True)),
        }

        with self._lock:
            nodes: List[Dict[str, Any]] = self._data.setdefault("ssh_nodes", [])
            replaced = False
            for idx, existing in enumerate(nodes):
                if existing.get("id") == node_id:
                    nodes[idx] = normalized
                    replaced = True
                    break
            if not replaced:
                nodes.append(normalized)
            self.save()
        return normalized

    def delete_ssh_node(self, node_id: str) -> bool:
        with self._lock:
            nodes: List[Dict[str, Any]] = self._data.setdefault("ssh_nodes", [])
            before = len(nodes)
            self._data["ssh_nodes"] = [n for n in nodes if n.get("id") != node_id]
            removed = len(self._data["ssh_nodes"]) < before
            if removed:
                self.save()
            return removed

    def set_node_alias(self, node_id: str, alias: str) -> None:
        with self._lock:
            aliases = self._data.setdefault("node_aliases", {})
            alias_clean = alias.strip()
            if alias_clean:
                aliases[node_id] = alias_clean
            else:
                aliases.pop(node_id, None)
            self.save()

    def get_node_alias(self, node_id: str) -> Optional[str]:
        with self._lock:
            return self._data.get("node_aliases", {}).get(node_id)
