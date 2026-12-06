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
