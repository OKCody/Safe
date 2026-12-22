#!/usr/bin/env python3
"""Isolated test environment seeder and compliance test runner for SafeServer.

Creates a temporary Primary/Secondary/Preview directory hierarchy (Preview is
intentionally left unmounted by default to verify optional Preview behavior),
provisions user 'cody' with:
  - /cody/Photos/Phone  (timeline-enabled)
  - /cody/Documents     (non-timeline)
Prints SAFE_USER_TOKEN and SAFE_ADMIN_TOKEN, launches the live Waitress server
on an ephemeral localhost port, and runs pytest on tests/test_safe_compliance.py.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from waitress import create_server

from safe_server.app import create_app
from safe_server.auth import generate_token, hash_pin
from safe_server.storage import ensure_primary_sentinel


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def seed_temp_env(base_dir: Path, *, mount_preview: bool = False) -> dict[str, str]:
    primary = base_dir / "primary"
    secondary = base_dir / "secondary"
    preview = base_dir / "preview"
    offsite = base_dir / "offsite"

    primary.mkdir(parents=True, exist_ok=True)
    secondary.mkdir(parents=True, exist_ok=True)
    ensure_primary_sentinel(primary)
    if mount_preview:
        preview.mkdir(parents=True, exist_ok=True)

    (primary / "cody" / "Photos" / "Phone" / "2099").mkdir(parents=True, exist_ok=True)
    (primary / "cody" / "Documents").mkdir(parents=True, exist_ok=True)
    (primary / "cody" / "Documents" / "notes.txt").write_text("Hello Safe archive!\n", encoding="utf-8")
    (primary / "cody" / "Archives").mkdir(parents=True, exist_ok=True)

    user_token = generate_token("safe_usr_")
    admin_token = generate_token("safe_adm_")
    cfg_path = base_dir / "safe.json"
    cfg = {
        "server": {
            "host": "127.0.0.1",
            "port": 0,
            "threads": 4,
            "max_content_length_bytes": 10 * 1024 * 1024 * 1024,
            "channel_timeout_seconds": 120,
        },
        "storage": {
            "low_space_cutoff_bytes": 1024 * 1024,  # 1 MiB for sandbox test disk
            "primary_mount": str(primary),
            "secondary_mount": str(secondary),
            "preview_mount": str(preview),
            "offsite_mount": str(offsite),
            "staging_dirname": ".safe_staging",
            "primary_sentinel": ".safe_primary_ok",
            "drive_roles": {},
        },
        "jobs": {
            "rsync_schedule": "daily 12:00",
            "rclone_remote": "",
            "rclone_schedule": "daily 23:00",
            "scrub_schedule": "monthly",
            "lock_file": str(base_dir / "safe_heavy_job.lock"),
        },
        "alerts": {"stale_backup_days": 5},
        "auth": {
            "admin_pin_hash": hash_pin("9999"),
            "admin_tokens": [admin_token],
            "users": {
                "cody": {
                    "display_name": "Cody",
                    "pin_hash": hash_pin("1234"),
                    "tokens": [user_token],
                }
            },
        },
        "timeline_directories": {
            "cody": "/cody/Photos/Phone",
        },
        "state": {
            "last_rsync_ts": None,
            "last_rclone_ts": None,
            "last_scrub_ts": None,
            "last_verified_upload": {},
            "drive_remounted": False,
            "reconcile_cleared_for": {},
        },
    }
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return {
        "config_path": str(cfg_path),
        "primary": str(primary),
        "secondary": str(secondary),
        "preview": str(preview),
        "user": "cody",
        "user_token": user_token,
        "admin_token": admin_token,
        "timeline_path": "/cody/Photos/Phone",
        "non_timeline_path": "/cody/Documents",
    }


def main() -> int:
    pytest_args = sys.argv[1:]
    tmp_root = Path(tempfile.mkdtemp(prefix="safe_test_"))
    server = None
    try:
        info = seed_temp_env(tmp_root, mount_preview=False)
        port = _find_free_port()
        base_url = f"http://127.0.0.1:{port}"

        print(f"SAFE_BASE_URL={base_url}")
        print(f"SAFE_USER={info['user']}")
        print(f"SAFE_USER_TOKEN={info['user_token']}")
        print(f"SAFE_ADMIN_TOKEN={info['admin_token']}")
        print(f"SAFE_TIMELINE_PATH={info['timeline_path']}")
        print(f"SAFE_NON_TIMELINE_PATH={info['non_timeline_path']}")

        app = create_app(info["config_path"])
        server = create_server(app, host="127.0.0.1", port=port, threads=4)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        time.sleep(0.35)

        env = os.environ.copy()
        env.update({
            "SAFE_BASE_URL": base_url,
            "SAFE_USER": info["user"],
            "SAFE_USER_TOKEN": info["user_token"],
            "SAFE_ADMIN_TOKEN": info["admin_token"],
            "SAFE_TIMELINE_PATH": info["timeline_path"],
            "SAFE_NON_TIMELINE_PATH": info["non_timeline_path"],
            "SAFE_TEST_YEAR": "2099",
        })
        cmd = [sys.executable, "-m", "pytest", "-v", str(ROOT / "tests" / "test_safe_compliance.py"), *pytest_args]
        proc = subprocess.run(cmd, env=env, check=False)
        return proc.returncode
    finally:
        if server is not None:
            server.close()
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
