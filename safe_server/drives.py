"""Admin drive enumeration, UUID/PARTUUID role persistence, and safe mount/unmount.

Uses lsblk -J when available on Raspberry Pi OS; degrades gracefully on dev/CI
systems so /api/drives always returns configured role mappings cleanly.
Never forces an unsafe lazy unmount on exFAT: returns 409 Conflict if busy.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .config import ConfigStore
from .storage import check_free_bytes

VALID_ROLES = ("Primary", "Secondary", "Offsite", "Preview")


def _role_mount_map(cfg: ConfigStore) -> dict[str, Path]:
    return {
        "Primary": cfg.get_primary_root(),
        "Secondary": cfg.get_secondary_root(),
        "Offsite": cfg.get_offsite_root(),
        "Preview": cfg.get_preview_root(),
    }


def list_drives(cfg: ConfigStore) -> list[dict[str, Any]]:
    """Return attached drives/partitions with UUID, mount state, and assigned role."""
    roles_by_uuid: dict[str, str] = cfg.data.get("storage", {}).get("drive_roles", {})
    lsblk_bin = shutil.which("lsblk")
    drives: list[dict[str, Any]] = []

    if lsblk_bin:
        try:
            proc = subprocess.run(
                [lsblk_bin, "-J", "-b", "-o", "NAME,PATH,UUID,PARTUUID,LABEL,FSTYPE,SIZE,MOUNTPOINT"],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                for dev in data.get("blockdevices", []):
                    _collect_lsblk(dev, drives, roles_by_uuid)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass

    if not drives:
        # Fallback synthetic view reflecting configured mount directories (e.g., dev/sandbox)
        for role, mount_path in _role_mount_map(cfg).items():
            mounted = mount_path.is_dir()
            free_b = check_free_bytes(mount_path) if mounted else 0
            assigned_uuid = next(
                (u for u, r in roles_by_uuid.items() if r == role),
                f"VIRTUAL-{role.upper()}",
            )
            drives.append({
                "uuid": assigned_uuid,
                "partuuid": None,
                "device": None,
                "label": f"SAFE_{role[:3].upper()}",
                "fs_type": "exfat",
                "size_bytes": free_b,
                "free_bytes": free_b,
                "mounted": mounted,
                "mount_point": str(mount_path),
                "role": role,
            })
    return drives


def _collect_lsblk(node: dict[str, Any], out: list[dict[str, Any]], roles_by_uuid: dict[str, str]) -> None:
    uuid_val = node.get("uuid")
    partuuid = node.get("partuuid")
    mp = node.get("mountpoint")
    fs = (node.get("fstype") or "").lower()
    if uuid_val and fs not in ("swap", "vfat"):
        role = roles_by_uuid.get(uuid_val) or (roles_by_uuid.get(partuuid) if partuuid else None)
        out.append({
            "uuid": uuid_val,
            "partuuid": partuuid,
            "device": node.get("path") or (f"/dev/{node['name']}" if node.get("name") else None),
            "label": node.get("label") or "",
            "fs_type": fs,
            "size_bytes": int(node.get("size") or 0),
            "free_bytes": check_free_bytes(Path(mp)) if mp else 0,
            "mounted": bool(mp),
            "mount_point": mp,
            "role": role or "Unassigned",
        })
    for child in node.get("children") or []:
        _collect_lsblk(child, out, roles_by_uuid)


def assign_drive_role(cfg: ConfigStore, drive_uuid: str, role: str) -> dict[str, Any]:
    if role not in VALID_ROLES:
        raise ValueError(f"Role must be one of: {', '.join(VALID_ROLES)}.")
    if not drive_uuid:
        raise ValueError("Drive UUID or PARTUUID is required.")

    def _mutate(d: dict[str, Any]) -> None:
        roles = d.setdefault("storage", {}).setdefault("drive_roles", {})
        # Remove previous UUID assigned to this role so roles remain unique
        for k in [k for k, v in roles.items() if v == role]:
            del roles[k]
        roles[drive_uuid] = role
    cfg.update(_mutate)
    return {"uuid": drive_uuid, "role": role}


def mount_drive(cfg: ConfigStore, drive_uuid: str, role: str, helper_path: Path | None = None) -> tuple[bool, int, dict[str, Any]]:
    """Invoke the narrow non-root mount helper script to mount by UUID."""
    if role not in VALID_ROLES:
        return False, 400, {"error_code": "INVALID_ROLE", "message": f"Invalid role: {role}"}
    mount_point = _role_mount_map(cfg)[role]
    script = helper_path or (Path(__file__).resolve().parent.parent / "scripts" / "safe_mount_helper.sh")
    if not script.exists():
        return False, 503, {"error_code": "HELPER_MISSING", "message": "Mount helper script not found."}
    try:
        proc = subprocess.run(
            ["sudo", "-n", str(script), "mount", drive_uuid, str(mount_point)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, 500, {"error_code": "MOUNT_FAILED", "message": str(exc)}
    if proc.returncode != 0:
        return False, 409, {"error_code": "MOUNT_FAILED", "message": proc.stderr.strip() or "Mount command failed."}

    assign_drive_role(cfg, drive_uuid, role)
    cfg.update(lambda d: d.setdefault("state", {}).__setitem__("drive_remounted", True))
    return True, 200, {"mounted": True, "mount_point": str(mount_point), "role": role}


def unmount_drive(cfg: ConfigStore, role: str, helper_path: Path | None = None) -> tuple[bool, int, dict[str, Any]]:
    """Safely unmount a drive; returns 409 Conflict if Samba/process holds open handle."""
    if role not in VALID_ROLES:
        return False, 400, {"error_code": "INVALID_ROLE", "message": f"Invalid role: {role}"}
    mount_point = _role_mount_map(cfg)[role]
    script = helper_path or (Path(__file__).resolve().parent.parent / "scripts" / "safe_mount_helper.sh")
    if not script.exists():
        return False, 503, {"error_code": "HELPER_MISSING", "message": "Mount helper script not found."}
    try:
        proc = subprocess.run(
            ["sudo", "-n", str(script), "unmount", str(mount_point)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, 500, {"error_code": "UNMOUNT_FAILED", "message": str(exc)}

    if proc.returncode != 0:
        stderr = (proc.stderr or "").lower()
        if proc.returncode == 32 or "busy" in stderr or "in use" in stderr:
            return False, 409, {
                "error_code": "DRIVE_BUSY",
                "message": f"Cannot unmount {role}: drive is busy (Samba or an active process holds an open handle).",
            }
        return False, 409, {
            "error_code": "UNMOUNT_FAILED",
            "message": proc.stderr.strip() or "Unmount failed.",
        }
    return True, 200, {"mounted": False, "mount_point": str(mount_point), "role": role}
