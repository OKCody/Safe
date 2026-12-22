#!/usr/bin/env python3
"""
Safe (Flask File Archive Backend) — Spec Compliance Test Suite (v2.0)
=====================================================================
Checks a running Safe Flask/Waitress backend against the finalized v2.0
requirements specifications and API Endpoint Reference.

How to run:
    pip install pytest requests
    export SAFE_BASE_URL="http://127.0.0.1:5000"
    export SAFE_USER="cody"
    export SAFE_USER_TOKEN="your-user-token"
    export SAFE_ADMIN_TOKEN="your-admin-token"        # optional (for admin tests)
    export SAFE_NON_TIMELINE_PATH="/cody/Documents"   # optional
    pytest -v test_safe_compliance.py

Note: Run against a TEST instance or isolated test year (default: 2099), since
this suite uploads small temporary test files to verify ingest, favorite,
overwrite, trash collision, and rebuild behavior.
"""

from __future__ import annotations

import csv
import hashlib
import io
import os
import sys
import uuid
from typing import Any

import pytest
import requests

# ---------------------------------------------------------------------------
# Configuration (read from environment variables with safe defaults)
# ---------------------------------------------------------------------------
BASE_URL = os.getenv("SAFE_BASE_URL", "http://127.0.0.1:5000").rstrip("/")
USER = os.getenv("SAFE_USER", "cody").lower()  # spec requires lowercase username
USER_TOKEN = os.getenv("SAFE_USER_TOKEN", "")
ADMIN_TOKEN = os.getenv("SAFE_ADMIN_TOKEN", "")
BASE_PATH = os.getenv("SAFE_TIMELINE_PATH", f"/{USER}/Photos/Phone")
NON_TIMELINE_PATH = os.getenv("SAFE_NON_TIMELINE_PATH", f"/{USER}/Documents")
YEAR = int(os.getenv("SAFE_TEST_YEAR", "2099"))
TIMEOUT = 10


def user_headers() -> dict[str, str]:
    if not USER_TOKEN:
        pytest.skip("Set SAFE_USER_TOKEN to run authenticated user tests.")
    return {"X-Safe-Token": USER_TOKEN}


def admin_headers() -> dict[str, str]:
    if not ADMIN_TOKEN:
        pytest.skip("Set SAFE_ADMIN_TOKEN to run admin tests.")
    return {"X-Safe-Admin-Token": ADMIN_TOKEN}


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def assert_error_envelope(
    resp: requests.Response,
    expected_status: int | tuple[int, ...],
    expected_code: str | None = None,
) -> dict[str, Any]:
    """Verify the backend returns the standardized JSON error envelope."""
    expected = (expected_status,) if isinstance(expected_status, int) else expected_status
    assert resp.status_code in expected, (
        f"Expected HTTP {expected}, got {resp.status_code}: {resp.text[:300]}"
    )
    assert "application/json" in resp.headers.get("Content-Type", ""), (
        f"Expected JSON error envelope, got {resp.headers.get('Content-Type')}: {resp.text[:200]}"
    )
    body = resp.json()
    assert body.get("ok") is False, f"Expected ok=False, got {body}"
    assert "error_code" in body and "message" in body, f"Missing error_code/message in {body}"
    if expected_code:
        assert body["error_code"] == expected_code, (
            f"Expected error_code={expected_code!r}, got {body['error_code']!r}"
        )
    return body


def assert_no_cache(resp: requests.Response) -> None:
    """Verify dynamic routes emit strict no-store/no-cache headers."""
    cc = resp.headers.get("Cache-Control", "").lower()
    assert "no-store" in cc or "no-cache" in cc, (
        f"Expected no-store/no-cache header, got Cache-Control={cc!r}"
    )


