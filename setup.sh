#!/usr/bin/env bash
# Safe File Archive Backend — Idempotent Fresh Raspberry Pi OS Setup Script
# Safe to re-run: never overwrites existing archives, index.sqlite DBs, PINs, or rclone configs.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SAFE_USER="${SAFE_SERVICE_USER:-safe}"
VENV_DIR="${APP_DIR}/venv"
CONFIG_FILE="${APP_DIR}/config/safe.json"
PORT="${SAFE_PORT:-5000}"

echo "=== Safe File Archive Setup (Idempotent) ==="

if [[ "$(id -u)" -ne 0 ]]; then
  SUDO="sudo"
else
  SUDO=""
fi

echo "[1/7] Installing system packages..."
${SUDO} apt-get update -qq
${SUDO} apt-get install -y -qq \
  python3 python3-venv python3-pip \
  samba rsync rclone ffmpeg exfatprogs \
  sqlite3 libimage-exiftool-perl udisks2 util-linux

echo "[2/7] Creating Python virtual environment and installing dependencies (no pandas)..."
if [[ ! -d "${VENV_DIR}" ]]; then
  python3 -m venv "${VENV_DIR}"
fi
"${VENV_DIR}/bin/pip" install --quiet --upgrade pip
"${VENV_DIR}/bin/pip" install --quiet -r "${APP_DIR}/requirements.txt"

echo "[3/7] Creating standard mount directories..."
${SUDO} mkdir -p /mnt/safe_primary /mnt/safe_secondary /mnt/safe_preview /mnt/safe_offsite

echo "[4/7] Bootstrapping Admin PIN (first run only; never overwrites on re-run)..."
mkdir -p "${APP_DIR}/config"
if [[ ! -f "${CONFIG_FILE}" ]]; then
  cp "${APP_DIR}/config/safe.json" "${CONFIG_FILE}" 2>/dev/null || true
fi
HAS_ADMIN_PIN="$("${VENV_DIR}/bin/python3" - << 'PY'
import json
from pathlib import Path
p = Path("config/safe.json")
if p.exists():
    d = json.loads(p.read_text())
    print("yes" if d.get("auth", {}).get("admin_pin_hash") else "no")
else:
    print("no")
PY
)"
if [[ "${HAS_ADMIN_PIN}" == "no" ]]; then
  if [[ -t 0 ]]; then
    read -r -s -p "Enter initial Admin PIN (4-8 digits): " ADMIN_PIN_INPUT
    echo ""
    ADMIN_PIN_ENV="${ADMIN_PIN_INPUT}" "${VENV_DIR}/bin/python3" - << 'PY'
import os, sys
sys.path.insert(0, ".")
from safe_server.config import ConfigStore
from safe_server.auth import hash_pin
pin = os.environ.get("ADMIN_PIN_ENV", "").strip()
if len(pin) < 4:
    print("Admin PIN must be at least 4 characters; run setup again to set.", file=sys.stderr)
    sys.exit(0)
cfg = ConfigStore()
cfg.update(lambda d: d.setdefault("auth", {}).__setitem__("admin_pin_hash", hash_pin(pin)))
print("Initial Admin PIN saved as salted PBKDF2 hash.")
PY
  else
    echo "Non-interactive shell detected; set initial Admin PIN via config/safe.json or re-run interactively."
  fi
else
  echo "Existing Admin PIN detected — keeping unchanged."
fi

echo "[5/7] Configuring Samba read/write share (/mnt/safe_primary)..."
SMB_CONF="/etc/samba/smb.conf"
if [[ -f "${SMB_CONF}" ]] && ! grep -q '^\[SafeArchive\]' "${SMB_CONF}"; then
  ${SUDO} tee -a "${SMB_CONF}" >/dev/null << EOF

[SafeArchive]
   comment = Safe Family Archive (Read/Write)
   path = /mnt/safe_primary
   browseable = yes
   read only = no
   create mask = 0664
   directory mask = 0775
   valid users = @sambashare
EOF
fi
${SUDO} systemctl enable --now smbd nmbd 2>/dev/null || true

echo "[6/7] Installing narrow sudoers.d mount helper and systemd units + timers..."
chmod +x "${APP_DIR}/scripts/"*.sh "${APP_DIR}/scripts/"*.py
${SUDO} tee /etc/sudoers.d/safe-mount-helper >/dev/null << EOF
${SAFE_USER} ALL=(root) NOPASSWD: ${APP_DIR}/scripts/safe_mount_helper.sh mount *, ${APP_DIR}/scripts/safe_mount_helper.sh unmount *
EOF
${SUDO} chmod 0440 /etc/sudoers.d/safe-mount-helper

# Bounded journald disk cap so logs never exhaust SD card
${SUDO} mkdir -p /etc/systemd/journald.conf.d
${SUDO} tee /etc/systemd/journald.conf.d/safe.conf >/dev/null << EOF
[Journal]
SystemMaxUse=100M
RuntimeMaxUse=50M
EOF

if [[ -d "${APP_DIR}/systemd" ]]; then
  ${SUDO} cp "${APP_DIR}/systemd/"*.service "${APP_DIR}/systemd/"*.timer /etc/systemd/system/ 2>/dev/null || true
  ${SUDO} sed -i "s|/opt/safe-server|${APP_DIR}|g" /etc/systemd/system/safe-*.service 2>/dev/null || true
  ${SUDO} systemctl daemon-reload 2>/dev/null || true
  ${SUDO} systemctl enable --now safe-server.service safe-rsync.timer safe-scrub.timer safe-rclone.timer 2>/dev/null || true
fi

echo "[7/7] Verification Summary"
LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || echo '<pi-ip>')"
echo "  Server URL : http://${LAN_IP}:${PORT}"
echo "  Health Check: curl -s http://127.0.0.1:${PORT}/api/health"
echo "  Samba Share : smb://${LAN_IP}/SafeArchive  (set password: sudo smbpasswd -a <username>)"
echo "  Remote Note : Use WireGuard/Tailscale VPN or HTTPS reverse proxy outside home Wi-Fi."
echo "  Next Steps  : Plug in exFAT USB drives -> open /settings -> Mount & assign Primary/Secondary/Preview/Offsite roles."
