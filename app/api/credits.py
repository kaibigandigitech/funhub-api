from datetime import datetime, timezone
import logging
from typing import Any, Optional

import httpx

from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from app.api.games import verify_game_session_token
from app.core.auth import account_id_from_header
from app.core.config import settings
from app.core.limiter import limiter
from app.core.supabase import get_supabase_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/credits", tags=["credits"])


class CreditsResponse(BaseModel):
    credits: int
    source: str


# ---------- Jukebox Tokens price list ----------
# Games ask for an action; the server decides what it costs. A client can no
# longer choose its own price.
REVIVE_PRICES = (1, 2, 3)  # 1st, 2nd and 3rd revive in one Quizmo run; no 4th
PRICES: dict[str, int] = {
    "mixmo.hint": 1,
    "quizmo.revive": REVIVE_PRICES[0],
    "quizmo.powerup.freeze": 1,
    "quizmo.powerup.fifty": 1,
    "quizmo.powerup.skip": 1,
}
# Older game versions send a "type" (and an amount, which is ignored).
LEGACY_TYPES: dict[str, str] = {
    "use_hint": "mixmo.hint",
    "revive": "quizmo.revive",
    "powerup_freeze": "quizmo.powerup.freeze",
    "powerup_fifty": "quizmo.powerup.fifty",
    "powerup_skip": "quizmo.powerup.skip",
}


class UseCreditsPayload(BaseModel):
    action: Optional[str] = Field(None, min_length=3, max_length=50)
    # The current game run, so a Quizmo revive costs more each time and stops after three.
    session_token: Optional[str] = Field(None, max_length=2048)
    # Sent by older game versions. The amount is ignored: the price list decides.
    amount: Optional[int] = Field(None, gt=0)
    type: Optional[str] = Field(None, min_length=2, max_length=50)
    game: Optional[str] = None


class VerifyPurchasePayload(BaseModel):
    order_id: str = Field(..., min_length=3, max_length=128)
    package: str = Field(..., min_length=1, max_length=64)


class UseCreditsResponse(BaseModel):
    credits: int
    used: int
    source: str
    action: Optional[str] = None


def _require_device(device_id: Optional[str]) -> str:
    if not device_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing X-Device-ID header")
    return device_id


def _fetch_player(device_id: str) -> Optional[dict[str, Any]]:
    sb = get_supabase_client()
    res = (
        sb.table("players")
        .select("*")
        .eq("device_id", device_id)
        .limit(1)
        .execute()
    )
    return res.data[0] if res.data else None


def _fetch_account(account_id: str) -> Optional[dict[str, Any]]:
    sb = get_supabase_client()
    res = (
        sb.table("accounts")
        .select("*")
        .eq("id", account_id)
        .limit(1)
        .execute()
    )
    return res.data[0] if res.data else None


def _update_last_active(player_id: str) -> None:
    sb = get_supabase_client()
    sb.table("players").update({"last_active_at": datetime.now(timezone.utc).isoformat()}).eq("id", player_id).execute()


def _db_error_code(exc: Exception) -> str:
    """The message raised by a database function, e.g. 'insufficient_credits'."""
    return str(getattr(exc, "message", "") or exc)


def _change_credits(
    *, account_id: Optional[str], player_id: Optional[str], delta: int, type_: str, game: Optional[str] = None, metadata: Optional[dict] = None
) -> int:
    """Adds or removes credits in one database transaction and logs it. Returns the new balance."""
    sb = get_supabase_client()
    try:
        result = sb.rpc(
            "change_credits",
            {
                "p_account_id": account_id,
                "p_player_id": None if account_id else player_id,
                "p_delta": delta,
                "p_type": type_,
                "p_game_slug": game,
                "p_metadata": metadata or {},
            },
        ).execute()
    except Exception as exc:
        if "insufficient_credits" in _db_error_code(exc):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Insufficient credits") from None
        raise
    return int(result.data)


@router.get("", response_model=CreditsResponse, summary="Get available credits")
async def get_credits(x_device_id: Optional[str] = Header(None, alias="X-Device-ID"), authorization: Optional[str] = Header(None)) -> CreditsResponse:
    device_id = _require_device(x_device_id)

    player = _fetch_player(device_id)
    if not player:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Player not found")

    _update_last_active(player["id"])

    account_id = account_id_from_header(authorization) or player.get("account_id")
    if account_id:
        account = _fetch_account(account_id)
        if not account:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
        return CreditsResponse(credits=account.get("credits", 0), source="account")

    return CreditsResponse(credits=player.get("local_credits", 0), source="local")