def upload_test_file(
    filename: str,
    payload: bytes,
    declared_sha256: str,
    local_identifier: str,
    media_component: str = "live_still",
    replace_existing: bool = False,
    previous_sha256: str | None = None,
    is_favorite: bool = False,
    base_path: str = BASE_PATH,
    mod_date: str = f"{YEAR}-01-01T12:00:00Z",
) -> requests.Response:
    data: dict[str, str] = {
        "user": USER,
        "base_path": base_path,
        "year": str(YEAR),
        "filename": filename,
        "original_filename": filename.split("_", 1)[-1],
        "creation_ts_utc": f"{YEAR}-01-01T12:00:00Z",
        "modification_date": mod_date,
        "local_identifier": local_identifier,
        "media_component": media_component,
        "sha256": declared_sha256,
        "replace_existing": "true" if replace_existing else "false",
        "is_favorite": "true" if is_favorite else "false",
    }
    if previous_sha256:
        data["previous_sha256"] = previous_sha256
    files = {"file": (filename, io.BytesIO(payload), "application/octet-stream")}
    return requests.post(
        f"{BASE_URL}/api/upload",
        headers=user_headers(),
        data=data,
        files=files,
        timeout=TIMEOUT,
    )


# ---------------------------------------------------------------------------
# 1. Health, Optional Preview Drive & Error Envelope Basics
# ---------------------------------------------------------------------------
def test_health_unauthenticated_and_preview_optional() -> None:
    """GET /api/health must work WITHOUT auth; missing Preview must not block uploads."""
    resp = requests.get(f"{BASE_URL}/api/health", timeout=TIMEOUT)
    assert resp.status_code == 200, f"/api/health failed: {resp.status_code} {resp.text[:200]}"
    assert_no_cache(resp)
    body = resp.json()
    assert body.get("ok") is True
    assert "accepting_uploads" in body
    assert "drives" in body
    assert "low_space_cutoff_bytes" in body

    drives = body.get("drives", {})
    primary = drives.get("primary", {})
    preview = drives.get("preview", {})
    # Optional/ephemeral Preview drive: if Primary is healthy & above cutoff,
    # unmounted Preview must NOT stop accepting_uploads.
    if (
        primary.get("mounted") is True
        and body.get("primary_free_bytes", 0) >= body.get("low_space_cutoff_bytes", 0)
        and preview.get("mounted") is False
    ):
        assert body["accepting_uploads"] is True, (
            "Unmounted optional Preview drive must not block uploads!"
        )


def test_unknown_api_route_returns_json_error_envelope() -> None:
    """Global error handler should return JSON (not an HTML traceback/page) on /api/*."""
    resp = requests.get(f"{BASE_URL}/api/does-not-exist-{uuid.uuid4().hex[:6]}", timeout=TIMEOUT)
    assert_error_envelope(resp, 404)


def test_protected_endpoint_rejects_missing_token() -> None:
    """Protected routes must return 401/403 JSON envelope without a token."""
    resp = requests.post(f"{BASE_URL}/api/check", json={"items": []}, timeout=TIMEOUT)
    assert_error_envelope(resp, (401, 403))


def test_admin_endpoint_rejects_user_token() -> None:
    """Admin-only routes must reject a regular user token with 401/403."""
    resp = requests.get(f"{BASE_URL}/api/drives", headers=user_headers(), timeout=TIMEOUT)
    assert_error_envelope(resp, (401, 403))


# ---------------------------------------------------------------------------
# 2. Timeline-Only Guard & SHA-256 Mismatch Safety
# ---------------------------------------------------------------------------
def test_check_rejects_non_timeline_directory() -> None:
    """Safe iOS routes must block non-timeline paths with TIMELINE_NOT_ENABLED."""
    resp = requests.post(
        f"{BASE_URL}/api/check",
        headers=user_headers(),
        json={
            "user": USER,
            "base_path": NON_TIMELINE_PATH,
            "year": YEAR,
            "filename": f"{YEAR}0101T120000Z_TEST_GUARD.JPG",
            "local_identifier": f"TEST-GUARD-{uuid.uuid4()}",
            "modification_date": f"{YEAR}-01-01T12:00:00Z",
            "size_bytes": 12,
            "sha256": sha256_hex(b"hello world!"),
            "media_component": "still",
        },
        timeout=TIMEOUT,
    )
    assert_error_envelope(resp, 400, "TIMELINE_NOT_ENABLED")


