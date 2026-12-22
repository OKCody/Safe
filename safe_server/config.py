"""Configuration management for Safe File Archive Backend.

Loads config/safe.json (or SAFE_CONFIG_PATH override) with atomic saves and
thread-safe access. Strict snake_case keys throughout.
"""

from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any

DEFAULT_CONFIG: dict[str, Any] = {
    "server": {
        "host": "0.0.0.0",
        "port": 5000,
        "threads": 4,
        "max_content_length_bytes": 10 * 1024 * 1024 * 1024,  # 10 GiB for 4K video
        "channel_timeout_seconds": 600,
    },
    "storage": {
        "low_space_cutoff_bytes": 10 * 1024 * 1024 * 1024,  # 10 GiB default
        "primary_mount": "/mnt/safe_primary",
        "secondary_mount": "/mnt/safe_secondary",
        "preview_mount": "/mnt/safe_preview",
        "offsite_mount": "/mnt/safe_offsite",
        "staging_dirname": ".safe_staging",
        "primary_sentinel": ".safe_primary_ok",
        "drive_roles": {},
    },
    "jobs": {
        "rsync_schedule": "daily 12:00",
        "rclone_remote": "",
        "rclone_schedule": "daily 23:00",
        "scrub_schedule": "monthly",
        "lock_file": "/tmp/safe_heavy_job.lock",
    },
    "alerts": {
        "stale_backup_days": 5,
    },
    "auth": {
        "admin_pin_hash": "",
        "admin_tokens": [],
        "users": {},
    },
    "timeline_directories": {},
    "state": {
        "last_rsync_ts": None,
        "last_rclone_ts": None,
        "last_scrub_ts": None,
        "last_verified_upload": {},
        "drive_remounted": False,
        "reconcile_cleared_for": {},
    },
}

_LOCK = threading.RLock()


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


class ConfigStore:
    """Thread-safe JSON config store with atomic write-and-replace."""

    def __init__(self, path: str | Path | None = None) -> None:
        if path is None:
            env_path = os.getenv("SAFE_CONFIG_PATH")
            if env_path:
                path = Path(env_path)
            else:
                path = Path(__file__).resolve().parent.parent / "config" / "safe.json"
        self.path = Path(path)
        self._data: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        self.load()

    def load(self) -> dict[str, Any]:
        with _LOCK:
            if self.path.exists():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self._data = _deep_merge(DEFAULT_CONFIG, raw)
            else:
                self._data = copy.deepcopy(DEFAULT_CONFIG)
            self._apply_env_overrides()
            return copy.deepcopy(self._data)

    def _apply_env_overrides(self) -> None:
        if os.getenv("SAFE_PRIMARY_MOUNT"):
            self._data["storage"]["primary_mount"] = os.environ["SAFE_PRIMARY_MOUNT"]
        if os.getenv("SAFE_SECONDARY_MOUNT"):
            self._data["storage"]["secondary_mount"] = os.environ["SAFE_SECONDARY_MOUNT"]
        if os.getenv("SAFE_PREVIEW_MOUNT"):
            self._data["storage"]["preview_mount"] = os.environ["SAFE_PREVIEW_MOUNT"]
        if os.getenv("SAFE_OFFSITE_MOUNT"):
            self._data["storage"]["offsite_mount"] = os.environ["SAFE_OFFSITE_MOUNT"]
        if os.getenv("SAFE_LOW_SPACE_CUTOFF_BYTES"):
            self._data["storage"]["low_space_cutoff_bytes"] = int(
                os.environ["SAFE_LOW_SPACE_CUTOFF_BYTES"]
            )
        if os.getenv("SAFE_LOCK_FILE"):
            self._data["jobs"]["lock_file"] = os.environ["SAFE_LOCK_FILE"]
        if os.getenv("SAFE_PORT"):
            self._data["server"]["port"] = int(os.environ["SAFE_PORT"])

    @property
    def data(self) -> dict[str, Any]:
        with _LOCK:
            return copy.deepcopy(self._data)

    def save(self) -> None:
        with _LOCK:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._data, indent=2, sort_keys=False) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)

    def update(self, mutator) -> dict[str, Any]:
        with _LOCK:
            mutator(self._data)
            self.save()
            return copy.deepcopy(self._data)

    def get_primary_root(self) -> Path:
        return Path(self.data["storage"]["primary_mount"])

    def get_secondary_root(self) -> Path:
        return Path(self.data["storage"]["secondary_mount"])

    def get_preview_root(self) -> Path:
        return Path(self.data["storage"]["preview_mount"])

    def get_offsite_root(self) -> Path:
        return Path(self.data["storage"]["offsite_mount"])

    def get_timeline_path(self, username: str) -> str | None:
        user = canonical_username(username)
        return self.data.get("timeline_directories", {}).get(user)

    def is_timeline_enabled(self, username: str, base_path: str) -> bool:
        user = canonical_username(username)
        configured = self.get_timeline_path(user)
        if not configured:
            return False
        norm_configured = "/" + configured.strip("/")
        norm_given = "/" + (base_path or "").strip("/")
        return norm_configured.lower() == norm_given.lower()


def canonical_username(username: str) -> str:
    """Enforce lowercase, path-safe canonical usernames for disk paths and APIs."""
    cleaned = (username or "").strip().lower()
    if not cleaned:
        raise ValueError("Username cannot be empty.")
    allowed = set("abcdefghijklmnopqrstuvwxyz0123456789_-")
    if any(ch not in allowed for ch in cleaned):
        raise ValueError("Username must contain only lowercase letters, digits, underscores, or hyphens.")
    return cleaned
