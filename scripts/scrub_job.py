#!/usr/bin/env python3
"""Safe File Archive — Concurrent SHA-256 bit-rot scrub & parity gate.

Compares Primary, Secondary (if mounted), and each year's index.sqlite under
the shared OS-level flock. Exits 0 on full parity, 2 on any mismatch/missing.
"""

from __future__ import annotations

import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from safe_server.config import ConfigStore
from safe_server.db import list_year_files
from safe_server.locks import HeavyJobBusyError, heavy_job_lock
from safe_server.storage import compute_file_sha256

YEAR_RE = re.compile(r"^\d{4}$")


def _verify_one(primary_path: Path, secondary_path: Path | None, expected_sha: str) -> str | None:
    if not primary_path.is_file():
        return f"Missing on Primary: {primary_path}"
    p_sha = compute_file_sha256(primary_path)
    if p_sha != expected_sha:
        return f"Primary bit-rot mismatch for {primary_path.name}: {p_sha} != {expected_sha}"
    if secondary_path is not None:
        if not secondary_path.is_file():
            return f"Missing on Secondary: {secondary_path}"
        s_sha = compute_file_sha256(secondary_path)
        if s_sha != expected_sha:
            return f"Secondary bit-rot mismatch for {secondary_path.name}: {s_sha} != {expected_sha}"
    return None


def main() -> int:
    cfg = ConfigStore(os.getenv("SAFE_CONFIG_PATH"))
    primary = cfg.get_primary_root()
    secondary = cfg.get_secondary_root()
    check_secondary = secondary.is_dir()
    lock_file = cfg.data["jobs"]["lock_file"]

    try:
        with heavy_job_lock(lock_file, blocking=False):
            tasks: list[tuple[Path, Path | None, str]] = []
            for uname, base_rel in cfg.data.get("timeline_directories", {}).items():
                base_dir = primary / base_rel.strip("/")
                if not base_dir.is_dir():
                    continue
                for entry in os.scandir(base_dir):
                    if not entry.is_dir() or not YEAR_RE.match(entry.name):
                        continue
                    year_dir = Path(entry.path)
                    for row in list_year_files(year_dir, status="verified"):
                        rel = row["relative_path"].lstrip("/")
                        p_file = primary / rel
                        s_file = (secondary / rel) if check_secondary else None
                        tasks.append((p_file, s_file, row["sha256"].lower()))

            errors: list[str] = []
            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [pool.submit(_verify_one, p, s, sha) for p, s, sha in tasks]
                for fut in as_completed(futs):
                    err = fut.result()
                    if err:
                        errors.append(err)

            if errors:
                for e in errors:
                    print(f"PARITY_ERROR: {e}", file=sys.stderr)
                return 2
            print(f"PARITY_OK: Verified {len(tasks)} files across Primary" + (" & Secondary." if check_secondary else "."))
            return 0
    except HeavyJobBusyError:
        print("INFO: Heavy-job lock busy; skipping scrub.", file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
