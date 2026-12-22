#!/usr/bin/env bash
# Safe File Archive — Daily Primary -> Secondary rsync mirror
# Guarded by .safe_primary_ok sentinel and shared OS-level flock.
set -euo pipefail

PRIMARY="${SAFE_PRIMARY_MOUNT:-/mnt/safe_primary}"
SECONDARY="${SAFE_SECONDARY_MOUNT:-/mnt/safe_secondary}"
LOCK_FILE="${SAFE_LOCK_FILE:-/tmp/safe_heavy_job.lock}"
SENTINEL="${PRIMARY}/.safe_primary_ok"
DATE_TAG="$(date -u +%Y%m%d)"

if [[ ! -f "${SENTINEL}" ]]; then
  echo "ERROR: Sentinel file ${SENTINEL} missing — refusing to rsync unmounted/empty Primary!" >&2
  exit 1
fi

if [[ ! -d "${SECONDARY}" ]]; then
  echo "ERROR: Secondary mount ${SECONDARY} unavailable." >&2
  exit 1
fi

mkdir -p "$(dirname "${LOCK_FILE}")"
exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
  echo "INFO: Heavy-job lock busy; skipping rsync." >&2
  exit 0
fi

echo "Starting Safe rsync Primary (${PRIMARY}) -> Secondary (${SECONDARY})..."
rsync -av --modify-window=2 \
  --exclude='.safe_staging/' \
  --exclude='*.part' \
  --exclude='index.sqlite.corrupt.*' \
  --backup --backup-dir="${SECONDARY}/_archive/${DATE_TAG}" \
  "${PRIMARY}/" "${SECONDARY}/"

echo "Safe rsync completed cleanly at $(date -u +%Y-%m-%dT%H:%M:%SZ)."
