import httpx

from app.core.config import settings


class EmailNotConfigured(RuntimeError):
    pass


async def send_sign_in_code(email: str, code: str) -> None:
    """Email a 6-digit sign-in code through Resend."""
    if not settings.resend_api_key:
        raise EmailNotConfigured("RESEND_API_KEY is not set")

    text = (
        f"Your FunHub sign-in code is {code}\n\n"
        "It expires in 10 minutes. If you didn't ask for it, you can ignore this email."
    )
    html = (
        '<div style="font-family:system-ui,sans-serif;font-size:16px;color:#17121C">'
        "<p>Your FunHub sign-in code is</p>"
        f'<p style="font-size:32px;font-weight:700;letter-spacing:6px;margin:16px 0">{code}</p>'
        "<p>It expires in 10 minutes. If you didn't ask for it, you can ignore this email.</p>"
        "</div>"
    )
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {settings.resend_api_key}"},
            json={
                "from": settings.otp_email_from,
                "to": [email],
                "subject": f"{code} is your FunHub code",
                "text": text,
                "html": html,
            },
        )
        response.raise_for_status()
