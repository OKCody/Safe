"""Safe File Archive Backend — Flask Application (Slice 1 Core).

Provides structured JSON error envelopes, strict no-store/no-cache headers on
dynamic routes (with immutable cache carve-out for hash-versioned previews),
and canonical lowercase username paths throughout.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from flask import Flask, Response, jsonify, make_response, request
from werkzeug.exceptions import HTTPException

from .auth import is_valid_admin, resolve_user_from_request, verify_credentials
from .config import ConfigStore, canonical_username
from .db import (
    ErrorLogStore,
    check_candidate,
    export_year_csv,
    get_file_by_filename,
    get_year_stats,
    list_year_files,
    toggle_favorite,
    update_file_status,
    upsert_file_record,
)
from .metadata import (
    detect_favorite_from_tags,
    ensure_monotonic_filename,
    extract_creation_ts_and_favorite,
    infer_media_component,
    is_monotonic_filename,
    parse_timestamp_utc,
)
from .storage import (
    ChecksumMismatchError,
    InsufficientStorageError,
    PathTraversalError,
    atomic_move,
    check_free_bytes,
    has_primary_sentinel,
    resolve_safe_path,
    sanitize_filename,
    stream_write_and_hash,
)

logger = logging.getLogger("safe_server")
YEAR_DIR_RE = re.compile(r"^\d{4}$")


def error_response(status: int, error_code: str, message: str, details: dict[str, Any] | None = None):
    payload = {
        "ok": False,
        "error_code": error_code,
        "message": message,
        "details": details or {},
    }
    resp = make_response(jsonify(payload), status)
    return _apply_no_cache(resp)


def _apply_no_cache(resp: Response) -> Response:
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


def _parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    return str(val or "").strip().lower() in ("1", "true", "yes", "on")


def _timeline_year_dir(cfg: ConfigStore, username: str, year: int) -> Path:
    user = canonical_username(username)
    base_rel = cfg.get_timeline_path(user)
    if not base_rel:
        raise ValueError(f"No timeline directory configured for user '{user}'.")
    return resolve_safe_path(cfg.get_primary_root(), f"{base_rel.strip('/')}/{int(year)}")


def _trash_year_dir(cfg: ConfigStore, username: str, year: int) -> Path:
    user = canonical_username(username)
    base_rel = cfg.get_timeline_path(user)
    if not base_rel:
        raise ValueError(f"No timeline directory configured for user '{user}'.")
    return resolve_safe_path(cfg.get_primary_root(), f"{base_rel.strip('/')}/_trash/{int(year)}")


def _detect_reconcile_status(cfg: ConfigStore) -> tuple[bool, list[str], list[dict[str, Any]]]:
    """Lightweight os.scandir() check comparing (file_count, total_bytes) vs index.sqlite."""
    reasons: list[str] = []
    targets: list[dict[str, Any]] = []
    data = cfg.data
    if data.get("state", {}).get("drive_remounted"):
        reasons.append("drive_remounted")

    primary = cfg.get_primary_root()
    timeline_dirs: dict[str, str] = data.get("timeline_directories", {})
    for uname, base_rel in timeline_dirs.items():
        if not base_rel:
            continue
        try:
            base_dir = resolve_safe_path(primary, base_rel.strip("/"))
        except PathTraversalError:
            continue
        if not base_dir.is_dir():
            continue
        for entry in os.scandir(base_dir):
            if not entry.is_dir() or not YEAR_DIR_RE.match(entry.name):
                continue
            year_dir = Path(entry.path)
            year = int(entry.name)
            disk_count = 0
            disk_bytes = 0
            for fentry in os.scandir(year_dir):
                if not fentry.is_file():
                    continue
                if fentry.name.startswith("index.sqlite") or fentry.name.startswith(".") or fentry.name == "index.csv":
                    continue
                try:
                    st = fentry.stat(follow_symlinks=False)
                except OSError:
                    continue
                disk_count += 1
                disk_bytes += st.st_size
            db_count, db_bytes = get_year_stats(year_dir)
            if db_count == -1:
                if "corrupt_index" not in reasons:
                    reasons.append("corrupt_index")
                targets.append({"user": uname, "year": year})
            elif disk_count != db_count or disk_bytes != db_bytes:
                if "file_count_mismatch" not in reasons and disk_count != db_count:
                    reasons.append("file_count_mismatch")
                if "size_mismatch" not in reasons and disk_bytes != db_bytes:
                    reasons.append("size_mismatch")
                targets.append({"user": uname, "year": year})

    recommended = bool(reasons or targets)
    return recommended, reasons, targets


def _compute_stale_alerts(cfg: ConfigStore) -> list[dict[str, Any]]:
    alerts: list[dict[str, Any]] = []
    data = cfg.data
    threshold_days = int(data.get("alerts", {}).get("stale_backup_days", 5))
    last_uploads: dict[str, str] = data.get("state", {}).get("last_verified_upload", {})
    now = datetime.now(timezone.utc)
    for uname in data.get("auth", {}).get("users", {}).keys():
        ts_str = last_uploads.get(uname)
        if not ts_str:
            continue
        dt = parse_timestamp_utc(ts_str)
        if dt is None:
            continue
        days_since = (now - dt).total_seconds() / 86400.0
        if days_since >= threshold_days:
            alerts.append({
                "user": uname,
                "last_verified_upload": ts_str,
                "days_since": round(days_since, 1),
                "threshold_days": threshold_days,
            })
    return alerts


def create_app(config_path: str | Path | None = None) -> Flask:
    repo_root = Path(__file__).resolve().parent.parent
    app = Flask(
        __name__,
        template_folder=str(repo_root / "templates"),
        static_folder=str(repo_root / "static"),
    )

    cfg = ConfigStore(config_path)
    app.config["SAFE_CONFIG"] = cfg
    app.config["MAX_CONTENT_LENGTH"] = int(cfg.data["server"]["max_content_length_bytes"])

    # Store error log in config parent so it remains readable even if Primary unmounts
    errors_db_path = cfg.path.parent / "safe_errors.sqlite"
    error_store = ErrorLogStore(errors_db_path)
    app.config["SAFE_ERROR_STORE"] = error_store

    # ------------------------------------------------------------------
    # Cache Headers & Global Error Handler
    # ------------------------------------------------------------------
    @app.after_request
    def _set_default_headers(resp: Response) -> Response:
        # Carve-out: immutable cache headers for hash-versioned preview responses
        if resp.headers.get("X-Safe-Immutable-Preview") == "1":
            resp.headers.pop("X-Safe-Immutable-Preview", None)
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            return resp
        if request.path.startswith("/static/"):
            return resp
        if request.path.startswith("/api/") or resp.content_type.startswith("text/html"):
            return _apply_no_cache(resp)
        return resp

    @app.errorhandler(HTTPException)
    def _handle_http_exc(exc: HTTPException):
        if request.path.startswith("/api/"):
            code_map = {
                400: "BAD_REQUEST",
                401: "UNAUTHORIZED",
                403: "FORBIDDEN",
                404: "NOT_FOUND",
                405: "METHOD_NOT_ALLOWED",
                409: "CONFLICT",
                413: "PAYLOAD_TOO_LARGE",
                422: "UNPROCESSABLE_ENTITY",
                503: "SERVICE_UNAVAILABLE",
                507: "INSUFFICIENT_STORAGE",
            }
            return error_response(
                exc.code or 500,
                code_map.get(exc.code or 500, "HTTP_ERROR"),
                exc.description or exc.name,
            )
        return exc

    @app.errorhandler(Exception)
    def _handle_unexpected(exc: Exception):
        logger.exception("Unhandled error on %s %s", request.method, request.path)
        try:
            error_store.log_error(
                f"Unhandled exception on {request.method} {request.path}: {type(exc).__name__}",
                error_code="INTERNAL_ERROR",
            )
        except Exception:
            pass
        if request.path.startswith("/api/"):
            return error_response(500, "INTERNAL_ERROR", "An unexpected internal server error occurred.")
        return make_response("Internal Server Error", 500)

    # ------------------------------------------------------------------
    # Auth Decorators
    # ------------------------------------------------------------------
    def require_user(fn: Callable):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = resolve_user_from_request(request, cfg)
            if not user and is_valid_admin(request, cfg):
                # Admin can act on user maintenance routes
                return fn(*args, auth_user=None, auth_is_admin=True, **kwargs)
            if not user:
                return error_response(401, "UNAUTHORIZED", "Valid X-Safe-Token required.")
            return fn(*args, auth_user=user, auth_is_admin=False, **kwargs)
        return wrapper

    def require_admin(fn: Callable):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not is_valid_admin(request, cfg):
                return error_response(403, "FORBIDDEN", "Valid X-Safe-Admin-Token required.")
            return fn(*args, **kwargs)
        return wrapper

    # ------------------------------------------------------------------
    # 1. Health, Status & Auth
    # ------------------------------------------------------------------
    @app.route("/api/health", methods=["GET"])
    def api_health():
        primary = cfg.get_primary_root()
        secondary = cfg.get_secondary_root()
        preview = cfg.get_preview_root()
        offsite = cfg.get_offsite_root()

        primary_mounted = primary.is_dir()
        secondary_mounted = secondary.is_dir()
        preview_mounted = preview.is_dir()
        offsite_mounted = offsite.is_dir()

        free_bytes = check_free_bytes(primary) if primary_mounted else 0
        cutoff = int(cfg.data["storage"]["low_space_cutoff_bytes"])
        # Optional/ephemeral Preview drive: unmounted Preview NEVER blocks uploads
        accepting_uploads = bool(primary_mounted and free_bytes >= cutoff)

        return jsonify({
            "ok": True,
            "status": "ready" if accepting_uploads else "degraded",
            "drives": {
                "primary": {"mounted": primary_mounted, "role": "Primary", "free_bytes": free_bytes},
                "secondary": {"mounted": secondary_mounted, "role": "Secondary"},
                "preview": {"mounted": preview_mounted, "role": "Preview"},
                "offsite": {"mounted": offsite_mounted, "role": "Offsite"},
            },
            "primary_free_bytes": free_bytes,
            "low_space_cutoff_bytes": cutoff,
            "accepting_uploads": accepting_uploads,
        })

    @app.route("/api/archive/status", methods=["GET"])
    @require_user
    def api_archive_status(auth_user: str | None, auth_is_admin: bool):
        primary = cfg.get_primary_root()
        total_files = 0
        total_bytes = 0
        if primary.is_dir():
            for uname, base_rel in cfg.data.get("timeline_directories", {}).items():
                try:
                    base_dir = resolve_safe_path(primary, base_rel.strip("/"))
                except PathTraversalError:
                    continue
                if not base_dir.is_dir():
                    continue
                for entry in os.scandir(base_dir):
                    if entry.is_dir() and YEAR_DIR_RE.match(entry.name):
                        cnt, bts = get_year_stats(Path(entry.path))
                        if cnt > 0:
                            total_files += cnt
                            total_bytes += bts

        rec_needed, rec_reasons, rec_targets = _detect_reconcile_status(cfg)
        state = cfg.data.get("state", {})
        return jsonify({
            "ok": True,
            "total_files": total_files,
            "total_bytes": total_bytes,
            "last_verified_upload": state.get("last_verified_upload", {}),
            "last_rsync_ts": state.get("last_rsync_ts"),
            "last_rclone_ts": state.get("last_rclone_ts"),
            "last_scrub_ts": state.get("last_scrub_ts"),
            "stale_backup_alerts": _compute_stale_alerts(cfg),
            "reconcile_recommended": rec_needed,
            "reconcile_reasons": rec_reasons,
            "reconcile_targets": rec_targets,
        })

    @app.route("/api/auth/verify", methods=["POST"])
    def api_auth_verify():
        body = request.get_json(silent=True) or {}
        scope = str(body.get("scope", "user")).strip().lower()
        pin = str(body.get("pin", "")).strip()
        username = body.get("user") or body.get("username")
        ok, resolved_scope, token = verify_credentials(cfg, scope, pin, username)
        if not ok or not token:
            return error_response(401, "INVALID_CREDENTIALS", "Invalid PIN or username.")
        resp = make_response(jsonify({
            "ok": True,
            "authenticated": True,
            "scope": resolved_scope,
            "user": canonical_username(username) if (resolved_scope == "user" and username) else None,
            "token": token,
        }), 200)
        cookie_name = "safe_admin_token" if resolved_scope == "admin" else "safe_user_token"
        resp.set_cookie(cookie_name, token, httponly=True, samesite="Lax")
        return resp

    @app.route("/api/auth/logout", methods=["POST"])
    def api_auth_logout():
        resp = make_response(jsonify({"ok": True, "logged_out": True}), 200)
        resp.delete_cookie("safe_user_token")
        resp.delete_cookie("safe_admin_token")
        return resp

    @app.route("/api/users", methods=["GET"])
    def api_users():
        users_cfg = cfg.data.get("auth", {}).get("users", {})
        last_uploads = cfg.data.get("state", {}).get("last_verified_upload", {})
        timeline_dirs = cfg.data.get("timeline_directories", {})
        users_out = []
        for uname, info in sorted(users_cfg.items()):
            if not isinstance(info, dict):
                continue
            users_out.append({
                "username": uname,
                "display_name": info.get("display_name", uname.title()),
                "timeline_path": timeline_dirs.get(uname),
                "last_verified_upload": last_uploads.get(uname),
            })
        return jsonify({"ok": True, "users": users_out})

    # ------------------------------------------------------------------
    # 2. Core Safe Backup Routes (Check & Single-Pass Streaming Upload)
    # ------------------------------------------------------------------
    @app.route("/api/check", methods=["POST"])
    @require_user
    def api_check(auth_user: str | None, auth_is_admin: bool):
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return error_response(400, "BAD_REQUEST", "Expected JSON object body.")

        is_batch = isinstance(body.get("items"), list)
        raw_items = body["items"] if is_batch else [body]
        if len(raw_items) > 500:
            return error_response(400, "BATCH_TOO_LARGE", "Maximum 500 items per /api/check batch.")

        default_user = body.get("user") or auth_user or ""
        default_base = body.get("base_path") or ""
        default_year = body.get("year")

        results: list[dict[str, Any]] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                return error_response(400, "BAD_REQUEST", "Each check item must be a JSON object.")
            try:
                user = canonical_username(raw.get("user") or default_user)
            except ValueError as exc:
                return error_response(400, "INVALID_USER", str(exc))
            base_path = raw.get("base_path") or default_base
            if not cfg.is_timeline_enabled(user, base_path):
                return error_response(
                    400,
                    "TIMELINE_NOT_ENABLED",
                    f"Directory '{base_path}' is not timeline-enabled for user '{user}'.",
                    {"user": user, "base_path": base_path},
                )
            year_val = raw.get("year") or default_year
            try:
                year = int(year_val)
            except (TypeError, ValueError):
                return error_response(400, "INVALID_YEAR", "Valid integer year is required.")
            year_dir = _timeline_year_dir(cfg, user, year)
            results.append(check_candidate(year_dir, raw))

        if is_batch:
            return jsonify({"ok": True, "results": results, "items": results})
        single = results[0] if results else {"status": "missing"}
        return jsonify({"ok": True, **single})

    @app.route("/api/upload", methods=["POST"])
    @require_user
    def api_upload(auth_user: str | None, auth_is_admin: bool):
        if "file" not in request.files:
            return error_response(400, "MISSING_FILE", "Multipart form field 'file' is required.")
        file_obj = request.files["file"]
        form = request.form

        try:
            user = canonical_username(form.get("user") or auth_user or "")
        except ValueError as exc:
            return error_response(400, "INVALID_USER", str(exc))

        base_path = form.get("base_path", "")
        if not cfg.is_timeline_enabled(user, base_path):
            return error_response(
                400,
                "TIMELINE_NOT_ENABLED",
                f"Directory '{base_path}' is not timeline-enabled for user '{user}'.",
                {"user": user, "base_path": base_path},
            )

        raw_filename = form.get("filename") or file_obj.filename or ""
        try:
            safe_name = sanitize_filename(raw_filename)
        except PathTraversalError as exc:
            return error_response(400, "INVALID_PATH", str(exc))

        creation_ts_raw = form.get("creation_ts_utc")
        creation_dt = parse_timestamp_utc(creation_ts_raw)
        final_name = safe_name if is_monotonic_filename(safe_name) else ensure_monotonic_filename(safe_name, creation_dt)

        year_str = form.get("year")
        if year_str:
            try:
                year = int(year_str)
            except ValueError:
                return error_response(400, "INVALID_YEAR", "Invalid year parameter.")
        else:
            year = (creation_dt or datetime.now(timezone.utc)).year

        declared_sha = (form.get("sha256") or "").strip().lower()
        if not declared_sha or len(declared_sha) != 64:
            return error_response(400, "INVALID_SHA256", "A 64-character hex sha256 digest is required.")

        replace_existing = _parse_bool(form.get("replace_existing", False))
        client_fav = _parse_bool(form.get("is_favorite", False))
        local_id = form.get("local_identifier") or None
        media_comp = form.get("media_component") or infer_media_component(final_name)
        mod_date = form.get("modification_date") or creation_ts_raw
        orig_name = form.get("original_filename") or safe_name

        primary = cfg.get_primary_root()
        if not primary.is_dir():
            return error_response(503, "PRIMARY_UNMOUNTED", "Primary storage drive is not mounted.")

        year_dir = _timeline_year_dir(cfg, user, year)
        dest_path = resolve_safe_path(year_dir, final_name)
        cutoff = int(cfg.data["storage"]["low_space_cutoff_bytes"])
        staging_dirname = cfg.data["storage"].get("staging_dirname", ".safe_staging")

        try:
            actual_sha, size_bytes = stream_write_and_hash(
                file_obj.stream,
                dest_path,
                primary,
                expected_sha256=declared_sha,
                low_space_cutoff_bytes=cutoff,
                staging_dirname=staging_dirname,
            )
        except InsufficientStorageError as exc:
            error_store.log_error(str(exc), user=user, year=year, filename=final_name, error_code="INSUFFICIENT_STORAGE")
            return error_response(507, "INSUFFICIENT_STORAGE", str(exc))
        except ChecksumMismatchError as exc:
            error_store.log_error(
                f"SHA-256 mismatch on upload (expected {exc.expected[:12]}..., got {exc.actual[:12]}...)",
                user=user,
                year=year,
                filename=final_name,
                error_code="CHECKSUM_MISMATCH",
            )
            return error_response(
                422,
                "CHECKSUM_MISMATCH",
                "Calculated SHA-256 digest did not match client declaration.",
                {"expected": exc.expected, "actual": exc.actual},
            )

        meta = extract_creation_ts_and_favorite(dest_path, final_name, creation_ts_raw)
        is_fav = bool(client_fav or meta.get("is_favorite"))
        rel_stored = f"/{base_path.strip('/')}/{year}/{final_name}"
        stat = dest_path.stat()

        overwritten = False
        if replace_existing:
            overwritten = True
        upsert_file_record(
            year_dir,
            {
                "relative_path": rel_stored,
                "filename": final_name,
                "original_filename": orig_name,
                "sha256": actual_sha,
                "size_bytes": size_bytes,
                "creation_ts_utc": meta.get("creation_ts_utc") or creation_ts_raw,
                "modification_date": mod_date,
                "local_identifier": local_id,
                "media_component": media_comp,
                "is_favorite": is_fav,
                "status": "verified",
                "star_rating": meta.get("star_rating", 0),
                "mtime": stat.st_mtime,
            },
            overwrite_composite=replace_existing,
        )

        # Record last verified upload timestamp for stale-backup monitoring
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        cfg.update(lambda d: d.setdefault("state", {}).setdefault("last_verified_upload", {}).__setitem__(user, now_iso))

        # Queue preview generation asynchronously only if Preview drive is mounted
        preview_queued = False
        preview_hook = app.config.get("SAFE_PREVIEW_ENQUEUE")
        if preview_hook and cfg.get_preview_root().is_dir():
            try:
                preview_queued = bool(preview_hook(user, year, final_name, dest_path))
            except Exception:
                preview_queued = False

        return make_response(jsonify({
            "ok": True,
            "stored_path": rel_stored,
            "filename": final_name,
            "sha256": actual_sha,
            "size_bytes": size_bytes,
            "overwritten": overwritten,
            "is_favorite": is_fav,
            "preview_queued": preview_queued,
        }), 201)

    # ------------------------------------------------------------------
    # 3. Favorites, Trash & Stdlib CSV Export
    # ------------------------------------------------------------------
    @app.route("/api/favorites", methods=["GET"])
    @require_user
    def api_favorites(auth_user: str | None, auth_is_admin: bool):
        user_arg = request.args.get("user") or auth_user
        if not user_arg:
            return error_response(400, "INVALID_USER", "user query parameter is required.")
        try:
            user = canonical_username(user_arg)
        except ValueError as exc:
            return error_response(400, "INVALID_USER", str(exc))

        year_arg = request.args.get("year")
        items: list[dict[str, Any]] = []
        base_rel = cfg.get_timeline_path(user)
        if base_rel:
            base_dir = resolve_safe_path(cfg.get_primary_root(), base_rel.strip("/"))
            if year_arg:
                items = list_year_files(base_dir / str(int(year_arg)), status="verified", favorites_only=True)
            elif base_dir.is_dir():
                for entry in sorted(os.scandir(base_dir), key=lambda e: e.name, reverse=True):
                    if entry.is_dir() and YEAR_DIR_RE.match(entry.name):
                        items.extend(list_year_files(Path(entry.path), status="verified", favorites_only=True))
        return jsonify({"ok": True, "user": user, "items": items, "favorites": items})

    @app.route("/api/favorites/toggle", methods=["POST"])
    @require_user
    def api_favorites_toggle(auth_user: str | None, auth_is_admin: bool):
        body = request.get_json(silent=True) or {}
        try:
            user = canonical_username(body.get("user") or auth_user or "")
            year = int(body["year"])
            filename = sanitize_filename(body["filename"])
        except (KeyError, ValueError, TypeError, PathTraversalError) as exc:
            return error_response(400, "BAD_REQUEST", f"Invalid favorites toggle request: {exc}")

        year_dir = _timeline_year_dir(cfg, user, year)
        updated = toggle_favorite(year_dir, filename)
        if not updated:
            return error_response(404, "NOT_FOUND", f"File '{filename}' not found in index.")
        return jsonify({
            "ok": True,
            "filename": filename,
            "is_favorite": bool(updated["is_favorite"]),
        })

    @app.route("/api/trash", methods=["GET"])
    @require_user
    def api_trash_list(auth_user: str | None, auth_is_admin: bool):
        user_arg = request.args.get("user") or auth_user
        if not user_arg:
            return error_response(400, "INVALID_USER", "user query parameter is required.")
        try:
            user = canonical_username(user_arg)
        except ValueError as exc:
            return error_response(400, "INVALID_USER", str(exc))

        year_arg = request.args.get("year")
        items: list[dict[str, Any]] = []
        base_rel = cfg.get_timeline_path(user)
        if base_rel:
            base_dir = resolve_safe_path(cfg.get_primary_root(), base_rel.strip("/"))
            if year_arg:
                items = list_year_files(base_dir / str(int(year_arg)), status="trashed")
            elif base_dir.is_dir():
                for entry in sorted(os.scandir(base_dir), key=lambda e: e.name, reverse=True):
                    if entry.is_dir() and YEAR_DIR_RE.match(entry.name):
                        for row in list_year_files(Path(entry.path), status="trashed"):
                            row["year"] = int(entry.name)
                            items.append(row)
        return jsonify({"ok": True, "user": user, "items": items})

    @app.route("/api/trash/move", methods=["POST"])
    @require_user
    def api_trash_move(auth_user: str | None, auth_is_admin: bool):
        body = request.get_json(silent=True) or {}
        try:
            user = canonical_username(body.get("user") or auth_user or "")
            year = int(body["year"])
            filename = sanitize_filename(body["filename"])
        except (KeyError, ValueError, TypeError, PathTraversalError) as exc:
            return error_response(400, "BAD_REQUEST", f"Invalid trash move request: {exc}")

        year_dir = _timeline_year_dir(cfg, user, year)
        trash_dir = _trash_year_dir(cfg, user, year)
        src = resolve_safe_path(year_dir, filename)
        dst = resolve_safe_path(trash_dir, filename)

        if not src.exists():
            return error_response(404, "NOT_FOUND", f"File '{filename}' not found on disk.")
        atomic_move(src, dst)
        base_rel = (cfg.get_timeline_path(user) or "").strip("/")
        trash_rel = f"/{base_rel}/_trash/{year}/{filename}"
        update_file_status(year_dir, filename, "trashed", relative_path=trash_rel)
        return jsonify({
            "ok": True,
            "filename": filename,
            "status": "trashed",
            "trash_path": trash_rel,
        })

    @app.route("/api/trash/restore", methods=["POST"])
    @require_user
    def api_trash_restore(auth_user: str | None, auth_is_admin: bool):
        body = request.get_json(silent=True) or {}
        try:
            user = canonical_username(body.get("user") or auth_user or "")
            year = int(body["year"])
            filename = sanitize_filename(body["filename"])
        except (KeyError, ValueError, TypeError, PathTraversalError) as exc:
            return error_response(400, "BAD_REQUEST", f"Invalid trash restore request: {exc}")

        year_dir = _timeline_year_dir(cfg, user, year)
        trash_dir = _trash_year_dir(cfg, user, year)
        src = resolve_safe_path(trash_dir, filename)
        dst = resolve_safe_path(year_dir, filename)

        if not src.exists():
            return error_response(404, "NOT_FOUND", f"Trashed file '{filename}' not found.")
        if dst.exists():
            return error_response(
                409,
                "RESTORE_COLLISION",
                f"Cannot restore '{filename}': a file with that name already exists in {year}.",
                {"filename": filename, "year": year},
            )
        atomic_move(src, dst)
        base_rel = (cfg.get_timeline_path(user) or "").strip("/")
        restored_rel = f"/{base_rel}/{year}/{filename}"
        update_file_status(year_dir, filename, "verified", relative_path=restored_rel)
        return jsonify({
            "ok": True,
            "filename": filename,
            "status": "verified",
            "restored_path": restored_rel,
        })

    @app.route("/api/index/export", methods=["GET"])
    @require_user
    def api_index_export(auth_user: str | None, auth_is_admin: bool):
        user_arg = request.args.get("user") or auth_user
        year_arg = request.args.get("year")
        if not user_arg or not year_arg:
            return error_response(400, "BAD_REQUEST", "user and year query parameters are required.")
        try:
            user = canonical_username(user_arg)
            year = int(year_arg)
        except (ValueError, TypeError) as exc:
            return error_response(400, "BAD_REQUEST", str(exc))

        year_dir = _timeline_year_dir(cfg, user, year)
        csv_text = export_year_csv(year_dir)
        resp = make_response(csv_text, 200)
        resp.headers["Content-Type"] = "text/csv; charset=utf-8"
        resp.headers["Content-Disposition"] = f'attachment; filename="safe_{user}_{year}_index.csv"'
        return resp

    # Register Slices 2-4 Blueprint & optional Preview async hook
    from .previews import enqueue_preview
    from .routes_extra import bp as extra_bp
    app.config["SAFE_PREVIEW_ENQUEUE"] = lambda user, year, fname, fpath: enqueue_preview(cfg, user, year, fname, fpath)
    app.register_blueprint(extra_bp)

    return app
