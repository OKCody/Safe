"""Additional Flask routes for Slices 2, 3, and 4 registered via Blueprint.

- Slice 2: GET /api/browse, GET /api/files/<path>, POST /api/upload/web, GET /
- Slice 3: GET /api/years, GET /api/timeline, POST /api/reconcile,
           POST /api/index/rebuild, GET /api/errors, POST /api/errors/retry,
           GET /api/alerts/stale, GET /trash, GET /errors
- Slice 4: GET /api/preview/thumb, GET /api/preview/clip, POST /api/preview/generate,
           GET /api/drives, POST /api/drives/mount, POST /api/drives/unmount,
           POST /api/drives/role, GET /api/settings, PUT /api/settings,
           POST /api/users/create, POST /api/jobs/rsync, POST /api/jobs/rclone,
           POST /api/jobs/scrub, GET /settings
"""

from __future__ import annotations

import mimetypes
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from flask import Blueprint, Response, current_app, jsonify, make_response, render_template, request, send_file

from .auth import hash_pin, is_valid_admin, resolve_user_from_request
from .config import ConfigStore, canonical_username
from .db import (
    get_file_by_filename,
    list_year_files,
    load_metadata_map_from_backup,
    preserve_corrupt_db,
    update_file_status,
    upsert_file_record,
    verify_db_readable,
)
from .drives import VALID_ROLES, assign_drive_role, list_drives, mount_drive, unmount_drive
from .locks import HeavyJobBusyError, heavy_job_lock
from .metadata import (
    ensure_monotonic_filename,
    extract_creation_ts_and_favorite,
    infer_media_component,
    is_monotonic_filename,
    parse_timestamp_utc,
)
from .previews import enqueue_preview, generate_preview_for_file, get_clip_path, get_thumb_path
from .storage import (
    PathTraversalError,
    compute_file_sha256,
    has_primary_sentinel,
    resolve_safe_path,
    sanitize_filename,
    stream_write_and_hash,
)

bp = Blueprint("safe_extra", __name__)
YEAR_DIR_RE = re.compile(r"^\d{4}$")


def _cfg() -> ConfigStore:
    return current_app.config["SAFE_CONFIG"]


def _err_store():
    return current_app.config["SAFE_ERROR_STORE"]


def _err(status: int, code: str, message: str, details: dict[str, Any] | None = None):
    return make_response(jsonify({"ok": False, "error_code": code, "message": message, "details": details or {}}), status)


def _sprite_svg() -> str:
    sprite_path = Path(__file__).resolve().parent.parent / "static" / "icons" / "safe_icons_sprite.svg"
    if sprite_path.is_file():
        return sprite_path.read_text(encoding="utf-8")
    return ""


def _require_user(fn: Callable):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        cfg = _cfg()
        user = resolve_user_from_request(request, cfg)
        if not user and is_valid_admin(request, cfg):
            return fn(*args, auth_user=None, auth_is_admin=True, **kwargs)
        if not user:
            return _err(401, "UNAUTHORIZED", "Valid X-Safe-Token required.")
        return fn(*args, auth_user=user, auth_is_admin=False, **kwargs)
    return wrapper


def _require_admin(fn: Callable):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not is_valid_admin(request, _cfg()):
            return _err(403, "FORBIDDEN", "Valid X-Safe-Admin-Token required.")
        return fn(*args, **kwargs)
    return wrapper


def _is_path_timeline_enabled(cfg: ConfigStore, rel_path: str) -> bool:
    norm = "/" + (rel_path or "").strip("/")
    for _, tpath in cfg.data.get("timeline_directories", {}).items():
        if tpath and ("/" + tpath.strip("/")).lower() == norm.lower():
            return True
    return False


# ---------------------------------------------------------------------------
# Slice 2: HTML Shell, Browse, Range File Streaming, Web Multi-Upload
# ---------------------------------------------------------------------------
@bp.route("/", methods=["GET"])
def page_index():
    tab = "timeline" if request.args.get("view") == "timeline" else "files"
    return render_template("index.html", active_tab=tab, icon_sprite=_sprite_svg())


@bp.route("/trash", methods=["GET"])
def page_trash():
    return render_template("trash.html", active_tab="trash", icon_sprite=_sprite_svg())


@bp.route("/errors", methods=["GET"])
def page_errors():
    return render_template("errors.html", active_tab="errors", icon_sprite=_sprite_svg())


@bp.route("/settings", methods=["GET"])
def page_settings():
    return render_template("settings.html", active_tab="settings", icon_sprite=_sprite_svg())


