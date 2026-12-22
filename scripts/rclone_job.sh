#!/usr/bin/env bash
# Safe File Archive — Offsite rclone sync with SHA-256 parity gate & rclone check
# Supports cloud remotes (e.g., b2:safe-archive, gdrive:Safe) AND mounted physical Offsite drives.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PRIMARY="${SAFE_PRIMARY_MOUNT:-/mnt/safe_primary}"
OFFSITE_REMOTE="${SAFE_RCLONE_REMOTE:-}"
LOCK_FILE="${SAFE_LOCK_FILE:-/tmp/safe_heavy_job.lock}"

if [[ -z "${OFFSITE_REMOTE}" ]]; then
  echo "INFO: SAFE_RCLONE_REMOTE not configured; skipping offsite upload." >&2
  exit 0
fi

# 1. Run Primary == Secondary == index.sqlite SHA-256 parity gate first
if ! python3 "${SCRIPT_DIR}/scrub_job.py"; then
  echo "ERROR: SHA-256 parity gate failed — aborting rclone offsite upload!" >&2
  exit 2
fi

mkdir -p "$(dirname "${LOCK_FILE}")"
exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
  echo "INFO: Heavy-job lock busy; skipping rclone." >&2
  exit 0
fi

echo "Syncing ${PRIMARY} -> ${OFFSITE_REMOTE} via rclone..."
rclone copy "${PRIMARY}" "${OFFSITE_REMOTE}" \
  --exclude '.safe_staging/**' \
  --exclude '*.part' \
  --exclude 'index.sqlite.corrupt.*' \
  --transfers 2 \
  --checkers 4

echo "Verifying offsite integrity via rclone check..."
rclone check "${PRIMARY}" "${OFFSITE_REMOTE}" \
  --exclude '.safe_staging/**' \
  --exclude '*.part' \
  --exclude 'index.sqlite.corrupt.*'

echo "Safe rclone offsite sync and check complete at $(date -u +%Y-%m-%dT%H:%M:%SZ)."
