import os

from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.requests import Request


def client_ip(request: Request) -> str:
    """The caller's IP. On Vercel the platform sets x-forwarded-for itself and
    drops any value the client sent, so it is safe to trust there. Elsewhere
    the header could be forged, so fall back to the socket address."""
    if os.environ.get("VERCEL"):
        forwarded = request.headers.get("x-vercel-forwarded-for") or request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return get_remote_address(request)


# Limits are kept in memory, so on serverless they apply per running instance.
# They slow down abuse but are not a hard global cap.
limiter = Limiter(key_func=client_ip)
