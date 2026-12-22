#!/usr/bin/env bash
# Narrowly scoped mount/unmount helper invoked via sudoers.d for SafeServer.
# Mounts exFAT drives with Samba-compatible uid/gid/masks.
# Never performs unsafe lazy unmount (-l) on exFAT.
set -euo pipefail

ACTION="${1:-}"
SAFE_UID="${SAFE_UID:-$(id -u safe 2>/dev/null || echo 1000)}"
SAFE_GID="${SAFE_GID:-$(id -g safe 2>/dev/null || echo 1000)}"

case "${ACTION}" in
  mount)
    UUID="${2:-}"
    MOUNT_POINT="${3:-}"
    if [[ -z "${UUID}" || -z "${MOUNT_POINT}" ]]; then
      echo "Usage: $0 mount <uuid> <mount_point>" >&2
      exit 2
    fi
    case "${MOUNT_POINT}" in
      /mnt/safe_primary|/mnt/safe_secondary|/mnt/safe_preview|/mnt/safe_offsite) ;;
      *) echo "Disallowed mount point: ${MOUNT_POINT}" >&2; exit 2 ;;
    esac
    mkdir -p "${MOUNT_POINT}"
    mount -t exfat -o "uid=${SAFE_UID},gid=${SAFE_GID},dmask=0002,fmask=0113,iocharset=utf8" "UUID=${UUID}" "${MOUNT_POINT}"
    ;;
  unmount)
    MOUNT_POINT="${2:-}"
    if [[ -z "${MOUNT_POINT}" ]]; then
      echo "Usage: $0 unmount <mount_point>" >&2
      exit 2
    fi
    case "${MOUNT_POINT}" in
      /mnt/safe_primary|/mnt/safe_secondary|/mnt/safe_preview|/mnt/safe_offsite) ;;
      *) echo "Disallowed mount point: ${MOUNT_POINT}" >&2; exit 2 ;;
    esac
    sync
    umount "${MOUNT_POINT}"
    ;;
  *)
    echo "Usage: $0 {mount <uuid> <mount_point> | unmount <mount_point>}" >&2
    exit 2
    ;;
esac