@router.post("/use", response_model=UseCreditsResponse, summary="Consume credits")
@limiter.limit("30/minute")
async def use_credits(request: Request, payload: UseCreditsPayload, x_device_id: Optional[str] = Header(None, alias="X-Device-ID"), authorization: Optional[str] = Header(None)) -> UseCreditsResponse:
    device_id = _require_device(x_device_id)

    player = _fetch_player(device_id)
    if not player:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Player not found")

    _update_last_active(player["id"])

    action = _resolve_action(payload)
    price, metadata = PRICES[action], {}
    if action == "quizmo.revive":
        price, metadata = _revive_price(payload.session_token, device_id)

    account_id = account_id_from_header(authorization) or player.get("account_id")
    new_balance = _change_credits(
        account_id=account_id,
        player_id=player["id"],
        delta=-price,
        type_=action,
        game=action.split(".", 1)[0],
        metadata=metadata,
    )
    return UseCreditsResponse(credits=new_balance, used=price, source="account" if account_id else "local", action=action)


def _resolve_action(payload: UseCreditsPayload) -> str:
    action = payload.action or LEGACY_TYPES.get(payload.type or "")
    if not action or action not in PRICES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown action")
    return action


def _revive_price(session_token: Optional[str], device_id: str) -> tuple[int, dict[str, Any]]:
    """Revives get dearer within one run (1, 2, 3 tokens) and stop after the third."""
    if not session_token:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A revive needs the current game run")
    claims = verify_game_session_token(session_token)
    session_id = claims.get("session_id")
    if not session_id or claims.get("game_slug") != "quizmo" or claims.get("device_id") != device_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid game session")
    sb = get_supabase_client()
    used = (
        sb.table("credit_transactions")
        .select("id")
        .eq("type", "quizmo.revive")
        .eq("metadata->>session_id", session_id)
        .execute()
    )
    count = len(used.data or [])
    if count >= len(REVIVE_PRICES):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No revives left in this run")
    return REVIVE_PRICES[count], {"session_id": session_id}


@router.get("/prices", summary="Token prices and packs")
async def prices() -> dict[str, Any]:
    packs = [{"id": pid, **info} for pid, info in CREDIT_PACKAGES.items() if pid != "best-value"]
    return {"actions": PRICES, "revive_prices": list(REVIVE_PRICES), "packs": packs}


class HistoryEntry(BaseModel):
    amount: int
    type: str
    game_slug: Optional[str] = None
    created_at: str


@router.get("/history", summary="Recent token purchases and spends")
@limiter.limit("30/minute")
async def history(
    request: Request,
    limit: int = Query(30, ge=1, le=100),
    x_device_id: Optional[str] = Header(None, alias="X-Device-ID"),
    authorization: Optional[str] = Header(None),
) -> dict[str, Any]:
    device_id = _require_device(x_device_id)
    player = _fetch_player(device_id)
    if not player:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Player not found")

    account_id = account_id_from_header(authorization) or player.get("account_id")
    sb = get_supabase_client()
    query = sb.table("credit_transactions").select("amount,type,game_slug,created_at")
    query = query.eq("account_id", account_id) if account_id else query.eq("player_id", player["id"])
    rows = query.order("created_at", desc=True).limit(limit).execute().data or []
    entries = [HistoryEntry(**{k: row.get(k) for k in HistoryEntry.model_fields}) for row in rows]
    return {"entries": [e.model_dump() for e in entries], "source": "account" if account_id else "local"}


