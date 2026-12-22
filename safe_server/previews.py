"""Optional/ephemeral exFAT Preview worker for Safe File Archive Backend.

Generates:
- One fixed cached thumbnail size (480px max edge JPEG) bucketed at
  <preview_mount>/<username>/<YYYY>/<filename>.jpg
- Muted, downscaled (~480px wide) H.264 MP4 preview clips with -movflags +faststart
  at <preview_mount>/<username>/<YYYY>/<filename>.mp4

If the Preview flash drive is unmounted or missing, all operations fail softly
and return False/None without blocking uploads or browsing.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config import ConfigStore, canonical_username
from .locks import HeavyJobBusyError, heavy_job_lock
from .metadata import IMAGE_EXTS, VIDEO_EXTS
from .storage import resolve_safe_path, sanitize_filename

logger = logging.getLogger("safe_server.previews")

THUMB_MAX_EDGE = 480
_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="safe_preview")
_LOCK = threading.Lock()


def get_thumb_path(cfg: ConfigStore, username: str, year: int, filename: str) -> Path:
    user = canonical_username(username)
    safe_name = sanitize_filename(filename)
    return resolve_safe_path(cfg.get_preview_root(), f"{user}/{int(year)}/{safe_name}.jpg")


def get_clip_path(cfg: ConfigStore, username: str, year: int, filename: str) -> Path:
    user = canonical_username(username)
    safe_name = sanitize_filename(filename)
    return resolve_safe_path(cfg.get_preview_root(), f"{user}/{int(year)}/{safe_name}.mp4")


def generate_thumbnail(src_path: Path, dst_path: Path, max_edge: int = THUMB_MAX_EDGE) -> bool:
    """Create a 480px max-edge JPEG thumbnail using Pillow (or ffmpeg for video)."""
    if not src_path.is_file():
        return False
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    ext = src_path.suffix.lower()

    if ext in IMAGE_EXTS:
        try:
            from PIL import Image, ImageOps
            with Image.open(src_path) as img:
                img = ImageOps.exif_transpose(img)
                if img.mode not in ("RGB", "L"):
                    img = img.convert("RGB")
                img.thumbnail((max_edge, max_edge))
                tmp = dst_path.with_suffix(".jpg.tmp")
                img.save(tmp, format="JPEG", quality=82, optimize=True)
                tmp.replace(dst_path)
            return True
        except Exception as exc:
            logger.warning("Pillow thumbnail failed for %s: %s", src_path.name, exc)

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg and ext in VIDEO_EXTS:
        try:
            tmp = dst_path.with_suffix(".jpg.tmp")
            proc = subprocess.run(
                [
                    ffmpeg, "-y", "-i", str(src_path),
                    "-frames:v", "1",
                    "-vf", f"scale='min({max_edge},iw)':'min({max_edge},ih)':force_original_aspect_ratio=decrease",
                    "-q:v", "4",
                    str(tmp),
                ],
                capture_output=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and tmp.exists():
                tmp.replace(dst_path)
                return True
            tmp.unlink(missing_ok=True)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("ffmpeg video thumb failed for %s: %s", src_path.name, exc)
    return False


def generate_video_preview(src_path: Path, dst_path: Path, width: int = THUMB_MAX_EDGE) -> bool:
    """Create a muted H.264 MP4 preview clip with -movflags +faststart."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not src_path.is_file():
        return False
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_path.with_suffix(".mp4.tmp")
    try:
        proc = subprocess.run(
            [
                ffmpeg, "-y", "-i", str(src_path),
                "-an",
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-crf", "28",
                "-pix_fmt", "yuv420p",
                "-vf", f"scale='min({width},iw)':-2",
                "-movflags", "+faststart",
                str(tmp),
            ],
            capture_output=True,
            timeout=90,
            check=False,
        )
        if proc.returncode == 0 and tmp.exists():
            tmp.replace(dst_path)
            return True
        tmp.unlink(missing_ok=True)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("ffmpeg preview clip failed for %s: %s", src_path.name, exc)
        tmp.unlink(missing_ok=True)
    return False


def generate_preview_for_file(cfg: ConfigStore, username: str, year: int, filename: str, src_path: Path) -> bool:
    """Generate thumbnail and (for videos) muted MP4 preview under the flock."""
    preview_root = cfg.get_preview_root()
    if not preview_root.is_dir():
        return False
    lock_file = cfg.data["jobs"]["lock_file"]
    try:
        with heavy_job_lock(lock_file, blocking=False):
            ext = src_path.suffix.lower()
            ok_thumb = generate_thumbnail(src_path, get_thumb_path(cfg, username, year, filename))
            ok_clip = True
            if ext in VIDEO_EXTS:
                ok_clip = generate_video_preview(src_path, get_clip_path(cfg, username, year, filename))
            return bool(ok_thumb or ok_clip)
    except HeavyJobBusyError:
        logger.info("Skipping async preview for %s; heavy-job lock busy.", filename)
        return False


def enqueue_preview(cfg: ConfigStore, username: str, year: int, filename: str, src_path: Path) -> bool:
    """Queue background preview generation if Preview drive is mounted."""
    if not cfg.get_preview_root().is_dir():
        return False
    with _LOCK:
        _EXECUTOR.submit(generate_preview_for_file, cfg, username, year, filename, src_path)
    return True
