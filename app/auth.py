"""Simple session login (credentials from env; see README)."""

from __future__ import annotations

import hashlib
import os
import secrets

from fastapi import HTTPException, Request, status

# Defaults match requested demo credentials; override with AUTH_* env in production.
AUTH_USERNAME = os.environ.get("AUTH_USERNAME", "admin")
AUTH_PASSWORD = os.environ.get("AUTH_PASSWORD", "shaktimaan")


def _default_session_secret() -> str:
    """Stable secret derived from auth material if SESSION_SECRET unset."""
    return hashlib.sha256(
        f"{AUTH_USERNAME}:{AUTH_PASSWORD}:ecs-exec-ui-session-v1".encode()
    ).hexdigest()


SESSION_SECRET = os.environ.get("SESSION_SECRET") or _default_session_secret()


def _sha256_digest(s: str) -> bytes:
    return hashlib.sha256(s.encode("utf-8")).digest()


def verify_credentials(username: str, password: str) -> bool:
    u = _sha256_digest(username.strip())
    p = _sha256_digest(password)
    eu = _sha256_digest(AUTH_USERNAME)
    ep = _sha256_digest(AUTH_PASSWORD)
    return secrets.compare_digest(u, eu) and secrets.compare_digest(p, ep)


def session_user(request: Request) -> str | None:
    u = request.session.get("user")
    return u if isinstance(u, str) and u else None


def require_api_user(request: Request) -> None:
    if not session_user(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )
