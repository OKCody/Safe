"""Unit & integration tests for Slices 2, 3, and 4."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from safe_server.app import create_app
from safe_server.auth import hash_pin
from safe_server.drives import unmount_drive
from safe_server.locks import HeavyJobBusyError, heavy_job_lock
from safe_server.previews import generate_thumbnail


def _make_app(tmp_path: Path, *, mount_preview: bool = False):
    primary = tmp_path / "primary"
    secondary = tmp_path / "secondary"
    preview = tmp_path / "preview"
    primary.mkdir(parents=True)
    secondary.mkdir(parents=True)
    if mount_preview:
        preview.mkdir(parents=True)
    (primary / ".safe_primary_ok").write_text("ok\n")
    (primary / "cody" / "Photos" / "Phone" / "2026").mkdir(parents=True)
    (primary / "cody" / "Documents").mkdir(parents=True)
    (primary / "cody" / "Documents" / "hello.txt").write_bytes(b"0123456789ABCDEF")

    cfg_path = tmp_path / "safe.json"
    cfg_path.write_text(json.dumps({
        "storage": {
            "primary_mount": str(primary),
            "secondary_mount": str(secondary),
            "preview_mount": str(preview),
            "low_space_cutoff_bytes": 1,
        },
        "jobs": {"lock_file": str(tmp_path / "heavy.lock")},
        "auth": {
            "admin_pin_hash": hash_pin("9999"),
            "admin_tokens": ["adm_tok"],
            "users": {"cody": {"display_name": "Cody", "pin_hash": hash_pin("1234"), "tokens": ["usr_tok"]}},
        },
        "timeline_directories": {"cody": "/cody/Photos/Phone"},
    }))
    return create_app(cfg_path), primary, preview


def test_range_request_and_web_upload(tmp_path: Path) -> None:
    app, primary, _ = _make_app(tmp_path)
    client = app.test_client()
    h = {"X-Safe-Token": "usr_tok"}

    r = client.get("/api/files/cody/Documents/hello.txt", headers={**h, "Range": "bytes=2-5"})
    assert r.status_code == 206
    assert r.data == b"2345"
    assert r.headers["Content-Range"] == "bytes 2-5/16"

    # Web multi-file upload to non-timeline dir works
    ru = client.post("/api/upload/web", headers=h, data={
        "user": "cody",
        "target_path": "/cody/Documents",
        "files": [
            (io.BytesIO(b"doc1"), "report.pdf"),
            (io.BytesIO(b"doc2"), "notes.md"),
        ],
    }, content_type="multipart/form-data")
    assert ru.status_code == 200
    assert len(ru.get_json()["results"]) == 2
    assert (primary / "cody" / "Documents" / "report.pdf").exists()


def test_corrupt_sqlite_preserved_and_rebuilt(tmp_path: Path) -> None:
    app, primary, _ = _make_app(tmp_path)
    client = app.test_client()
    h = {"X-Safe-Token": "usr_tok"}
    year_dir = primary / "cody" / "Photos" / "Phone" / "2026"
    photo = year_dir / "20261220T120000Z_sample.jpg"
    photo.write_bytes(b"jpeg-bytes-123")
    # Write a corrupt index.sqlite
    (year_dir / "index.sqlite").write_bytes(b"NOT A VALID SQLITE FILE")

    r = client.post("/api/index/rebuild", headers=h, json={"user": "cody", "year": 2026, "preserve_from_backup": False})
    assert r.status_code == 200
    body = r.get_json()
    assert body["rebuilt_files"] == 1
    assert body["corrupt_backup"] and body["corrupt_backup"].startswith("index.sqlite.corrupt.")
    assert (year_dir / body["corrupt_backup"]).exists()


def test_flock_contention_and_release(tmp_path: Path) -> None:
    lock_file = tmp_path / "test.lock"
    with heavy_job_lock(lock_file, blocking=False):
        with pytest.raises(HeavyJobBusyError):
            with heavy_job_lock(lock_file, blocking=False):
                pass
    # Released cleanly after exiting context
    with heavy_job_lock(lock_file, blocking=False):
        pass


def test_unmount_busy_returns_409(tmp_path: Path) -> None:
    app, _, _ = _make_app(tmp_path)
    cfg = app.config["SAFE_CONFIG"]
    fake_helper = tmp_path / "helper.sh"
    fake_helper.write_text("#!/bin/sh\n")
    mock_proc = subprocess.CompletedProcess(args=[], returncode=32, stdout="", stderr="target is busy")
    with patch("safe_server.drives.subprocess.run", return_value=mock_proc):
        ok, status, payload = unmount_drive(cfg, "Primary", helper_path=fake_helper)
    assert ok is False
    assert status == 409
    assert payload["error_code"] == "DRIVE_BUSY"


def test_preview_missing_graceful_and_immutable_when_present(tmp_path: Path) -> None:
    # Missing preview drive -> 404 (never 503), health still accepting_uploads=True
    app_no, _, _ = _make_app(tmp_path / "no_prev", mount_preview=False)
    c_no = app_no.test_client()
    assert c_no.get("/api/health").get_json()["accepting_uploads"] is True
    assert c_no.get("/api/preview/thumb?user=cody&year=2026&file=a.jpg&v=abc", headers={"X-Safe-Token": "usr_tok"}).status_code == 404

    # Present preview drive -> real Pillow 480px JPEG thumbnail + immutable cache header
    app_yes, primary, preview = _make_app(tmp_path / "with_prev", mount_preview=True)
    src = primary / "cody" / "Photos" / "Phone" / "2026" / "20261220T120000Z_pic.jpg"
    Image.new("RGB", (1200, 800), (100, 150, 200)).save(src, format="JPEG")
    dst = preview / "cody" / "2026" / "20261220T120000Z_pic.jpg.jpg"
    assert generate_thumbnail(src, dst, max_edge=480) is True
    with Image.open(dst) as im:
        assert max(im.size) == 480

    c_yes = app_yes.test_client()
    sha = hashlib.sha256(src.read_bytes()).hexdigest()
    rp = c_yes.get(
        f"/api/preview/thumb?user=cody&year=2026&file=20261220T120000Z_pic.jpg&v={sha}",
        headers={"X-Safe-Token": "usr_tok"},
    )
    assert rp.status_code == 200
    assert "immutable" in rp.headers.get("Cache-Control", "")
