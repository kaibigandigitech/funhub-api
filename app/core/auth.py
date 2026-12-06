from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt
from fastapi import HTTPException, status

from app.core.config import settings

SESSION_TYPE = "session"


def create_session_token(account_id: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": account_id,
        "typ": SESSION_TYPE,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=settings.jwt_exp_minutes)).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def verify_session_token(token: str) -> dict:
    payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    # Game-session tokens are signed with the same secret; never accept them as sign-ins.
    if payload.get("typ") != SESSION_TYPE or not payload.get("sub"):
        raise jwt.InvalidTokenError("not a session token")
    return payload


def account_id_from_header(auth_header: Optional[str]) -> Optional[str]:
    """The signed-in account from an 'Authorization: Bearer <token>' header, or None if absent."""
    if not auth_header:
        return None
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Authorization header")
    token = auth_header.split(" ", 1)[1]
    try:
        return verify_session_token(token)["sub"]
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expired") from None
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token") from None


def require_account(auth_header: Optional[str]) -> str:
    account_id = account_id_from_header(auth_header)
    if not account_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sign in required")
    return account_id


# ---------- Shared sign-in cookie ----------
# Signing in sets one cookie for the whole games domain, so every game shares
# the sign-in. Page code can't read it (HttpOnly).
SESSION_COOKIE = "jbx_session"


def set_session_cookie(response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=settings.jwt_exp_minutes * 60,
        path="/",
        domain=settings.session_cookie_domain,
        secure=not settings.is_development,
        httponly=True,
        samesite="lax",
    )


def clear_session_cookie(response) -> None:
    response.delete_cookie(
        SESSION_COOKIE,
        path="/",
        domain=settings.session_cookie_domain,
        secure=not settings.is_development,
        httponly=True,
        samesite="lax",
    )


def _cookie_value(raw_cookie_header: str) -> Optional[str]:
    from http.cookies import CookieError, SimpleCookie

    try:
        jar = SimpleCookie(raw_cookie_header)
    except CookieError:
        return None
    morsel = jar.get(SESSION_COOKIE)
    return morsel.value if morsel else None


class SessionCookieMiddleware:
    """Treats a valid sign-in cookie as 'Authorization: Bearer <token>'.

    Only for requests from the allowed game origins, so another site can't act
    with a player's cookie. An explicit Authorization header always wins, and a
    stale or bad cookie is ignored (the player is treated as a guest).
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            origin = headers.get(b"origin", b"").decode("latin-1").rstrip("/")
            cookie = headers.get(b"cookie")
            if cookie and b"authorization" not in headers and origin in settings.origins:
                token = _cookie_value(cookie.decode("latin-1"))
                if token:
                    try:
                        verify_session_token(token)
                    except jwt.InvalidTokenError:
                        token = None
                if token:
                    scope = dict(scope)
                    scope["headers"] = [*scope["headers"], (b"authorization", f"Bearer {token}".encode())]
        await self.app(scope, receive, send)
