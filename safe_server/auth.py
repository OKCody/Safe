"""Authentication & authorization for Safe File Archive Backend.

Supports:
- Public routes (GET /api/health, POST /api/auth/verify)
- User Scope: X-Safe-Token header or safe_user_token session cookie
- Admin Scope: X-Safe-Admin-Token header or safe_admin_token session cookie
- Admin PIN/token also grants access to user maintenance endpoints
  (POST /api/index/rebuild, POST /api/reconcile, GET /api/errors, etc.)
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any

from flask import Request

from .config import ConfigStore, canonical_username


def hash_pin(pin: str, salt: str | None = None) -> str:
    """Hash a PIN/passphrase with PBKDF2-HMAC-SHA256 and random salt."""
    if not salt:
        salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
    return f"pbkdf2_sha256${salt}${digest}"


def verify_pin(pin: str, stored_hash: str) -> bool:
    """Constant-time verification of a PIN against a stored PBKDF2 hash."""
    if not pin or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    _, salt, expected = parts
    candidate = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
    return hmac.compare_digest(candidate, expected)


def generate_token(prefix: str = "safe_usr_") -> str:
    return f"{prefix}{secrets.token_hex(18)}"


def _extract_user_token(req: Request) -> str:
    header = req.headers.get("X-Safe-Token", "").strip()
    if header:
        return header
    auth = req.headers.get("Authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return req.cookies.get("safe_user_token", "").strip()


def _extract_admin_token(req: Request) -> str:
    header = req.headers.get("X-Safe-Admin-Token", "").strip()
    if header:
        return header
    return req.cookies.get("safe_admin_token", "").strip()


def is_valid_admin(req: Request, cfg: ConfigStore) -> bool:
    token = _extract_admin_token(req)
    if not token:
        return False
    data = cfg.data
    stored_tokens = data.get("auth", {}).get("admin_tokens", [])
    return any(hmac.compare_digest(token, t) for t in stored_tokens if t)


def resolve_user_from_request(req: Request, cfg: ConfigStore) -> str | None:
    """Return canonical lowercase username if X-Safe-Token matches a user."""
    token = _extract_user_token(req)
    if not token:
        return None
    users: dict[str, Any] = cfg.data.get("auth", {}).get("users", {})
    for uname, info in users.items():
        if not isinstance(info, dict):
            continue
        user_tokens = info.get("tokens", [])
        if any(hmac.compare_digest(token, t) for t in user_tokens if t):
            return canonical_username(uname)
    return None


def verify_credentials(cfg: ConfigStore, scope: str, pin: str, username: str | None = None) -> tuple[bool, str | None, str | None]:
    """Verify user or admin PIN and return (ok, scope, token)."""
    scope_norm = (scope or "user").strip().lower()
    data = cfg.data
    auth_cfg = data.get("auth", {})

    if scope_norm == "admin":
        stored = auth_cfg.get("admin_pin_hash", "")
        if not verify_pin(pin, stored):
            return False, "admin", None
        token = generate_token("safe_adm_")
        def _add_adm(d: dict[str, Any]) -> None:
            tokens = d.setdefault("auth", {}).setdefault("admin_tokens", [])
            tokens.append(token)
            d["auth"]["admin_tokens"] = tokens[-20:]
        cfg.update(_add_adm)
        return True, "admin", token

    if not username:
        return False, "user", None
    try:
        user = canonical_username(username)
    except ValueError:
        return False, "user", None
    uinfo = auth_cfg.get("users", {}).get(user)
    if not uinfo or not verify_pin(pin, uinfo.get("pin_hash", "")):
        return False, "user", None
    token = generate_token("safe_usr_")
    def _add_usr(d: dict[str, Any]) -> None:
        tokens = d["auth"]["users"][user].setdefault("tokens", [])
        tokens.append(token)
        d["auth"]["users"][user]["tokens"] = tokens[-20:]
    cfg.update(_add_usr)
    return True, "user", token