@bp.route("/api/browse", methods=["GET"])
@_require_user
def api_browse(auth_user: str | None, auth_is_admin: bool):
    cfg = _cfg()
    rel_path = request.args.get("path", "/")
    timeline_only = request.args.get("timeline_only", "false").lower() in ("1", "true", "yes")
    primary = cfg.get_primary_root()

    try:
        target = resolve_safe_path(primary, rel_path)
    except PathTraversalError as exc:
        return _err(400, "INVALID_PATH", str(exc))

    norm_path = "/" + rel_path.strip("/") if rel_path.strip("/") else "/"
    entries: list[dict[str, Any]] = []

    if timeline_only:
        for uname, tpath in sorted(cfg.data.get("timeline_directories", {}).items()):
            if not tpath:
                continue
            full_t = "/" + tpath.strip("/")
            entries.append({
                "name": Path(full_t).name,
                "path": full_t,
                "user": uname,
                "is_dir": True,
                "timeline_enabled": True,
                "reconcile_recommended": False,
            })
        return jsonify({
            "ok": True,
            "path": norm_path,
            "timeline_enabled": _is_path_timeline_enabled(cfg, norm_path),
            "reconcile_recommended": False,
            "entries": entries,
        })

    if not target.is_dir():
        return _err(404, "NOT_FOUND", f"Directory '{norm_path}' not found.")

    from .app import _detect_reconcile_status
    rec_needed, _, rec_targets = _detect_reconcile_status(cfg)
    target_years = {(t["user"], str(t["year"])) for t in rec_targets}

    # Build quick lookup for exception-only status in timeline year folders
    db_status_map: dict[str, str] = {}
    if (target / "index.sqlite").exists():
        for row in list_year_files(target):
            db_status_map[row["filename"]] = row["status"]

    for entry in sorted(os.scandir(target), key=lambda e: (not e.is_dir(), e.name.lower())):
        if entry.name.startswith(".") or entry.name.startswith("index.sqlite"):
            continue
        child_rel = (norm_path.rstrip("/") + "/" + entry.name) if norm_path != "/" else ("/" + entry.name)
        if entry.is_dir():
            is_tl = _is_path_timeline_enabled(cfg, child_rel)
            dir_rec = any(child_rel.lower().endswith(f"/{yr}") for _, yr in target_years)
            entries.append({
                "name": entry.name,
                "path": child_rel,
                "is_dir": True,
                "timeline_enabled": is_tl,
                "reconcile_recommended": dir_rec,
            })
        else:
            st = entry.stat(follow_symlinks=False)
            status = db_status_map.get(entry.name, "verified" if not db_status_map else "unindexed")
            entries.append({
                "name": entry.name,
                "path": child_rel,
                "is_dir": False,
                "ext": Path(entry.name).suffix.lower(),
                "size_bytes": st.st_size,
                "mtime": st.st_mtime,
                "status": status,
                "timeline_enabled": False,
            })

    return jsonify({
        "ok": True,
        "path": norm_path,
        "timeline_enabled": _is_path_timeline_enabled(cfg, norm_path),
        "reconcile_recommended": rec_needed,
        "entries": entries,
    })