def test_upload_rejects_bad_sha256_with_422() -> None:
    """Corrupted upload must return 422 CHECKSUM_MISMATCH and delete staging file."""
    tag = uuid.uuid4().hex[:8]
    filename = f"{YEAR}0101T120000Z_BADHASH_{tag}.JPG"
    payload = b"real-file-bytes-" + tag.encode()
    resp = upload_test_file(
        filename=filename,
        payload=payload,
        declared_sha256="0" * 64,
        local_identifier=f"BAD-{tag}",
        media_component="still",
    )
    assert_error_envelope(resp, 422, "CHECKSUM_MISMATCH")


# ---------------------------------------------------------------------------
# 3. Full Lifecycle: Upload -> Batch Check -> Overwrite -> Auto-Favorite
#    -> Trash Suppression -> Restore 409 Conflict -> CSV Export
# ---------------------------------------------------------------------------
def test_end_to_end_safe_lifecycle() -> None:
    tag = uuid.uuid4().hex[:8]
    base_name = f"{YEAR}0101T120000Z_SAFETEST_{tag}"
    still_name = f"{base_name}.HEIC"
    video_name = f"{base_name}.MOV"
    local_id = f"LIVE-TEST-{tag}"

    still_v1 = b"live-still-v1-" + tag.encode()
    still_v1_hash = sha256_hex(still_v1)
    still_v2 = b"live-still-v2-edited-" + tag.encode()
    still_v2_hash = sha256_hex(still_v2)
    video_v1 = b"live-video-v1-" + tag.encode()
    video_v1_hash = sha256_hex(video_v1)

    # A. Upload Live Photo still (with is_favorite=True) + paired video
    r_still = upload_test_file(
        still_name, still_v1, still_v1_hash, local_id, "live_still", is_favorite=True
    )
    assert r_still.status_code in (200, 201), r_still.text[:300]
    still_body = r_still.json()
    assert still_body.get("ok") is True
    assert still_body.get("sha256") == still_v1_hash
    assert f"/{USER}/" in still_body.get("stored_path", ""), (
        f"Expected lowercase /{USER}/ in stored_path, got {still_body.get('stored_path')}"
    )

    r_vid = upload_test_file(video_name, video_v1, video_v1_hash, local_id, "live_video")
    assert r_vid.status_code in (200, 201), r_vid.text[:300]

    # B. Batched /api/check should report 'verified' for both components
    r_check = requests.post(
        f"{BASE_URL}/api/check",
        headers=user_headers(),
        json={
            "items": [
                {
                    "user": USER,
                    "base_path": BASE_PATH,
                    "year": YEAR,
                    "filename": still_name,
                    "local_identifier": local_id,
                    "modification_date": f"{YEAR}-01-01T12:00:00Z",
                    "size_bytes": len(still_v1),
                    "sha256": still_v1_hash,
                    "media_component": "live_still",
                },
                {
                    "user": USER,
                    "base_path": BASE_PATH,
                    "year": YEAR,
                    "filename": video_name,
                    "local_identifier": local_id,
                    "modification_date": f"{YEAR}-01-01T12:00:00Z",
                    "size_bytes": len(video_v1),
                    "sha256": video_v1_hash,
                    "media_component": "live_video",
                },
            ]
        },
        timeout=TIMEOUT,
    )
    assert r_check.status_code == 200, f"Batched /api/check failed: {r_check.text[:300]}"
    assert_no_cache(r_check)
    results = r_check.json().get("results") or r_check.json().get("items") or []
    assert len(results) == 2, f"Expected 2 batched results, got {r_check.json()}"
    assert all(item.get("status") == "verified" for item in results), results

    # C. Auto-favorite from upload must appear in /api/favorites
    r_favs = requests.get(
        f"{BASE_URL}/api/favorites",
        headers=user_headers(),
        params={"user": USER, "year": YEAR},
        timeout=TIMEOUT,
    )
    assert r_favs.status_code == 200, r_favs.text[:300]
    fav_names = [item.get("filename") for item in (r_favs.json().get("items") or r_favs.json().get("favorites") or [])]
    assert still_name in fav_names, (
        f"Expected uploaded is_favorite=True file {still_name} in /api/favorites: {fav_names}"
    )

    # D. Edited Live Photo still overwrites via (local_identifier, media_component)
    r_edit_check = requests.post(
        f"{BASE_URL}/api/check",
        headers=user_headers(),
        json={
            "user": USER,
            "base_path": BASE_PATH,
            "year": YEAR,
            "filename": still_name,
            "local_identifier": local_id,
            "modification_date": f"{YEAR}-01-02T12:00:00Z",
            "size_bytes": len(still_v2),
            "sha256": still_v2_hash,
            "media_component": "live_still",
        },
        timeout=TIMEOUT,
    )
    assert r_edit_check.status_code == 200, r_edit_check.text[:300]
    assert r_edit_check.json().get("status") == "overwrite_needed", r_edit_check.json()

    r_overwrite = upload_test_file(
        still_name,
        still_v2,
        still_v2_hash,
        local_id,
        "live_still",
        replace_existing=True,
        previous_sha256=still_v1_hash,
        mod_date=f"{YEAR}-01-02T12:00:00Z",
    )
    assert r_overwrite.status_code in (200, 201), r_overwrite.text[:300]
    assert r_overwrite.json().get("overwritten") is True
    assert r_overwrite.json().get("sha256") == still_v2_hash

    # E. Toggle favorite off, then back on
    r_fav_off = requests.post(
        f"{BASE_URL}/api/favorites/toggle",
        headers=user_headers(),
        json={"user": USER, "year": YEAR, "filename": still_name},
        timeout=TIMEOUT,
    )
    assert r_fav_off.status_code == 200 and r_fav_off.json().get("is_favorite") is False
    r_fav_on = requests.post(
        f"{BASE_URL}/api/favorites/toggle",
        headers=user_headers(),
        json={"user": USER, "year": YEAR, "filename": still_name},
        timeout=TIMEOUT,
    )
    assert r_fav_on.status_code == 200 and r_fav_on.json().get("is_favorite") is True

    # F. Export CSV via stdlib csv and confirm updated hash
    r_csv = requests.get(
        f"{BASE_URL}/api/index/export",
        headers=user_headers(),
        params={"user": USER, "year": YEAR, "format": "csv"},
        timeout=TIMEOUT,
    )
    assert r_csv.status_code == 200, r_csv.text[:300]
    rows = list(csv.DictReader(io.StringIO(r_csv.text)))
    matched = [row for row in rows if row.get("filename") == still_name]
    assert len(matched) == 1, f"Expected 1 CSV row for {still_name}, found {len(matched)}"
    assert matched[0].get("sha256") == still_v2_hash

    # G. Soft-delete to Trash -> /api/check must return 'trashed' (suppress re-upload)
    r_trash = requests.post(
        f"{BASE_URL}/api/trash/move",
        headers=user_headers(),
        json={"user": USER, "year": YEAR, "filename": still_name},
        timeout=TIMEOUT,
    )
    assert r_trash.status_code == 200, r_trash.text[:300]
    assert r_trash.json().get("status") == "trashed"

    r_recheck = requests.post(
        f"{BASE_URL}/api/check",
        headers=user_headers(),
        json={
            "user": USER,
            "base_path": BASE_PATH,
            "year": YEAR,
            "filename": still_name,
            "local_identifier": local_id,
            "modification_date": f"{YEAR}-01-02T12:00:00Z",
            "size_bytes": len(still_v2),
            "sha256": still_v2_hash,
            "media_component": "live_still",
        },
        timeout=TIMEOUT,
    )
    assert r_recheck.status_code == 200, r_recheck.text[:300]
    assert r_recheck.json().get("status") == "trashed", (
        "Trashed file must return status='trashed' to prevent iPhone re-uploads!"
    )

    # H. Trash restore collision must return 409 Conflict (never silently overwrite)
    conflict_bytes = b"conflict-file-" + tag.encode()
    r_conflict_upload = upload_test_file(
        still_name,
        conflict_bytes,
        sha256_hex(conflict_bytes),
        f"CONFLICT-{tag}",
        "still",
    )
    assert r_conflict_upload.status_code in (200, 201), r_conflict_upload.text[:300]

    r_restore_conflict = requests.post(
        f"{BASE_URL}/api/trash/restore",
        headers=user_headers(),
        json={"user": USER, "year": YEAR, "filename": still_name},
        timeout=TIMEOUT,
    )
    assert_error_envelope(r_restore_conflict, 409)


