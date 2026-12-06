"""
Scheduled jobs run by Vercel Cron (see vercel.json).

Supabase pauses a free project after about 7 days without database activity.
The keep-alive job makes one tiny read each day so the production database
never goes quiet for that long.
"""

import hmac
import logging
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Request, status

from app.core.config import settings
from app.core.limiter import limiter
from app.core.supabase import get_supabase_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/cron", tags=["cron"])


def _check_cron_secret(authorization: Optional[str]) -> None:
    """When CRON_SECRET is set, Vercel sends it as a bearer token; anything else is refused."""
    secret = settings.cron_secret
    if not secret:
        return
    expected = f"Bearer {secret}"
    if not authorization or not hmac.compare_digest(authorization, expected):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not allowed")


@router.get("/keepalive", summary="Daily database keep-alive")
@limiter.limit("10/hour")
async def keepalive(request: Request, authorization: Optional[str] = Header(None)) -> dict[str, str]:
    _check_cron_secret(authorization)
    try:
        get_supabase_client().table("games").select("id").limit(1).execute()
    except Exception:
        logger.exception("Keep-alive database read failed")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database unavailable")
    return {"status": "ok"}
