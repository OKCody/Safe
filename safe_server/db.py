"""Per-year SQLite index database for Safe File Archive Backend.

Follows exFAT safety rules (DB-2):
- PRAGMA journal_mode=DELETE (never WAL mode)
- Open -> write -> commit -> close per operation (no long-lived handles)
- Co-located at /<username>/<timeline_base>/<YYYY>/index.sqlite
- Stdlib csv module only (NO pandas)
"""

from __future__ import annotations

import csv
import io
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

INDEX_COLUMNS = [
    "relative_path",
    "filename",
    "original_filename",
    "sha256",
    "size_bytes",
    "creation_ts_utc",
    "modification_date",
    "local_identifier",
    "media_component",
    "is_favorite",
    "status",
    "star_rating",
    "mtime",
    "updated_at",
]

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    relative_path TEXT NOT NULL,
    filename TEXT NOT NULL,
    original_filename TEXT,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    creation_ts_utc TEXT,
    modification_date TEXT,
    local_identifier TEXT,
    media_component TEXT DEFAULT 'still',
    is_favorite INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'verified',
    star_rating INTEGER NOT NULL DEFAULT 0,
    mtime REAL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_files_filename ON files(filename);
CREATE INDEX IF NOT EXISTS idx_files_sha256 ON files(sha256);
CREATE INDEX IF NOT EXISTS idx_files_local_comp ON files(local_identifier, media_component);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
CREATE INDEX IF NOT EXISTS idx_files_favorite ON files(is_favorite);
"""

ERRORS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user TEXT,
    year INTEGER,
    filename TEXT,
    error_code TEXT,
    message TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    resolved INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_errors_user ON errors(user, resolved);
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=DELETE;")
    conn.execute("PRAGMA synchronous=FULL;")
    return conn


def init_year_db(year_dir: Path) -> Path:
    db_path = year_dir / "index.sqlite"
    conn = _connect(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()
    return db_path


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["is_favorite"] = bool(d.get("is_favorite", 0))
    return d


def upsert_file_record(year_dir: Path, record: dict[str, Any], *, overwrite_composite: bool = False) -> dict[str, Any]:
    """Insert or update a file record in the year's index.sqlite.

    When overwrite_composite=True and local_identifier + media_component match an
    existing row, updates that row in place (preserving is_favorite=1 unless
    explicitly cleared via toggle).
    """
    db_path = init_year_db(year_dir)
    now = _utc_now_iso()
    conn = _connect(db_path)
    try:
        local_id = record.get("local_identifier")
        media_comp = record.get("media_component") or "still"
        filename = record["filename"]
        incoming_fav = 1 if record.get("is_favorite") else 0

        existing = None
        if overwrite_composite and local_id:
            existing = conn.execute(
                "SELECT * FROM files WHERE local_identifier = ? AND media_component = ? LIMIT 1",
                (local_id, media_comp),
            ).fetchone()
        if existing is None:
            existing = conn.execute(
                "SELECT * FROM files WHERE filename = ? LIMIT 1",
                (filename,),
            ).fetchone()

        if existing is not None:
            # Never silently clear an existing is_favorite = 1 during ingest/reconcile
            final_fav = 1 if (existing["is_favorite"] == 1 or incoming_fav == 1) else 0
            final_star = record.get("star_rating")
            if final_star is None or final_star == 0:
                final_star = existing["star_rating"] or 0
            conn.execute(
                """
                UPDATE files SET
                    relative_path = ?,
                    filename = ?,
                    original_filename = ?,
                    sha256 = ?,
                    size_bytes = ?,
                    creation_ts_utc = COALESCE(?, creation_ts_utc),
                    modification_date = COALESCE(?, modification_date),
                    local_identifier = COALESCE(?, local_identifier),
                    media_component = ?,
                    is_favorite = ?,
                    status = ?,
                    star_rating = ?,
                    mtime = COALESCE(?, mtime),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    record["relative_path"],
                    filename,
                    record.get("original_filename") or existing["original_filename"] or filename,
                    record["sha256"].lower(),
                    int(record.get("size_bytes", 0)),
                    record.get("creation_ts_utc"),
                    record.get("modification_date"),
                    local_id,
                    media_comp,
                    final_fav,
                    record.get("status", "verified"),
                    int(final_star),
                    record.get("mtime"),
                    now,
                    existing["id"],
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM files WHERE id = ?", (existing["id"],)).fetchone()
            return _row_to_dict(row)

        conn.execute(
            """
            INSERT INTO files (
                relative_path, filename, original_filename, sha256, size_bytes,
                creation_ts_utc, modification_date, local_identifier, media_component,
                is_favorite, status, star_rating, mtime, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["relative_path"],
                filename,
                record.get("original_filename") or filename,
                record["sha256"].lower(),
                int(record.get("size_bytes", 0)),
                record.get("creation_ts_utc"),
                record.get("modification_date"),
                local_id,
                media_comp,
                incoming_fav,
                record.get("status", "verified"),
                int(record.get("star_rating") or 0),
                record.get("mtime"),
                now,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM files WHERE filename = ?", (filename,)).fetchone()
        return _row_to_dict(row)
    finally:
        conn.close()


def check_candidate(year_dir: Path, item: dict[str, Any]) -> dict[str, Any]:
    """Evaluate a single /api/check candidate item against year's index.sqlite."""
    db_path = year_dir / "index.sqlite"
    filename = item.get("filename", "")
    sha = (item.get("sha256") or "").strip().lower()
    local_id = item.get("local_identifier")
    media_comp = item.get("media_component") or "still"
    mod_date = item.get("modification_date") or ""

    result: dict[str, Any] = {
        "filename": filename,
        "local_identifier": local_id,
        "media_component": media_comp,
        "sha256": sha,
        "status": "missing",
    }

    if not db_path.exists():
        return result

    conn = _connect(db_path)
    try:
        # 1. Exact SHA-256 match (checks both trashed and verified)
        if sha:
            rows = conn.execute(
                "SELECT * FROM files WHERE sha256 = ? ORDER BY CASE status WHEN 'trashed' THEN 0 WHEN 'verified' THEN 1 ELSE 2 END LIMIT 5",
                (sha,),
            ).fetchall()
            for r in rows:
                if r["status"] == "trashed":
                    result["status"] = "trashed"
                    result["matched_filename"] = r["filename"]
                    return result
                if r["status"] == "verified":
                    result["status"] = "verified"
                    result["matched_filename"] = r["filename"]
                    return result

        # 2. Composite key (local_identifier, media_component) for edited Live Photos / assets
        if local_id:
            row = conn.execute(
                "SELECT * FROM files WHERE local_identifier = ? AND media_component = ? LIMIT 1",
                (local_id, media_comp),
            ).fetchone()
            if row is not None:
                if row["status"] == "trashed":
                    if sha and row["sha256"] == sha:
                        result["status"] = "trashed"
                        result["matched_filename"] = row["filename"]
                        return result
                elif row["status"] == "verified" and sha and row["sha256"] != sha:
                    existing_mod = row["modification_date"] or ""
                    if not existing_mod or (mod_date and mod_date >= existing_mod):
                        result["status"] = "overwrite_needed"
                        result["previous_sha256"] = row["sha256"]
                        result["matched_filename"] = row["filename"]
                        return result
                    result["status"] = "verified"
                    result["matched_filename"] = row["filename"]
                    return result
        return result
    finally:
        conn.close()


def list_year_files(year_dir: Path, *, status: str | None = None, favorites_only: bool = False) -> list[dict[str, Any]]:
    db_path = year_dir / "index.sqlite"
    if not db_path.exists():
        return []
    conn = _connect(db_path)
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if favorites_only:
            clauses.append("is_favorite = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM files {where} ORDER BY creation_ts_utc DESC, filename DESC",
            params,
        ).fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def get_file_by_filename(year_dir: Path, filename: str) -> dict[str, Any] | None:
    db_path = year_dir / "index.sqlite"
    if not db_path.exists():
        return None
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT * FROM files WHERE filename = ? LIMIT 1", (filename,)).fetchone()
        return _row_to_dict(row) if row else None
    finally:
        conn.close()


def toggle_favorite(year_dir: Path, filename: str) -> dict[str, Any] | None:
    db_path = year_dir / "index.sqlite"
    if not db_path.exists():
        return None
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT * FROM files WHERE filename = ? LIMIT 1", (filename,)).fetchone()
        if not row:
            return None
        new_val = 0 if row["is_favorite"] == 1 else 1
        conn.execute(
            "UPDATE files SET is_favorite = ?, updated_at = ? WHERE id = ?",
            (new_val, _utc_now_iso(), row["id"]),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM files WHERE id = ?", (row["id"],)).fetchone()
        return _row_to_dict(updated)
    finally:
        conn.close()


def update_file_status(
    year_dir: Path,
    filename: str,
    status: str,
    *,
    relative_path: str | None = None,
) -> dict[str, Any] | None:
    db_path = year_dir / "index.sqlite"
    if not db_path.exists():
        return None
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT * FROM files WHERE filename = ? LIMIT 1", (filename,)).fetchone()
        if not row:
            return None
        if relative_path is not None:
            conn.execute(
                "UPDATE files SET status = ?, relative_path = ?, updated_at = ? WHERE id = ?",
                (status, relative_path, _utc_now_iso(), row["id"]),
            )
        else:
            conn.execute(
                "UPDATE files SET status = ?, updated_at = ? WHERE id = ?",
                (status, _utc_now_iso(), row["id"]),
            )
        conn.commit()
        updated = conn.execute("SELECT * FROM files WHERE id = ?", (row["id"],)).fetchone()
        return _row_to_dict(updated)
    finally:
        conn.close()


def export_year_csv(year_dir: Path) -> str:
    """Export year's index.sqlite as CSV using Python stdlib csv (no pandas)."""
    rows = list_year_files(year_dir)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=INDEX_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        out = dict(r)
        out["is_favorite"] = 1 if r.get("is_favorite") else 0
        writer.writerow(out)
    return buf.getvalue()


def get_year_stats(year_dir: Path) -> tuple[int, int]:
    """Return (file_count, total_bytes) for verified files recorded in index.sqlite."""
    db_path = year_dir / "index.sqlite"
    if not db_path.exists():
        return 0, 0
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS bytes FROM files WHERE status = 'verified'"
        ).fetchone()
        return int(row["cnt"] or 0), int(row["bytes"] or 0)
    except sqlite3.DatabaseError:
        return -1, -1
    finally:
        conn.close()


def verify_db_readable(db_path: Path) -> bool:
    """Return True if index.sqlite passes a quick integrity check."""
    if not db_path.exists():
        return True
    try:
        conn = _connect(db_path)
        try:
            row = conn.execute("PRAGMA quick_check;").fetchone()
            return bool(row and str(row[0]).lower() == "ok")
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        return False


def preserve_corrupt_db(year_dir: Path) -> Path | None:
    """Rename an unreadable/corrupt index.sqlite to index.sqlite.corrupt.<timestamp>."""
    db_path = year_dir / "index.sqlite"
    if not db_path.exists():
        return None
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = year_dir / f"index.sqlite.corrupt.{ts}"
    os.replace(db_path, backup)
    return backup


def load_metadata_map_from_backup(secondary_year_dir: Path | None, csv_path: Path | None) -> dict[str, dict[str, Any]]:
    """Load SHA-256 -> {is_favorite, star_rating, local_identifier} from Secondary DB or index.csv."""
    meta: dict[str, dict[str, Any]] = {}
    if secondary_year_dir and (secondary_year_dir / "index.sqlite").exists():
        if verify_db_readable(secondary_year_dir / "index.sqlite"):
            for row in list_year_files(secondary_year_dir):
                sha = (row.get("sha256") or "").lower()
                if sha:
                    meta[sha] = {
                        "is_favorite": 1 if row.get("is_favorite") else 0,
                        "star_rating": int(row.get("star_rating") or 0),
                        "local_identifier": row.get("local_identifier"),
                    }
    if csv_path and csv_path.is_file():
        with open(csv_path, "r", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                sha = (row.get("sha256") or "").lower()
                if sha and sha not in meta:
                    meta[sha] = {
                        "is_favorite": 1 if str(row.get("is_favorite", "0")).lower() in ("1", "true", "yes") else 0,
                        "star_rating": int(row.get("star_rating") or 0),
                        "local_identifier": row.get("local_identifier") or None,
                    }
    return meta


# ---------------------------------------------------------------------------
# Lightweight persistent error log (server-level SQLite)
# ---------------------------------------------------------------------------
class ErrorLogStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._init()

    def _init(self) -> None:
        conn = _connect(self.db_path)
        try:
            conn.executescript(ERRORS_SCHEMA_SQL)
            conn.commit()
        finally:
            conn.close()

    def log_error(
        self,
        message: str,
        *,
        user: str | None = None,
        year: int | None = None,
        filename: str | None = None,
        error_code: str | None = None,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        conn = _connect(self.db_path)
        try:
            cur = conn.execute(
                """
                INSERT INTO errors (user, year, filename, error_code, message, retry_count, resolved, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)
                """,
                (user.lower() if user else None, year, filename, error_code, message, now, now),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM errors WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)
        finally:
            conn.close()

    def list_errors(self, *, user: str | None = None, include_resolved: bool = False) -> list[dict[str, Any]]:
        conn = _connect(self.db_path)
        try:
            clauses: list[str] = []
            params: list[Any] = []
            if user:
                clauses.append("user = ?")
                params.append(user.lower())
            if not include_resolved:
                clauses.append("resolved = 0")
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM errors {where} ORDER BY id DESC LIMIT 500",
                params,
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def retry_errors(self, *, user: str | None = None, error_ids: list[int] | None = None) -> int:
        now = _utc_now_iso()
        conn = _connect(self.db_path)
        try:
            if error_ids:
                placeholders = ",".join("?" for _ in error_ids)
                cur = conn.execute(
                    f"UPDATE errors SET retry_count = retry_count + 1, resolved = 1, updated_at = ? WHERE id IN ({placeholders})",
                    [now, *error_ids],
                )
            elif user:
                cur = conn.execute(
                    "UPDATE errors SET retry_count = retry_count + 1, resolved = 1, updated_at = ? WHERE user = ? AND resolved = 0",
                    (now, user.lower()),
                )
            else:
                cur = conn.execute(
                    "UPDATE errors SET retry_count = retry_count + 1, resolved = 1, updated_at = ? WHERE resolved = 0",
                    (now,),
                )
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()
