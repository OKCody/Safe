"""Metadata extraction, monotonic naming validation, and cross-OS favorite detection.

Supports:
- Monotonic YYYYMMDDTHHMMSSZ_<original-name>.<ext> validation & normalization
- Creation date fallback hierarchy:
  1. Primary creation-date tags (DateTimeOriginal, CreateDate, QuickTime creation_time / com.apple.quicktime.creationdate)
  2. Secondary tags (MediaCreateDate, TrackCreateDate, DateCreated, XMP:CreateDate, ModifyDate)
  3. Earliest valid timestamp anywhere in metadata (excluding 0000:00:00 / 1970-01-01 sentinels)
- Cross-OS favorite detection (Favorite, XMP:Favorite, EXIF:Favorite, XMP:Pick=1,
  XMP:Label, Keywords/TagsList/Subject containing favorite/favourite,
  Windows/Microsoft photo rating/favorite tags)
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MONOTONIC_RE = re.compile(r"^(\d{8}T\d{6}Z)_(.+)$")
DATE_PARSE_RE = re.compile(r"(\d{4})[:\-](\d{2})[:\-](\d{2})[T ](\d{2}):(\d{2}):(\d{2})(Z|[+\-]\d{2}:?\d{2})?")

PRIMARY_DATE_TAGS = (
    "DateTimeOriginal",
    "EXIF:DateTimeOriginal",
    "CreateDate",
    "EXIF:CreateDate",
    "QuickTime:CreationDate",
    "com.apple.quicktime.creationdate",
    "creation_time",
)

SECONDARY_DATE_TAGS = (
    "MediaCreateDate",
    "TrackCreateDate",
    "DateCreated",
    "IPTC:DateCreated",
    "XMP:CreateDate",
    "ModifyDate",
    "EXIF:ModifyDate",
)

FAVORITE_BOOL_TAGS = (
    "Favorite",
    "XMP:Favorite",
    "EXIF:Favorite",
    "QuickTime:Favorite",
    "MicrosoftPhoto:Favorite",
)

FAVORITE_KEYWORD_TAGS = (
    "Keywords",
    "XMP:TagsList",
    "XMP:Subject",
    "Subject",
    "IPTC:Keywords",
    "Categories",
    "MicrosoftPhoto:LastKeywordXMP",
)

STAR_RATING_TAGS = (
    "XMP:Rating",
    "Rating",
    "MicrosoftPhoto:Rating",
    "SharedUserRating",
)

IMAGE_EXTS = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".webp", ".gif", ".tiff", ".tif", ".dng", ".raw", ".cr2", ".nef"}
VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".avi", ".mkv"}


def is_monotonic_filename(filename: str) -> bool:
    """Return True if filename begins with a valid YYYYMMDDTHHMMSSZ_ prefix."""
    m = MONOTONIC_RE.match(Path(filename).name)
    if not m:
        return False
    ts = m.group(1)
    try:
        datetime.strptime(ts, "%Y%m%dT%H%M%SZ")
        return True
    except ValueError:
        return False


def parse_timestamp_utc(value: Any) -> datetime | None:
    """Parse common EXIF/ISO/QuickTime timestamps into UTC datetime, ignoring sentinels."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.startswith("0000:00:00") or text.startswith("0000-00-00"):
        return None
    m = DATE_PARSE_RE.search(text)
    if not m:
        return None
    yr, mo, dy, hr, mi, sc, tz = m.groups()
    try:
        dt = datetime(int(yr), int(mo), int(dy), int(hr), int(mi), int(sc), tzinfo=timezone.utc)
        if tz and tz != "Z":
            tz_clean = tz.replace(":", "")
            sign = 1 if tz_clean[0] == "+" else -1
            off_h = int(tz_clean[1:3])
            off_m = int(tz_clean[3:5])
            from datetime import timedelta
            dt = dt - timedelta(seconds=sign * (off_h * 3600 + off_m * 60))
    except ValueError:
        return None
    # Filter invalid epoch / zero sentinel dates
    if dt.year <= 1970 and dt.month == 1 and dt.day == 1:
        return None
    if dt.year < 1900:
        return None
    return dt


def format_monotonic_prefix(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def ensure_monotonic_filename(filename: str, creation_dt: datetime | None = None) -> str:
    """Return filename with YYYYMMDDTHHMMSSZ_ prefix, preserving original if already valid."""
    name = Path(filename).name
    if is_monotonic_filename(name):
        return name
    dt = creation_dt or datetime.now(timezone.utc)
    return f"{format_monotonic_prefix(dt)}_{name}"


def select_creation_date_from_tags(tags: dict[str, Any]) -> datetime | None:
    """Select creation date using the Safe metadata fallback hierarchy."""
    # 1. Primary creation-date tags
    for key in PRIMARY_DATE_TAGS:
        dt = parse_timestamp_utc(tags.get(key))
        if dt:
            return dt
    # 2. Secondary date tags
    for key in SECONDARY_DATE_TAGS:
        dt = parse_timestamp_utc(tags.get(key))
        if dt:
            return dt
    # 3. Earliest valid date appearing anywhere in metadata
    candidates: list[datetime] = []
    for k, v in tags.items():
        if isinstance(v, (str, int, float)):
            dt = parse_timestamp_utc(v)
            if dt:
                candidates.append(dt)
    return min(candidates) if candidates else None


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value > 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "favorite", "favourite", "pick", "starred")
    return False


