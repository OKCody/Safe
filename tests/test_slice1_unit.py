"""Slice 1 unit tests for SafeServer core data safety and metadata logic."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from safe_server.app import create_app
from safe_server.auth import hash_pin, verify_pin
from safe_server.metadata import (
    detect_favorite_from_tags,
    extract_star_rating,
    is_monotonic_filename,
    select_creation_date_from_tags,
)
from safe_server.storage import ChecksumMismatchError, stream_write_and_hash


def test_sha256_mismatch_deletes_staging_file(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    primary.mkdir()
    dest = primary / "cody" / "2026" / "20260101T000000Z_bad.jpg"
    with pytest.raises(ChecksumMismatchError):
        stream_write_and_hash(
            io.BytesIO(b"actual-bytes"),
            dest,
            primary,
            expected_sha256="f" * 64,
            low_space_cutoff_bytes=1,
        )
    assert not dest.exists()
    staging = primary / ".safe_staging"
    assert list(staging.glob("*.part")) == []


def test_metadata_date_fallback_hierarchy() -> None:
    # Primary wins over secondary
    dt = select_creation_date_from_tags({
        "EXIF:DateTimeOriginal": "2025:06:15 10:30:00",
        "XMP:CreateDate": "2024:01:01 00:00:00",
    })
    assert dt is not None and dt.year == 2025 and dt.month == 6

    # Secondary wins when primary missing or sentinel
    dt2 = select_creation_date_from_tags({
        "EXIF:DateTimeOriginal": "0000:00:00 00:00:00",
        "XMP:CreateDate": "2023:04:12 08:00:00",
    })
    assert dt2 is not None and dt2.year == 2023 and dt2.month == 4

    # Last resort: earliest valid timestamp excluding 1970-01-01
    dt3 = select_creation_date_from_tags({
        "RandomA": "1970-01-01T00:00:00Z",
        "RandomB": "2021-09-10T12:00:00Z",
        "RandomC": "2024-02-02T12:00:00Z",
    })
    assert dt3 is not None and dt3.year == 2021 and dt3.month == 9


def test_cross_os_favorite_detection() -> None:
    assert detect_favorite_from_tags({"Favorite": True}) is True
    assert detect_favorite_from_tags({"XMP:Favorite": "1"}) is True
    assert detect_favorite_from_tags({"EXIF:Favorite": 1}) is True
    assert detect_favorite_from_tags({"XMP:Pick": 1}) is True
    assert detect_favorite_from_tags({"XMP:Label": "Favorite"}) is True
    assert detect_favorite_from_tags({"Keywords": ["family", "favourite"]}) is True
    assert detect_favorite_from_tags({"XMP:TagsList": "vacation, favorite"}) is True
    assert detect_favorite_from_tags({"MicrosoftPhoto:Rating": 99}) is True
    assert detect_favorite_from_tags({"Keywords": ["vacation"]}) is False
    assert extract_star_rating({"MicrosoftPhoto:Rating": 75}) == 4
    assert is_monotonic_filename("20261220T152000Z_IMG_4920.HEIC") is True
    assert is_monotonic_filename("IMG_4920.HEIC") is False


def test_pin_hashing() -> None:
    h = hash_pin("1234")
    assert verify_pin("1234", h) is True
    assert verify_pin("4321", h) is False


def test_timeline_not_enabled_and_trash_collision(tmp_path: Path) -> None:
    import hashlib

    primary = tmp_path / "primary"
    primary.mkdir()
    (primary / "cody" / "Photos" / "Phone" / "2026").mkdir(parents=True)
    (primary / "cody" / "Documents").mkdir(parents=True)
    cfg_path = tmp_path / "safe.json"
    cfg_path.write_text(json.dumps({
        "storage": {
            "primary_mount": str(primary),
            "secondary_mount": str(tmp_path / "secondary"),
            "preview_mount": str(tmp_path / "preview"),
            "low_space_cutoff_bytes": 1,
        },
        "auth": {
            "admin_pin_hash": hash_pin("9999"),
            "admin_tokens": ["adm_tok"],
            "users": {"cody": {"display_name": "Cody", "pin_hash": hash_pin("1234"), "tokens": ["usr_tok"]}},
        },
        "timeline_directories": {"cody": "/cody/Photos/Phone"},
    }))
    app = create_app(cfg_path)
    client = app.test_client()
    headers = {"X-Safe-Token": "usr_tok"}

    # Non-timeline rejected on /api/check
    r = client.post("/api/check", headers=headers, json={
        "user": "cody",
        "base_path": "/cody/Documents",
        "year": 2026,
        "filename": "20260101T000000Z_doc.pdf",
        "sha256": "a" * 64,
    })
    assert r.status_code == 400
    assert r.get_json()["error_code"] == "TIMELINE_NOT_ENABLED"

    # Upload -> Trash -> Upload same name -> Restore returns 409 Conflict
    data1 = b"photo-one"
    sha1 = hashlib.sha256(data1).hexdigest()
    r1 = client.post("/api/upload", headers=headers, data={
        "user": "cody",
        "base_path": "/cody/Photos/Phone",
        "year": "2026",
        "filename": "20260101T000000Z_IMG_0001.JPG",
        "sha256": sha1,
        "file": (io.BytesIO(data1), "20260101T000000Z_IMG_0001.JPG"),
    }, content_type="multipart/form-data")
    assert r1.status_code == 201

    assert client.post("/api/trash/move", headers=headers, json={
        "user": "cody", "year": 2026, "filename": "20260101T000000Z_IMG_0001.JPG",
    }).status_code == 200

    data2 = b"photo-two"
    sha2 = hashlib.sha256(data2).hexdigest()
    assert client.post("/api/upload", headers=headers, data={
        "user": "cody",
        "base_path": "/cody/Photos/Phone",
        "year": "2026",
        "filename": "20260101T000000Z_IMG_0001.JPG",
        "sha256": sha2,
        "file": (io.BytesIO(data2), "20260101T000000Z_IMG_0001.JPG"),
    }, content_type="multipart/form-data").status_code == 201

    r_conflict = client.post("/api/trash/restore", headers=headers, json={
        "user": "cody", "year": 2026, "filename": "20260101T000000Z_IMG_0001.JPG",
    })
    assert r_conflict.status_code == 409
