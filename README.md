# SafeServer (Flask File Archive Backend v2.0)

Private, self-hosted Raspberry Pi Flask/Waitress file archive and photo backup backend paired with the **Safe** iOS SwiftUI app (`Open-Circuit.Safe`).

## Layout

- `safe_server/` — `app.py`, `routes_extra.py`, `config.py`, `storage.py`, `db.py`, `metadata.py`, `auth.py`, `locks.py`, `previews.py`, `drives.py`
- `templates/` — `base.html`, `index.html`, `trash.html`, `errors.html`, `settings.html`
- `static/` — `style.css`, `app.js`, `icons/` (15-icon monoline SVG set + `safe_icons_sprite.svg`, no `Chat` or `Verified` checkmark)
- `scripts/` — `seed_test_env.py`, `rsync_job.sh`, `scrub_job.py`, `rclone_job.sh`, `safe_mount_helper.sh`
- `systemd/` — Waitress service + `rsync`/`scrub`/`rclone` timers
- `config/safe.json` — Default configuration template
- `tests/` — `test_safe_compliance.py`, `test_slice1_unit.py`, `test_slice2_4_unit.py`
- `setup.sh` — Idempotent fresh Raspberry Pi OS provisioning script

## Quick Start (Local Test)

```bash
pip install -r requirements.txt
python3 -m pytest -v tests/test_slice1_unit.py tests/test_slice2_4_unit.py
python3 scripts/seed_test_env.py
```

## Raspberry Pi Provisioning

```bash
chmod +x setup.sh
./setup.sh
```

1. Set a DHCP reservation for the Raspberry Pi on your router.
2. Plug in your exFAT USB enclosure and optional Preview USB flash drive.
3. Open `http://<pi-ip>:5000/settings`, sign in with your Admin PIN, click **Mount**, and assign drive roles (`Primary`, `Secondary`, `Preview`, `Offsite`).
4. Add users in **Settings → Add User**, then set each user's Samba password over SSH:
   ```bash
   sudo smbpasswd -a <username>
   ```
5. For remote access outside home Wi-Fi, connect via **WireGuard/Tailscale VPN** or terminate TLS/HTTPS at a reverse proxy.