def detect_favorite_from_tags(tags: dict[str, Any]) -> bool:
    """Detect whether cross-OS/editor metadata tags mark this asset as a favorite."""
    # Explicit favorite boolean tags
    for key in FAVORITE_BOOL_TAGS:
        if key in tags and _is_truthy(tags[key]):
            return True

    # Lightroom/XMP pick flag
    for pick_key in ("XMP:Pick", "Pick"):
        if pick_key in tags:
            try:
                if int(tags[pick_key]) == 1:
                    return True
            except (ValueError, TypeError):
                pass

    # Label containing favorite/favourite
    for label_key in ("XMP:Label", "Label"):
        val = tags.get(label_key)
        if isinstance(val, str) and any(tok in val.lower() for tok in ("favorite", "favourite", "fav", "heart")):
            return True

    # Keywords / TagsList / Subject
    for kw_key in FAVORITE_KEYWORD_TAGS:
        val = tags.get(kw_key)
        items: list[str] = []
        if isinstance(val, str):
            items = [x.strip().lower() for x in re.split(r"[,;|]", val)]
        elif isinstance(val, (list, tuple)):
            items = [str(x).strip().lower() for x in val]
        if any(tok in ("favorite", "favourite", "favorites", "favourites", "is_favorite") for tok in items):
            return True

    # Microsoft / Windows Photo Rating (1..99 scale maps to 1..5 stars; 99/5 often marks favorite)
    ms_rating = tags.get("MicrosoftPhoto:Rating")
    if ms_rating is not None:
        try:
            r_int = int(ms_rating)
            if r_int >= 99:
                return True
        except (ValueError, TypeError):
            pass

    return False


def extract_star_rating(tags: dict[str, Any]) -> int:
    """Extract normalized 0-5 star rating from XMP/MicrosoftPhoto tags."""
    for key in STAR_RATING_TAGS:
        if key not in tags or tags[key] is None:
            continue
        try:
            raw = int(float(tags[key]))
        except (ValueError, TypeError):
            continue
        if key == "MicrosoftPhoto:Rating" and raw > 5:
            if raw >= 99:
                return 5
            if raw >= 75:
                return 4
            if raw >= 50:
                return 3
            if raw >= 25:
                return 2
            if raw >= 1:
                return 1
            return 0
        return max(0, min(5, raw))
    return 0


def read_metadata_tags(file_path: Path) -> dict[str, Any]:
    """Read metadata tags using exiftool if available, falling back to Pillow EXIF."""
    tags: dict[str, Any] = {}
    exiftool = shutil.which("exiftool")
    if exiftool and file_path.is_file():
        try:
            proc = subprocess.run(
                [exiftool, "-j", "-G", "-n", str(file_path)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                if isinstance(data, list) and data:
                    raw = data[0]
                    for k, v in raw.items():
                        tags[k] = v
                        if ":" in k:
                            tags[k.split(":", 1)[1]] = v
                    return tags
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass

    # Fallback: Pillow EXIF for image files
    ext = file_path.suffix.lower()
    if ext in IMAGE_EXTS and file_path.is_file():
        try:
            from PIL import Image, ExifTags
            with Image.open(file_path) as img:
                exif = img.getexif()
                if exif:
                    for tag_id, val in exif.items():
                        name = ExifTags.TAGS.get(tag_id, str(tag_id))
                        tags[name] = val
        except Exception:
            pass
    return tags


def extract_creation_ts_and_favorite(file_path: Path, filename: str, declared_ts: str | None = None) -> dict[str, Any]:
    """Return normalized creation_ts_utc, year, is_favorite, and star_rating."""
    tags = read_metadata_tags(file_path)
    dt: datetime | None = None

    # 1. Existing monotonic prefix in filename
    m = MONOTONIC_RE.match(Path(filename).name)
    if m:
        try:
            dt = datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            dt = None

    # 2. Client-declared creation_ts_utc
    if dt is None and declared_ts:
        dt = parse_timestamp_utc(declared_ts)

    # 3. Embedded metadata hierarchy
    if dt is None:
        dt = select_creation_date_from_tags(tags)

    # 4. File mtime fallback
    if dt is None and file_path.exists():
        dt = datetime.fromtimestamp(file_path.stat().st_mtime, tz=timezone.utc)

    if dt is None:
        dt = datetime.now(timezone.utc)

    return {
        "creation_ts_utc": dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "year": dt.astimezone(timezone.utc).year,
        "is_favorite": detect_favorite_from_tags(tags),
        "star_rating": extract_star_rating(tags),
        "tags": tags,
    }


def infer_media_component(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in VIDEO_EXTS:
        return "video"
    return "still"