@router.post("/verify-purchase", summary="Verify PayPal order and grant credits")
@limiter.limit("5/minute")
async def verify_purchase(
    request: Request,
    payload: VerifyPurchasePayload,
    x_device_id: Optional[str] = Header(None, alias="X-Device-ID"),
    authorization: Optional[str] = Header(None),
) -> dict[str, Any]:
    """
    Verify a PayPal payment server-side and grant credits.
    
    Flow:
    1. Frontend completes PayPal checkout, gets orderID
    2. Frontend calls this endpoint with orderID
    3. Backend verifies order with PayPal API
    4. Backend checks orderID not already used (replay attack prevention)
    5. Backend grants credits and records orderID
    """
    device_id = _require_device(x_device_id)
    sb = get_supabase_client()

    # Validate player exists
    player = _fetch_player(device_id)
    if not player:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Player not found")

    _update_last_active(player["id"])

    # Check if PayPal is configured
    if not settings.paypal_client_id or not settings.paypal_client_secret:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="PayPal verification not configured",
        )

    # 1. Only known packages, checked before calling PayPal
    package_info = CREDIT_PACKAGES.get(payload.package)
    if not package_info:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unknown package: {payload.package}")

    # 2. Quick replay check (the database enforces it again when granting)
    existing = sb.table("used_order_ids").select("id").eq("order_id", payload.order_id).limit(1).execute()
    if existing.data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This order has already been processed")

    # 3. Verify the order with PayPal
    paypal_order = await _verify_paypal_order(payload.order_id)
    if not paypal_order:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or incomplete PayPal order")

    if paypal_order["currency"] != "USD" or abs(paypal_order["amount"] - package_info["price"]) > 0.01:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Payment amount does not match package price")

    # 4. Record the order and add the credits in one transaction
    account_id = account_id_from_header(authorization) or player.get("account_id")
    try:
        new_balance = sb.rpc(
            "grant_purchase",
            {
                "p_order_id": payload.order_id,
                "p_account_id": account_id,
                "p_player_id": None if account_id else player["id"],
                "p_amount": paypal_order["amount"],
                "p_currency": paypal_order["currency"],
                "p_credits": package_info["credits"],
                "p_package": payload.package,
            },
        ).execute().data
    except Exception as exc:
        if "order_used" in _db_error_code(exc):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This order has already been processed") from None
        raise

    return {
        "success": True,
        "credits_added": package_info["credits"],
        "new_balance": int(new_balance),
        "source": "account" if account_id else "local",
    }


# Credit packages sold by Mixmo and Quizmo, priced in USD. Keep in step with each
# app's src/lib/paypal.ts. Mixmo's "premium-24h" (unlimited hints) is not sold
# through the server until Mixmo Plus is built, so it is rejected here.
CREDIT_PACKAGES = {
    "starter": {"credits": 5, "price": 0.49},
    "popular": {"credits": 15, "price": 1.29},
    "value": {"credits": 50, "price": 2.99},       # Quizmo's id
    "best-value": {"credits": 50, "price": 2.99},  # Mixmo's id
    "mega": {"credits": 100, "price": 4.99},
}


async def _get_paypal_access_token() -> str:
    """Get PayPal OAuth access token."""
    base_url = (
        "https://api-m.paypal.com"
        if settings.environment == "production"
        else "https://api-m.sandbox.paypal.com"
    )

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{base_url}/v1/oauth2/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            auth=(settings.paypal_client_id, settings.paypal_client_secret),
            data={"grant_type": "client_credentials"},
        )
        response.raise_for_status()
        return response.json()["access_token"]


async def _verify_paypal_order(order_id: str) -> Optional[dict[str, Any]]:
    """
    Verify a PayPal order by fetching it from PayPal API.
    Returns order details if valid and completed, None otherwise.
    """
    try:
        access_token = await _get_paypal_access_token()

        base_url = (
            "https://api-m.paypal.com"
            if settings.environment == "production"
            else "https://api-m.sandbox.paypal.com"
        )

        async with httpx.AsyncClient() as client:
            response = await client.get(
                f"{base_url}/v2/checkout/orders/{order_id}",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                },
            )

            if response.status_code != 200:
                return None

            order = response.json()

            # Verify order status is COMPLETED
            if order.get("status") != "COMPLETED":
                return None

            # Extract payment amount
            purchase_units = order.get("purchase_units", [])
            if not purchase_units:
                return None

            amount = purchase_units[0].get("amount", {})
            paid_amount = float(amount.get("value", 0))

            return {
                "order_id": order_id,
                "status": order.get("status"),
                "amount": paid_amount,
                "currency": amount.get("currency_code", "USD"),
            }

    except Exception:
        logger.exception("PayPal order check failed")
        return None
