"""
Cloud save. A signed-in account keeps one saved state per game.

The API stores what the game sends and returns it unchanged. Merging saves from
two devices is the game's job: it reads the cloud copy, merges, then saves.
"""

import json
import logging
from typing import Any, Optional

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel

from app.api.games import VALID_GAMES
from app.core.auth import require_account
from app.core.limiter import limiter
from app.core.supabase import get_supabase_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/progress", tags=["progress"])

MAX_PROGRESS_BYTES = 100_000


class ProgressPayload(BaseModel):
    data: dict[str, Any]


class ProgressResponse(BaseModel):
    data: Optional[dict[str, Any]]
    updated_at: Optional[str]


def _check_game(game: str) -> None:
    if game not in VALID_GAMES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown game")


@router.get("/{game}", response_model=ProgressResponse)
@limiter.limit("60/minute")
async def get_progress(request: Request, game: str, authorization: Optional[str] = Header(None)) -> ProgressResponse:
    account_id = require_account(authorization)
    _check_game(game)
    client = get_supabase_client()

    games = client.table("games").select("id").eq("slug", game).limit(1).execute().data
    if not games:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown game")

    rows = (
        client.table("game_progress")
        .select("progress_data, updated_at")
        .eq("account_id", account_id)
        .eq("game_id", games[0]["id"])
        .limit(1)
        .execute()
        .data
    )
    if not rows:
        return ProgressResponse(data=None, updated_at=None)
    return ProgressResponse(data=rows[0]["progress_data"], updated_at=str(rows[0]["updated_at"]))


@router.put("/{game}", response_model=ProgressResponse)
@limiter.limit("30/minute")
async def save_progress(
    request: Request, game: str, payload: ProgressPayload, authorization: Optional[str] = Header(None)
) -> ProgressResponse:
    account_id = require_account(authorization)
    _check_game(game)

    if len(json.dumps(payload.data, separators=(",", ":"))) > MAX_PROGRESS_BYTES:
        raise HTTPException(status_code=413, detail="Save is too large")

    try:
        updated_at = (
            get_supabase_client()
            .rpc("save_progress", {"p_account_id": account_id, "p_game_slug": game, "p_data": payload.data})
            .execute()
            .data
        )
    except Exception as e:
        if "account_not_found" in str(e):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sign in required") from None
        logger.exception("save_progress failed")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Could not save") from None

    return ProgressResponse(data=payload.data, updated_at=str(updated_at))