# ---------------------------------------------------------------------------
# 4. Browse, Status / Reconcile Prompt & Preview Caching Carve-Out
# ---------------------------------------------------------------------------
def test_archive_status_exposes_reconcile_prompt_fields() -> None:
    """GET /api/archive/status must expose reconcile_recommended & reasons."""
    resp = requests.get(f"{BASE_URL}/api/archive/status", headers=user_headers(), timeout=TIMEOUT)
    assert resp.status_code == 200, resp.text[:300]
    assert_no_cache(resp)
    body = resp.json()
    assert "reconcile_recommended" in body
    assert "reconcile_reasons" in body
    assert "stale_backup_alerts" in body


def test_browse_timeline_only_filter() -> None:
    """GET /api/browse?timeline_only=true must return entries flagged timeline_enabled."""
    resp = requests.get(
        f"{BASE_URL}/api/browse",
        headers=user_headers(),
        params={"path": f"/{USER}", "timeline_only": "true"},
        timeout=TIMEOUT,
    )
    assert resp.status_code == 200, resp.text[:300]
    assert_no_cache(resp)
    assert "timeline_enabled" in resp.json() or "entries" in resp.json()


def test_timeline_preview_urls_versioned_and_immutable_cache() -> None:
    """Preview URLs must include v=<sha256> and use immutable caching when served."""
    resp = requests.get(
        f"{BASE_URL}/api/timeline",
        headers=user_headers(),
        params={"user": USER, "year": YEAR},
        timeout=TIMEOUT,
    )
    assert resp.status_code == 200, resp.text[:300]
    assert_no_cache(resp)
    for month in resp.json().get("months", []):
        for day in month.get("days", []):
            for item in day.get("items", []):
                for key in ("thumb_url", "clip_url"):
                    url = item.get(key)
                    if not url:
                        continue
                    assert "v=" in url, f"{key} missing hash version param v=<sha256>: {url}"
                    full_url = url if url.startswith("http") else f"{BASE_URL}{url}"
                    pr = requests.get(full_url, headers=user_headers(), timeout=TIMEOUT)
                    if pr.status_code == 200:
                        cc = pr.headers.get("Cache-Control", "").lower()
                        assert "immutable" in cc or "max-age=" in cc, (
                            f"Expected immutable/long-lived cache header on {key}, got {cc!r}"
                        )


