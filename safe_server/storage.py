"""exFAT-safe storage utilities for Safe File Archive Backend.

Handles pathlib sanitization, traversal protection, single-pass streaming
SHA-256 staging writes with atomic os.replace commit, free-space checks,
and .safe_primary_ok sentinel verification.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import uuid
from pathlib import Path
from typing import BinaryIO

EXFAT_ILLEGAL_CHARS = re.compile(r'[<>:"\\|?*\x00-\x1f]')
CHUNK_SIZE = 1024 * 1024  # 1 MiB streaming chunks


class PathTraversalError(ValueError):
    """Raised when a supplied relative path attempts to escape its root."""


class ChecksumMismatchError(ValueError):
    """Raised when streamed SHA-256 does not match the client-declared digest."""

    def __init__(self, expected: str, actual: str) -> None:
        super().__init__("Calculated SHA-256 digest did not match client declaration.")
        self.expected = expected
        self.actual = actual


class InsufficientStorageError(OSError):
    """Raised when target drive free space drops below the configured cutoff."""


def sanitize_filename(name: str) -> str:
    """Return an exFAT-safe single filename component."""
    base = Path(name or "").name
    if not base or base in (".", ".."):
        raise PathTraversalError("Invalid filename.")
    cleaned = EXFAT_ILLEGAL_CHARS.sub("_", base).strip().rstrip(". ")
    if not cleaned:
        raise PathTraversalError("Filename is empty after sanitization.")
    return cleaned


def resolve_safe_path(root: Path, rel_path: str) -> Path:
    """Resolve rel_path strictly inside root, rejecting traversal attempts."""
    root_resolved = root.resolve()
    raw = (rel_path or "").replace("\\", "/")
    if "\x00" in raw:
        raise PathTraversalError("Null byte in path.")
    cleaned = raw.lstrip("/")
    if not cleaned:
        return root_resolved
    parts: list[str] = []
    for part in cleaned.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise PathTraversalError("Directory traversal ('..') is not permitted.")
        parts.append(part)
    candidate = (root_resolved / Path(*parts)).resolve() if parts else root_resolved
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise PathTraversalError("Resolved path escapes storage root.") from exc
    return candidate


def check_free_bytes(path: Path) -> int:
    """Return free bytes available on the filesystem hosting path."""
    target = path if path.exists() else path.parent
    while not target.exists() and target != target.parent:
        target = target.parent
    try:
        usage = shutil.disk_usage(target)
        return int(usage.free)
    except OSError:
        return 0


def ensure_primary_sentinel(primary_root: Path, sentinel_name: str = ".safe_primary_ok") -> Path:
    """Ensure the .safe_primary_ok sentinel file exists on Primary."""
    primary_root.mkdir(parents=True, exist_ok=True)
    sentinel = primary_root / sentinel_name
    if not sentinel.exists():
        sentinel.write_text("safe_primary_ok\n", encoding="utf-8")
    return sentinel


def has_primary_sentinel(primary_root: Path, sentinel_name: str = ".safe_primary_ok") -> bool:
    """Return True if the Primary mount exists and contains its sentinel file."""
    return primary_root.is_dir() and (primary_root / sentinel_name).is_file()


def get_staging_dir(primary_root: Path, staging_dirname: str = ".safe_staging") -> Path:
    staging = primary_root / staging_dirname
    staging.mkdir(parents=True, exist_ok=True)
    return staging


def stream_write_and_hash(
    stream: BinaryIO,
    dest_path: Path,
    primary_root: Path,
    *,
    expected_sha256: str | None = None,
    low_space_cutoff_bytes: int = 10 * 1024 * 1024 * 1024,
    staging_dirname: str = ".safe_staging",
) -> tuple[str, int]:
    """Stream bytes to staging file while computing SHA-256 in a single pass.

    Commits atomically via os.replace only after hash verification succeeds.
    Deletes the staging file immediately on any error or mismatch.
    """
    free_before = check_free_bytes(primary_root)
    if free_before < low_space_cutoff_bytes:
        raise InsufficientStorageError(
            f"Primary free space ({free_before} bytes) is below cutoff ({low_space_cutoff_bytes} bytes)."
        )

    staging_dir = get_staging_dir(primary_root, staging_dirname)
    staging_path = staging_dir / f"upload_{uuid.uuid4().hex}.part"
    hasher = hashlib.sha256()
    total_bytes = 0

    try:
        with open(staging_path, "wb") as out_f:
            while True:
                chunk = stream.read(CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
                out_f.write(chunk)
                total_bytes += len(chunk)
            out_f.flush()
            os.fsync(out_f.fileno())

        actual_sha = hasher.hexdigest().lower()
        if expected_sha256:
            exp = expected_sha256.strip().lower()
            if actual_sha != exp:
                staging_path.unlink(missing_ok=True)
                raise ChecksumMismatchError(exp, actual_sha)

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging_path, dest_path)
        return actual_sha, total_bytes
    except ChecksumMismatchError:
        staging_path.unlink(missing_ok=True)
        raise
    except Exception:
        staging_path.unlink(missing_ok=True)
        raise


def compute_file_sha256(file_path: Path) -> str:
    """Compute SHA-256 hex digest for an existing file using streaming reads."""
    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def atomic_move(src: Path, dst: Path) -> None:
    """Move src to dst atomically (falls back to copy+replace across devices)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src, dst)
    except OSError:
        tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex}.tmp")
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
        src.unlink(missing_ok=True)