@bp.route("/api/files/<path:rel_path>", methods=["GET"])
@_require_user
def api_serve_file(rel_path: str, auth_user: str | None, auth_is_admin: bool):
    cfg = _cfg()
    try:
        file_path = resolve_safe_path(cfg.get_primary_root(), rel_path)
    except PathTraversalError as exc:
        return _err(400, "INVALID_PATH", str(exc))
    if not file_path.is_file():
        return _err(404, "NOT_FOUND", "File not found.")

    file_size = file_path.stat().st_size
    mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    range_header = request.headers.get("Range")

    if range_header:
        m = re.match(r"bytes=(\d*)-(\d*)", range_header)
        if m:
            start_s, end_s = m.groups()
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else file_size - 1
            if start >= file_size or start > end:
                return _err(416, "RANGE_NOT_SATISFIABLE", "Requested range not satisfiable.")
            end = min(end, file_size - 1)
            length = end - start + 1

            def _gen():
                with open(file_path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk

            resp = Response(_gen(), status=206, mimetype=mime_type)
            resp.headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            resp.headers["Accept-Ranges"] = "bytes"
            resp.headers["Content-Length"] = str(length)
            return resp

    resp = send_file(file_path, mimetype=mime_type, conditional=False)
    resp.headers["Accept-Ranges"] = "bytes"
    return resp


@bp.route("/api/upload/web", methods=["POST"])
@_require_user
def api_upload_web(auth_user: str | None, auth_is_admin: bool):
    cfg = _cfg()
    primary = cfg.get_primary_root()
    if not primary.is_dir():
        return _err(503, "PRIMARY_UNMOUNTED", "Primary storage drive is not mounted.")

    target_rel = request.form.get("target_path", "/")
    user_arg = request.form.get("user") or auth_user or ""
    files = request.files.getlist("files") or request.files.getlist("file")
    if not files:
        return _err(400, "MISSING_FILE", "At least one file is required.")

    try:
        target_dir = resolve_safe_path(primary, target_rel)
    except PathTraversalError as exc:
        return _err(400, "INVALID_PATH", str(exc))

    is_tl = _is_path_timeline_enabled(cfg, target_rel)
    cutoff = int(cfg.data["storage"]["low_space_cutoff_bytes"])
    staging_dirname = cfg.data["storage"].get("staging_dirname", ".safe_staging")
    results: list[dict[str, Any]] = []

    for fobj in files:
        try:
            safe_name = sanitize_filename(fobj.filename or "upload.bin")
            if is_tl:
                # Stage first inside target's current year or inferred year after metadata check
                now_utc = datetime.now(timezone.utc)
                final_name = safe_name if is_monotonic_filename(safe_name) else ensure_monotonic_filename(safe_name, now_utc)
                dest_dir = target_dir / str(now_utc.year)
                dest_path = resolve_safe_path(dest_dir, final_name)
                sha, size_bytes = stream_write_and_hash(
                    fobj.stream, dest_path, primary,
                    low_space_cutoff_bytes=cutoff, staging_dirname=staging_dirname,
                )
                meta = extract_creation_ts_and_favorite(dest_path, final_name)
                year = int(meta["year"])
                if year != now_utc.year:
                    new_dir = target_dir / str(year)
                    new_name = ensure_monotonic_filename(safe_name, parse_timestamp_utc(meta["creation_ts_utc"]))
                    new_dest = resolve_safe_path(new_dir, new_name)
                    new_dest.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(dest_path, new_dest)
                    dest_path = new_dest
                    final_name = new_name
                    dest_dir = new_dir
                rel_stored = f"/{target_rel.strip('/')}/{year}/{final_name}"
                upsert_file_record(dest_dir, {
                    "relative_path": rel_stored,
                    "filename": final_name,
                    "original_filename": safe_name,
                    "sha256": sha,
                    "size_bytes": size_bytes,
                    "creation_ts_utc": meta["creation_ts_utc"],
                    "modification_date": meta["creation_ts_utc"],
                    "media_component": infer_media_component(final_name),
                    "is_favorite": meta["is_favorite"],
                    "status": "verified",
                    "star_rating": meta["star_rating"],
                    "mtime": dest_path.stat().st_mtime,
                })
                if user_arg:
                    try:
                        enqueue_preview(cfg, canonical_username(user_arg), year, final_name, dest_path)
                    except ValueError:
                        pass
                results.append({"ok": True, "filename": final_name, "sha256": sha, "size_bytes": size_bytes, "stored_path": rel_stored})
            else:
                dest_path = resolve_safe_path(target_dir, safe_name)
                sha, size_bytes = stream_write_and_hash(
                    fobj.stream, dest_path, primary,
                    low_space_cutoff_bytes=cutoff, staging_dirname=staging_dirname,
                )
                results.append({"ok": True, "filename": safe_name, "sha256": sha, "size_bytes": size_bytes, "stored_path": f"/{target_rel.strip('/')}/{safe_name}"})
        except Exception as exc:
            _err_store().log_error(str(exc), user=user_arg or None, filename=getattr(fobj, "filename", None), error_code="WEB_UPLOAD_ERROR")
            results.append({"ok": False, "filename": getattr(fobj, "filename", ""), "error": str(exc)})

    return jsonify({"ok": True, "results": results})


# ---------------------------------------------------------------------------
# Slice 3: Years, Timeline, Reconcile, Rebuild, Errors & Stale Alerts
# ---------------------------------------------------------------------------
@bp.route("/api/years", methods=["GET"])
@_require_user
def api_years(auth_user: str | None, auth_is_admin: bool):
    cfg = _cfg()
    user_arg = request.args.get("user") or auth_user
    if not user_arg:
        return _err(400, "INVALID_USER", "user query parameter is required.")
    user = canonical_username(user_arg)
    base_rel = cfg.get_timeline_path(user)
    if not base_rel:
        return jsonify({"ok": True, "user": user, "years": []})
    base_dir = resolve_safe_path(cfg.get_primary_root(), base_rel.strip("/"))
    years: list[int] = []
    if base_dir.is_dir():
        for entry in os.scandir(base_dir):
            if entry.is_dir() and YEAR_DIR_RE.match(entry.name):
                years.append(int(entry.name))
    years.sort(reverse=True)
    return jsonify({"ok": True, "user": user, "years": years})


@bp.route("/api/timeline", methods=["GET"])
@_require_user
def api_timeline(auth_user: str | None, auth_is_admin: bool):
    cfg = _cfg()
    user_arg = request.args.get("user") or auth_user
    year_arg = request.args.get("year")
    fav_only = request.args.get("favorites_only", "false").lower() in ("1", "true", "yes")
    if not user_arg or not year_arg:
        return _err(400, "BAD_REQUEST", "user and year query parameters are required.")
    user = canonical_username(user_arg)
    year = int(year_arg)
    base_rel = cfg.get_timeline_path(user)
    if not base_rel:
        return _err(400, "TIMELINE_NOT_ENABLED", f"No timeline directory configured for '{user}'.")

    year_dir = resolve_safe_path(cfg.get_primary_root(), f"{base_rel.strip('/')}/{year}")
    rows = list_year_files(year_dir, status="verified", favorites_only=fav_only)

    # Index paired live_video files by stem
    videos_by_stem: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r.get("media_component") == "live_video":
            stem = Path(r["filename"]).stem
            videos_by_stem[stem] = r

    months_map: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        if r.get("media_component") == "live_video":
            continue
        ts = r.get("creation_ts_utc") or f"{year}-01-01T00:00:00Z"
        date_str = ts[:10]
        month_str = date_str[5:7]
        sha = r.get("sha256", "")
        fname = r["filename"]
        paired_vid = videos_by_stem.get(Path(fname).stem) if r.get("media_component") == "live_still" else None
        item: dict[str, Any] = {
            "id": r["id"],
            "filename": fname,
            "type": r.get("media_component") or "still",
            "creation_ts_utc": ts,
            "is_favorite": bool(r.get("is_favorite")),
            "star_rating": int(r.get("star_rating") or 0),
            "sha256": sha,
            "thumb_url": f"/api/preview/thumb?user={user}&year={year}&file={fname}&v={sha}",
            "clip_url": None,
            "paired_video": None,
        }
        if paired_vid:
            vname = paired_vid["filename"]
            vsha = paired_vid["sha256"]
            item["paired_video"] = vname
            item["clip_url"] = f"/api/preview/clip?user={user}&year={year}&file={vname}&v={vsha}"
        elif r.get("media_component") == "video":
            item["clip_url"] = f"/api/preview/clip?user={user}&year={year}&file={fname}&v={sha}"
        months_map[month_str][date_str].append(item)

    months_out = []
    for m_key in sorted(months_map.keys(), reverse=True):
        days_out = [{"date": d_key, "items": months_map[m_key][d_key]} for d_key in sorted(months_map[m_key].keys(), reverse=True)]
        months_out.append({"month": m_key, "days": days_out})

    return jsonify({"ok": True, "user": user, "year": year, "months": months_out})


@bp.route("/api/reconcile", methods=["POST"])
@_require_user
def api_reconcile(auth_user: str | None, auth_is_admin: bool):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    user_arg = body.get("user") or auth_user
    year_arg = body.get("year")
    if not user_arg or not year_arg:
        return _err(400, "BAD_REQUEST", "user and year are required.")
    user = canonical_username(user_arg)
    year = int(year_arg)
    base_rel = cfg.get_timeline_path(user)
    if not base_rel:
        return _err(400, "TIMELINE_NOT_ENABLED", f"No timeline directory configured for '{user}'.")

    year_dir = resolve_safe_path(cfg.get_primary_root(), f"{base_rel.strip('/')}/{year}")
    if not year_dir.is_dir():
        return jsonify({"ok": True, "scanned_files": 0, "newly_indexed": 0, "marked_missing": 0, "checksum_errors": 0})

    existing_rows = {r["filename"]: r for r in list_year_files(year_dir)}
    seen: set[str] = set()
    scanned = 0
    newly_indexed = 0
    marked_missing = 0

    for entry in os.scandir(year_dir):
        if not entry.is_file():
            continue
        if entry.name.startswith("index.sqlite") or entry.name.startswith(".") or entry.name == "index.csv":
            continue
        scanned += 1
        seen.add(entry.name)
        st = entry.stat(follow_symlinks=False)
        existing = existing_rows.get(entry.name)
        # Fast-path compare (filename, size_bytes, mtime)
        if existing and int(existing.get("size_bytes", -1)) == st.st_size and abs((existing.get("mtime") or 0) - st.st_mtime) < 1.0:
            if existing.get("status") == "missing":
                update_file_status(year_dir, entry.name, "verified")
            continue

        file_path = Path(entry.path)
        sha = compute_file_sha256(file_path)
        meta = extract_creation_ts_and_favorite(file_path, entry.name)
        rel_stored = f"/{base_rel.strip('/')}/{year}/{entry.name}"
        upsert_file_record(year_dir, {
            "relative_path": rel_stored,
            "filename": entry.name,
            "original_filename": entry.name,
            "sha256": sha,
            "size_bytes": st.st_size,
            "creation_ts_utc": meta["creation_ts_utc"],
            "modification_date": meta["creation_ts_utc"],
            "media_component": infer_media_component(entry.name),
            "is_favorite": meta["is_favorite"],
            "status": "verified",
            "star_rating": meta["star_rating"],
            "mtime": st.st_mtime,
        })
        if not existing:
            newly_indexed += 1

    for fname, row in existing_rows.items():
        if fname not in seen and row.get("status") == "verified":
            update_file_status(year_dir, fname, "missing")
            marked_missing += 1

    cfg.update(lambda d: d.setdefault("state", {}).__setitem__("drive_remounted", False))
    return jsonify({
        "ok": True,
        "scanned_files": scanned,
        "newly_indexed": newly_indexed,
        "marked_missing": marked_missing,
        "checksum_errors": 0,
    })


@bp.route("/api/index/rebuild", methods=["POST"])
@_require_user
def api_index_rebuild(auth_user: str | None, auth_is_admin: bool):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    user_arg = body.get("user") or auth_user
    year_arg = body.get("year")
    preserve = bool(body.get("preserve_from_backup", True))
    if not user_arg or not year_arg:
        return _err(400, "BAD_REQUEST", "user and year are required.")
    user = canonical_username(user_arg)
    year = int(year_arg)
    base_rel = cfg.get_timeline_path(user)
    if not base_rel:
        return _err(400, "TIMELINE_NOT_ENABLED", f"No timeline directory configured for '{user}'.")

    year_dir = resolve_safe_path(cfg.get_primary_root(), f"{base_rel.strip('/')}/{year}")
    trash_dir = resolve_safe_path(cfg.get_primary_root(), f"{base_rel.strip('/')}/_trash/{year}")
    year_dir.mkdir(parents=True, exist_ok=True)

    meta_map: dict[str, dict[str, Any]] = {}
    if preserve:
        sec_year_dir = cfg.get_secondary_root() / base_rel.strip("/") / str(year)
        csv_path = year_dir / "index.csv"
        meta_map = load_metadata_map_from_backup(sec_year_dir if sec_year_dir.is_dir() else None, csv_path if csv_path.is_file() else None)

    warnings: list[str] = []
    preserved_backup_path = None
    db_path = year_dir / "index.sqlite"
    if db_path.exists() and not verify_db_readable(db_path):
        bak = preserve_corrupt_db(year_dir)
        preserved_backup_path = str(bak.name) if bak else None
        warnings.append(f"Corrupt database preserved as {preserved_backup_path}")
    elif db_path.exists():
        bak = preserve_corrupt_db(year_dir)
        preserved_backup_path = str(bak.name) if bak else None

    rebuilt_files = 0
    preserved_metadata = 0
    for directory, status_val, rel_prefix in (
        (year_dir, "verified", f"/{base_rel.strip('/')}/{year}"),
        (trash_dir, "trashed", f"/{base_rel.strip('/')}/_trash/{year}"),
    ):
        if not directory.is_dir():
            continue
        for entry in os.scandir(directory):
            if not entry.is_file():
                continue
            if entry.name.startswith("index.sqlite") or entry.name.startswith(".") or entry.name == "index.csv":
                continue
            fpath = Path(entry.path)
            st = fpath.stat()
            sha = compute_file_sha256(fpath)
            meta = extract_creation_ts_and_favorite(fpath, entry.name)
            saved = meta_map.get(sha, {})
            if saved:
                preserved_metadata += 1
            upsert_file_record(year_dir, {
                "relative_path": f"{rel_prefix}/{entry.name}",
                "filename": entry.name,
                "original_filename": entry.name,
                "sha256": sha,
                "size_bytes": st.st_size,
                "creation_ts_utc": meta["creation_ts_utc"],
                "modification_date": meta["creation_ts_utc"],
                "local_identifier": saved.get("local_identifier"),
                "media_component": infer_media_component(entry.name),
                "is_favorite": bool(meta["is_favorite"] or saved.get("is_favorite")),
                "status": status_val,
                "star_rating": int(saved.get("star_rating") or meta.get("star_rating") or 0),
                "mtime": st.st_mtime,
            })
            rebuilt_files += 1

    return jsonify({
        "ok": True,
        "user": user,
        "year": year,
        "rebuilt_files": rebuilt_files,
        "preserved_metadata": preserved_metadata,
        "corrupt_backup": preserved_backup_path,
        "warnings": warnings,
    })


@bp.route("/api/errors", methods=["GET"])
@_require_user
def api_errors_list(auth_user: str | None, auth_is_admin: bool):
    user_arg = request.args.get("user") or (None if auth_is_admin else auth_user)
    errors = _err_store().list_errors(user=user_arg)
    return jsonify({"ok": True, "errors": errors})


@bp.route("/api/errors/retry", methods=["POST"])
@_require_user
def api_errors_retry(auth_user: str | None, auth_is_admin: bool):
    body = request.get_json(silent=True) or {}
    user_arg = body.get("user") or (None if auth_is_admin else auth_user)
    error_ids = body.get("error_ids")
    retried = _err_store().retry_errors(user=user_arg, error_ids=error_ids)
    return jsonify({"ok": True, "retried": retried})


@bp.route("/api/alerts/stale", methods=["GET"])
@_require_user
def api_alerts_stale(auth_user: str | None, auth_is_admin: bool):
    from .app import _compute_stale_alerts
    return jsonify({"ok": True, "alerts": _compute_stale_alerts(_cfg())})


# ---------------------------------------------------------------------------
# Slice 4: Previews, Admin Drives, Settings, User Create & Backup Jobs
# ---------------------------------------------------------------------------
@bp.route("/api/preview/thumb", methods=["GET"])
@_require_user
def api_preview_thumb(auth_user: str | None, auth_is_admin: bool):
    cfg = _cfg()
    try:
        user = canonical_username(request.args.get("user") or auth_user or "")
        year = int(request.args.get("year", "0"))
        filename = sanitize_filename(request.args.get("file", ""))
    except (ValueError, PathTraversalError) as exc:
        return _err(400, "BAD_REQUEST", str(exc))

    if not cfg.get_preview_root().is_dir():
        return _err(404, "PREVIEW_UNAVAILABLE", "Preview drive is not mounted.")

    thumb_path = get_thumb_path(cfg, user, year, filename)
    if not thumb_path.is_file():
        return _err(404, "PREVIEW_NOT_FOUND", "Thumbnail has not been generated yet.")

    resp = send_file(thumb_path, mimetype="image/jpeg")
    if request.args.get("v"):
        resp.headers["X-Safe-Immutable-Preview"] = "1"
    return resp


@bp.route("/api/preview/clip", methods=["GET"])
@_require_user
def api_preview_clip(auth_user: str | None, auth_is_admin: bool):
    cfg = _cfg()
    try:
        user = canonical_username(request.args.get("user") or auth_user or "")
        year = int(request.args.get("year", "0"))
        filename = sanitize_filename(request.args.get("file", ""))
    except (ValueError, PathTraversalError) as exc:
        return _err(400, "BAD_REQUEST", str(exc))

    if not cfg.get_preview_root().is_dir():
        return _err(404, "PREVIEW_UNAVAILABLE", "Preview drive is not mounted.")

    clip_path = get_clip_path(cfg, user, year, filename)
    if not clip_path.is_file():
        return _err(404, "PREVIEW_NOT_FOUND", "Preview clip has not been generated yet.")

    resp = send_file(clip_path, mimetype="video/mp4")
    if request.args.get("v"):
        resp.headers["X-Safe-Immutable-Preview"] = "1"
    return resp


@bp.route("/api/preview/generate", methods=["POST"])
@_require_user
def api_preview_generate(auth_user: str | None, auth_is_admin: bool):
    cfg = _cfg()
    if not cfg.get_preview_root().is_dir():
        return jsonify({"ok": True, "generated": 0, "preview_drive_mounted": False})

    body = request.get_json(silent=True) or {}
    user_arg = body.get("user") or auth_user
    year_arg = body.get("year")
    if not user_arg or not year_arg:
        return _err(400, "BAD_REQUEST", "user and year are required.")
    user = canonical_username(user_arg)
    year = int(year_arg)
    base_rel = cfg.get_timeline_path(user)
    if not base_rel:
        return _err(400, "TIMELINE_NOT_ENABLED", "No timeline directory configured.")

    year_dir = resolve_safe_path(cfg.get_primary_root(), f"{base_rel.strip('/')}/{year}")
    generated = 0
    if year_dir.is_dir():
        for entry in os.scandir(year_dir):
            if not entry.is_file() or entry.name.startswith("index.sqlite") or entry.name.startswith("."):
                continue
            if generate_preview_for_file(cfg, user, year, entry.name, Path(entry.path)):
                generated += 1
    return jsonify({"ok": True, "generated": generated, "preview_drive_mounted": True})


@bp.route("/api/drives", methods=["GET"])
@_require_admin
def api_drives_list():
    return jsonify({"ok": True, "drives": list_drives(_cfg())})


@bp.route("/api/drives/role", methods=["POST"])
@_require_admin
def api_drives_role():
    body = request.get_json(silent=True) or {}
    try:
        res = assign_drive_role(_cfg(), str(body.get("uuid", "")).strip(), str(body.get("role", "")).strip())
        return jsonify({"ok": True, **res})
    except ValueError as exc:
        return _err(400, "INVALID_ROLE", str(exc))


@bp.route("/api/drives/mount", methods=["POST"])
@_require_admin
def api_drives_mount():
    body = request.get_json(silent=True) or {}
    ok, status, payload = mount_drive(_cfg(), str(body.get("uuid", "")).strip(), str(body.get("role", "")).strip())
    if not ok:
        return _err(status, payload["error_code"], payload["message"])
    return jsonify({"ok": True, **payload})


@bp.route("/api/drives/unmount", methods=["POST"])
@_require_admin
def api_drives_unmount():
    body = request.get_json(silent=True) or {}
    ok, status, payload = unmount_drive(_cfg(), str(body.get("role", "")).strip())
    if not ok:
        return _err(status, payload["error_code"], payload["message"])
    return jsonify({"ok": True, **payload})


@bp.route("/api/settings", methods=["GET"])
@_require_admin
def api_settings_get():
    data = _cfg().data
    return jsonify({
        "ok": True,
        "low_space_cutoff_bytes": data["storage"]["low_space_cutoff_bytes"],
        "rsync_schedule": data["jobs"]["rsync_schedule"],
        "rclone_remote": data["jobs"]["rclone_remote"],
        "rclone_schedule": data["jobs"]["rclone_schedule"],
        "scrub_schedule": data["jobs"]["scrub_schedule"],
        "stale_backup_days": data["alerts"]["stale_backup_days"],
        "timeline_directories": data["timeline_directories"],
        "drive_roles": data["storage"]["drive_roles"],
    })


@bp.route("/api/settings", methods=["PUT"])
@_require_admin
def api_settings_put():
    body = request.get_json(silent=True) or {}
    def _mutate(d: dict[str, Any]) -> None:
        if "low_space_cutoff_bytes" in body:
            d["storage"]["low_space_cutoff_bytes"] = int(body["low_space_cutoff_bytes"])
        if "rsync_schedule" in body:
            d["jobs"]["rsync_schedule"] = str(body["rsync_schedule"])
        if "rclone_remote" in body:
            d["jobs"]["rclone_remote"] = str(body["rclone_remote"])
        if "rclone_schedule" in body:
            d["jobs"]["rclone_schedule"] = str(body["rclone_schedule"])
        if "scrub_schedule" in body:
            d["jobs"]["scrub_schedule"] = str(body["scrub_schedule"])
        if "stale_backup_days" in body:
            d["alerts"]["stale_backup_days"] = int(body["stale_backup_days"])
        if isinstance(body.get("timeline_directories"), dict):
            # Enforce at most one timeline-enabled directory per user
            clean_map: dict[str, str] = {}
            for uname, path_val in body["timeline_directories"].items():
                if not isinstance(path_val, str):
                    raise ValueError("Each user may have at most one timeline-enabled directory path string.")
                clean_map[canonical_username(uname)] = "/" + path_val.strip("/")
            d["timeline_directories"] = clean_map
    try:
        updated = _cfg().update(_mutate)
    except (ValueError, TypeError) as exc:
        return _err(400, "BAD_REQUEST", str(exc))
    return jsonify({"ok": True, "timeline_directories": updated["timeline_directories"]})


@bp.route("/api/users/create", methods=["POST"])
@_require_admin
def api_users_create():
    """Provision directory + Flask PIN only (NO sudo helper for Samba)."""
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    try:
        username = canonical_username(body.get("username", ""))
    except ValueError as exc:
        return _err(400, "INVALID_USER", str(exc))
    display_name = str(body.get("display_name") or username.title()).strip()
    pin = str(body.get("pin", "")).strip()
    if len(pin) < 4:
        return _err(400, "INVALID_PIN", "PIN must be at least 4 characters.")

    if username in cfg.data.get("auth", {}).get("users", {}):
        return _err(409, "USER_EXISTS", f"User '{username}' already exists.")

    primary = cfg.get_primary_root()
    user_root = resolve_safe_path(primary, username)
    (user_root / "Photos" / "Phone").mkdir(parents=True, exist_ok=True)
    (user_root / "Documents").mkdir(parents=True, exist_ok=True)
    (user_root / "Archives").mkdir(parents=True, exist_ok=True)

    def _add(d: dict[str, Any]) -> None:
        d.setdefault("auth", {}).setdefault("users", {})[username] = {
            "display_name": display_name,
            "pin_hash": hash_pin(pin),
            "tokens": [],
        }
        d.setdefault("timeline_directories", {}).setdefault(username, f"/{username}/Photos/Phone")
    cfg.update(_add)

    return make_response(jsonify({
        "ok": True,
        "user": username,
        "display_name": display_name,
        "directory_root": str(user_root),
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "smb_notice": f"Run 'sudo smbpasswd -a {username}' via SSH to enable Samba access.",
    }), 201)


def _run_job_script(cfg: ConfigStore, script_name: str, job_prefix: str) -> tuple[bool, int, dict[str, Any]]:
    script = Path(__file__).resolve().parent.parent / "scripts" / script_name
    if not script.is_file():
        return False, 503, {"error_code": "SCRIPT_MISSING", "message": f"Job script '{script_name}' not found."}
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    job_id = f"{job_prefix}_{ts}"
    cmd = [sys.executable, str(script)] if script.suffix == ".py" else ["bash", str(script)]
    env = os.environ.copy()
    env["SAFE_CONFIG_PATH"] = str(cfg.path)
    env["SAFE_PRIMARY_MOUNT"] = str(cfg.get_primary_root())
    env["SAFE_SECONDARY_MOUNT"] = str(cfg.get_secondary_root())
    env["SAFE_LOCK_FILE"] = str(cfg.data["jobs"]["lock_file"])
    env["SAFE_RCLONE_REMOTE"] = str(cfg.data["jobs"].get("rclone_remote", ""))
    subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True, 200, {"job_id": job_id, "status": "started"}


@bp.route("/api/jobs/rsync", methods=["POST"])
@_require_admin
def api_job_rsync():
    cfg = _cfg()
    sentinel_ok = has_primary_sentinel(cfg.get_primary_root(), cfg.data["storage"].get("primary_sentinel", ".safe_primary_ok"))
    if not sentinel_ok:
        return _err(409, "PRIMARY_SENTINEL_MISSING", "Primary sentinel .safe_primary_ok is missing; aborting rsync.")
    ok, status, payload = _run_job_script(cfg, "rsync_job.sh", "rsync")
    if not ok:
        return _err(status, payload["error_code"], payload["message"])
    payload["primary_sentinel_verified"] = True
    return jsonify({"ok": True, **payload})


@bp.route("/api/jobs/scrub", methods=["POST"])
@_require_admin
def api_job_scrub():
    ok, status, payload = _run_job_script(_cfg(), "scrub_job.py", "scrub")
    if not ok:
        return _err(status, payload["error_code"], payload["message"])
    return jsonify({"ok": True, **payload})


@bp.route("/api/jobs/rclone", methods=["POST"])
@_require_admin
def api_job_rclone():
    ok, status, payload = _run_job_script(_cfg(), "rclone_job.sh", "rclone")
    if not ok:
        return _err(status, payload["error_code"], payload["message"])
    return jsonify({"ok": True, **payload})
