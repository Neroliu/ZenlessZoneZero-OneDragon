"""Thread-safe JSON settings store with ZZZ_* / CGM_* environment overrides."""

from __future__ import annotations

import copy
import json
import os
import re
import threading
from pathlib import Path
from typing import Any


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip().lstrip("-").isdigit():
        return default
    return int(raw.strip())


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def sanitize_account_tag(tag: str | None) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", (tag or "default").strip()).strip("_")
    return cleaned or "default"


DEFAULT_SETTINGS: dict[str, Any] = {
    "server": {
        "host": "0.0.0.0",
        "port": 15078,
        "access_token": "",
    },
    "cloud": {
        "account_tag": "default",
        "transport_mode": "native",
        "native_sidecar_url": "",
        "native_sidecar_token": "",
        "app_version": "3.4.0",
        "sdk_version": "6.3.0.25",
        "terminal_type": 1,
        "client_type": "1",
        "fps": 60,
        "bit_rate": 5120000,
        "resolution": "1920x1080",
        "use_paid_time": False,
        "max_queue_time": 1800,
        "login_timeout": 20,
    },
    "scheduler": {
        "enabled": False,
        "daily_time": "05:30",
        "tasks": ["one_dragon"],
        "exit_browser_after": True,
    },
    "worker": {
        "stop_grace_seconds": 5,
    },
}

# Orchestration env keys are applied in memory only and never persisted back to disk.
_ORCHESTRATION_ENV_KEYS: tuple[tuple[str, str], ...] = (
    ("server", "host"),
    ("server", "port"),
    ("server", "access_token"),
    ("cloud", "transport_mode"),
    ("cloud", "native_sidecar_url"),
    ("cloud", "native_sidecar_token"),
)


class PluginSettingsStore:
    """Persists headless server settings and overlays ZZZ_* / CGM_* environment variables."""

    def __init__(self, path: str | Path = "configs/headless_server.json"):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._persisted: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS)
        self._load()

    def _load(self) -> None:
        with self._lock:
            loaded: dict[str, Any] = {}
            if self.path.is_file():
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        loaded = raw
                except Exception:
                    loaded = {}
            self._persisted = _deep_merge(DEFAULT_SETTINGS, loaded)

    def _apply_env_overrides(self, data: dict[str, Any]) -> dict[str, Any]:
        srv = data.setdefault("server", {})
        if os.environ.get("ZZZ_HOST"):
            srv["host"] = os.environ["ZZZ_HOST"].strip()
        if os.environ.get("ZZZ_PORT", "").strip().isdigit():
            srv["port"] = int(os.environ["ZZZ_PORT"].strip())
        if "ZZZ_ACCESS_TOKEN" in os.environ:
            srv["access_token"] = os.environ["ZZZ_ACCESS_TOKEN"].strip()

        cloud = data.setdefault("cloud", {})
        if os.environ.get("ZZZ_ACCOUNT_TAG"):
            cloud["account_tag"] = sanitize_account_tag(os.environ["ZZZ_ACCOUNT_TAG"])
        # Cloud ZZZ only supports native WebRTC transport (no public WebPC version).
        cloud["transport_mode"] = "native"
        if "ZZZ_NATIVE_SIDECAR_URL" in os.environ or "CGM_NATIVE_SIDECAR_URL" in os.environ:
            raw_url = os.environ.get("ZZZ_NATIVE_SIDECAR_URL")
            if raw_url is None:
                raw_url = os.environ.get("CGM_NATIVE_SIDECAR_URL", "")
            cloud["native_sidecar_url"] = raw_url.strip()
        if "ZZZ_NATIVE_SIDECAR_TOKEN" in os.environ or "CGM_NATIVE_SIDECAR_TOKEN" in os.environ:
            raw_tok = os.environ.get("ZZZ_NATIVE_SIDECAR_TOKEN")
            if raw_tok is None:
                raw_tok = os.environ.get("CGM_NATIVE_SIDECAR_TOKEN", "")
            cloud["native_sidecar_token"] = raw_tok.strip()
        if os.environ.get("ZZZ_APP_VERSION"):
            cloud["app_version"] = os.environ["ZZZ_APP_VERSION"].strip()
        if os.environ.get("ZZZ_SDK_VERSION"):
            cloud["sdk_version"] = os.environ["ZZZ_SDK_VERSION"].strip()
        if os.environ.get("ZZZ_TERMINAL_TYPE", "").strip().isdigit():
            cloud["terminal_type"] = int(os.environ["ZZZ_TERMINAL_TYPE"].strip())
        if os.environ.get("ZZZ_CLIENT_TYPE"):
            cloud["client_type"] = os.environ["ZZZ_CLIENT_TYPE"].strip()
        if os.environ.get("ZZZ_USE_PAID_TIME") is not None:
            cloud["use_paid_time"] = _env_bool("ZZZ_USE_PAID_TIME", False)
        if os.environ.get("ZZZ_MAX_QUEUE_TIME") is not None:
            cloud["max_queue_time"] = _env_int("ZZZ_MAX_QUEUE_TIME", 1800)
        if os.environ.get("ZZZ_FPS") is not None:
            cloud["fps"] = _env_int("ZZZ_FPS", 60)

        sched = data.setdefault("scheduler", {})
        if os.environ.get("ZZZ_DAILY_TIME"):
            sched["enabled"] = True
            sched["daily_time"] = os.environ["ZZZ_DAILY_TIME"].strip()
        if os.environ.get("ZZZ_DAILY_TASKS"):
            tasks = [t.strip() for t in os.environ["ZZZ_DAILY_TASKS"].split(",") if t.strip()]
            if tasks:
                sched["tasks"] = tasks
        return data

    def get(self) -> dict[str, Any]:
        with self._lock:
            return self._apply_env_overrides(copy.deepcopy(self._persisted))

    def public_dict(self) -> dict[str, Any]:
        data = self.get()
        if (data.get("server") or {}).get("access_token"):
            data["server"]["access_token"] = "***"
        if (data.get("cloud") or {}).get("native_sidecar_token"):
            data["cloud"]["native_sidecar_token"] = "***"
        return data

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("settings patch must be a JSON object")
        with self._lock:
            clean_patch = copy.deepcopy(patch)
            for sec, key in _ORCHESTRATION_ENV_KEYS:
                if isinstance(clean_patch.get(sec), dict) and key in clean_patch[sec]:
                    if sec == "server" and key == "access_token" and clean_patch[sec][key] == "***":
                        del clean_patch[sec][key]
                    elif sec == "cloud" and key == "native_sidecar_token" and clean_patch[sec][key] == "***":
                        del clean_patch[sec][key]
            if isinstance(clean_patch.get("cloud"), dict) and "account_tag" in clean_patch["cloud"]:
                clean_patch["cloud"]["account_tag"] = sanitize_account_tag(str(clean_patch["cloud"]["account_tag"]))
            self._persisted = _deep_merge(self._persisted, clean_patch)
            self._save_locked()
            return self.public_dict()

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        to_write = copy.deepcopy(self._persisted)
        for sec, key in _ORCHESTRATION_ENV_KEYS:
            if sec in to_write and key in to_write[sec] and key in ("native_sidecar_url", "native_sidecar_token"):
                to_write[sec][key] = ""
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(to_write, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)
