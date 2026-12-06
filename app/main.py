from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from app.api import api_router
from app.core.auth import SessionCookieMiddleware
from app.core.config import settings
from app.core.limiter import limiter


def create_app() -> FastAPI:
    settings.check()

    app = FastAPI(
        title="FunHub Backend",
        version=settings.version,
        # Interactive docs only while developing.
        docs_url="/docs" if settings.is_development else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.is_development else None,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Device-ID"],
    )

    @app.exception_handler(RateLimitExceeded)
    async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
        return JSONResponse(status_code=429, content={"detail": "Rate limit exceeded"})

    app.state.limiter = limiter
    app.add_middleware(SlowAPIMiddleware)
    # Added last, so it runs first: routes then see the shared cookie as a sign-in header.
    app.add_middleware(SessionCookieMiddleware)
    app.include_router(api_router)
    return app


app = create_app()
