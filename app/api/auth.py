from datetime import datetime, timedelta, timezone
import logging
import secrets
from typing import Any, Optional

from fastapi import APIRouter, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, EmailStr, Field

from app.core.auth import account_id_from_header, clear_session_cookie, create_session_token, set_session_cookie
from app.core.config import settings
from app.core.email import EmailNotConfigured, send_sign_in_code
from app.core.limiter import limiter
from app.core.supabase import get_supabase_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

OTP_TTL_MINUTES = 10

ACCOUNT_FIELDS = "id,email,display_name,credits,is_verified,created_at,updated_at"


class RequestOtpPayload(BaseModel):
    email: EmailStr
    device_id: str = Field(..., min_length=3, max_length=255)


class VerifyOtpPayload(BaseModel):
    email: EmailStr
    code: str = Field(..., pattern=r"^\d{6}$")
    device_id: str = Field(..., min_length=3, max_length=255)


class VerifyOtpResponse(BaseModel):
    session_token: str
    account: dict[str, Any]
    player: dict[str, Any]


def _get_or_create_player(device_id: str) -> dict[str, Any]:
    sb = get_supabase_client()
    existing = sb.table("players").select("*").eq("device_id", device_id).limit(1).execute()
    if existing.data:
        return existing.data[0]

    record = {
        "device_id": device_id,
        "display_name": "Anonymous",
        "last_active_at": datetime.now(timezone.utc).isoformat(),
    }
    created = sb.table("players").upsert(record, on_conflict="device_id").execute()
    return created.data[0]


@router.post("/request-otp", summary="Email a sign-in code")
@limiter.limit("3/hour")
async def request_otp(payload: RequestOtpPayload, request: Request) -> dict[str, Any]:
    sb = get_supabase_client()
    email = payload.email.lower()
    code = f"{secrets.randbelow(1_000_000):06d}"
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=OTP_TTL_MINUTES)

    sb.table("otp_codes").insert(
        {"email": email, "code": code, "device_id": payload.device_id, "expires_at": expires_at.isoformat()}
    ).execute()

    if not settings.is_development:
        try:
            await send_sign_in_code(email, code)
        except EmailNotConfigured:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Email sign-in is not available yet") from None
        except Exception:
            logger.exception("Sending the sign-in email failed")
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Could not send the code, try again") from None

    response: dict[str, Any] = {"message": "Code sent", "expires_in": OTP_TTL_MINUTES * 60}
    if settings.is_development:
        response["debug_code"] = code
    return response


# Messages for each outcome of the check_otp database function.
OTP_ERRORS = {
    "invalid": "Invalid or used code",
    "expired": "Code expired",
    "locked": "Too many wrong attempts, request a new code",
}


@router.post("/verify-otp", response_model=VerifyOtpResponse, summary="Verify a sign-in code and issue a session token")
@limiter.limit("10/minute")
async def verify_otp(payload: VerifyOtpPayload, request: Request, response: Response) -> VerifyOtpResponse:
    sb = get_supabase_client()
    email = payload.email.lower()
    now = datetime.now(timezone.utc).isoformat()

    # Checks the latest code for this email; 5 wrong guesses burn it.
    result = sb.rpc("check_otp", {"p_email": email, "p_code": payload.code}).execute().data
    if result != "ok":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=OTP_ERRORS.get(result, OTP_ERRORS["invalid"]))

    account = (
        sb.table("accounts")
        .upsert({"email": email, "is_verified": True, "last_login_at": now}, on_conflict="email")
        .execute()
        .data[0]
    )
    player = _get_or_create_player(payload.device_id)

    # Moves any credits bought before signing in onto the account, and links the device.
    sb.rpc("link_player_to_account", {"p_player_id": player["id"], "p_account_id": account["id"]}).execute()

    account = sb.table("accounts").select(ACCOUNT_FIELDS).eq("id", account["id"]).limit(1).execute().data[0]
    player = sb.table("players").select("*").eq("id", player["id"]).limit(1).execute().data[0]

    session_token = create_session_token(account_id=account["id"])
    # Also signs this browser in to every other game on the games domain.
    set_session_cookie(response, session_token)
    return VerifyOtpResponse(session_token=session_token, account=account, player=player)


class SessionResponse(BaseModel):
    signed_in: bool
    account: Optional[dict[str, Any]] = None


@router.post("/session", response_model=SessionResponse, summary="Pick up the shared sign-in")
@limiter.limit("30/minute")
async def resume_session(
    request: Request,
    response: Response,
    x_device_id: Optional[str] = Header(None, alias="X-Device-ID"),
    authorization: Optional[str] = Header(None),
) -> SessionResponse:
    """Tells a game whether this browser is signed in (by the shared cookie or a
    token), and links the game's device to the account so its guest Tokens move over.
    A signed-in call renews the cookie, so a token from before the shared sign-in
    becomes a cookie, and players who keep playing stay signed in."""
    try:
        account_id = account_id_from_header(authorization)
    except HTTPException:
        return SessionResponse(signed_in=False)
    if not account_id:
        return SessionResponse(signed_in=False)

    sb = get_supabase_client()
    rows = sb.table("accounts").select(ACCOUNT_FIELDS).eq("id", account_id).limit(1).execute().data
    if not rows:
        return SessionResponse(signed_in=False)

    if x_device_id and 3 <= len(x_device_id) <= 255:
        player = _get_or_create_player(x_device_id)
        if player.get("account_id") != account_id:
            sb.rpc("link_player_to_account", {"p_player_id": player["id"], "p_account_id": account_id}).execute()
            rows = sb.table("accounts").select(ACCOUNT_FIELDS).eq("id", account_id).limit(1).execute().data

    set_session_cookie(response, create_session_token(account_id=account_id))
    return SessionResponse(signed_in=True, account=rows[0])


@router.post("/sign-out", summary="Sign out of every game")
async def sign_out(response: Response) -> dict[str, bool]:
    clear_session_cookie(response)
    return {"signed_out": True}