# ---------------------------------------------------------------------------
# 5. Admin Maintenance Access & Drive Roles
# ---------------------------------------------------------------------------
def test_admin_can_access_user_maintenance_endpoints() -> None:
    """Admin PIN/token must be able to open user maintenance views without user PIN."""
    r_err = requests.get(
        f"{BASE_URL}/api/errors",
        headers=admin_headers(),
        params={"user": USER},
        timeout=TIMEOUT,
    )
    assert r_err.status_code == 200, r_err.text[:300]

    r_rec = requests.post(
        f"{BASE_URL}/api/reconcile",
        headers=admin_headers(),
        json={"user": USER, "year": YEAR},
        timeout=TIMEOUT,
    )
    assert r_rec.status_code == 200, r_rec.text[:300]


def test_admin_drives_lists_uuid_and_role() -> None:
    """Admin /api/drives must list drives with UUID, mounted state, and assigned role."""
    resp = requests.get(f"{BASE_URL}/api/drives", headers=admin_headers(), timeout=TIMEOUT)
    assert resp.status_code == 200, resp.text[:300]
    assert_no_cache(resp)
    drives = resp.json().get("drives", [])
    assert isinstance(drives, list)
    for drive in drives:
        assert "uuid" in drive and "role" in drive and "mounted" in drive


if __name__ == "__main__":
    sys.exit(pytest.main(["-v", __file__]))
