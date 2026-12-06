from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_ALLOWED_ORIGINS = ",".join(
    [
        "http://localhost:3000",
        "http://localhost:3001",
        "http://localhost:3002",
        "https://fun.kaibigangpt.com",
        "https://funhub.byant.dev",
        "https://mixmo.byant.dev",
        "https://quizmo.byant.dev",
        "https://jukebox.byant.dev",
        "https://quizmo-mocha.vercel.app",
    ]
)


class Settings(BaseSettings):
    supabase_url: str = ""
    # Server-only key that bypasses row-level security. Never ship it to a browser.
    # Accepts the new "secret" key (sb_secret_...) or the legacy service_role JWT.
    supabase_service_key: str = Field(
        default="",
        validation_alias=AliasChoices("SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_SECRET_KEY", "SUPABASE_KEY"),
    )

    # Defaults to production so a missing variable never exposes debug behaviour.
    environment: str = "production"
    version: str = "0.5.0"

    jwt_secret: str = ""
    jwt_algorithm: str = "HS256"
    jwt_exp_minutes: int = 60 * 24 * 30  # 30 days, so players stay signed in

    # The shared sign-in cookie is set for this domain, so every game under it
    # (mixmo.byant.dev, quizmo.byant.dev, jukebox.byant.dev) shares one sign-in.
    cookie_domain: str = ".byant.dev"

    # Comma-separated list of browser origins allowed to call the API.
    allowed_origins: str = DEFAULT_ALLOWED_ORIGINS

    # PayPal configuration
    paypal_client_id: str = ""
    paypal_client_secret: str = ""

    # Sign-in codes are emailed through Resend (https://resend.com).
    resend_api_key: str = ""
    otp_email_from: str = "FunHub <no-reply@byant.dev>"

    # Optional. When set, /cron/keepalive only accepts Vercel Cron's "Bearer <CRON_SECRET>" header.
    cron_secret: str = ""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @property
    def is_development(self) -> bool:
        return self.environment.lower() == "development"

    @property
    def session_cookie_domain(self) -> str | None:
        """None while developing, so the cookie stays on localhost."""
        return None if self.is_development or not self.cookie_domain else self.cookie_domain

    @property
    def origins(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.allowed_origins.split(",") if o.strip()]

    def check(self) -> None:
        """Refuse to start in production with missing or weak secrets."""
        if self.is_development:
            return
        problems = []
        if len(self.jwt_secret) < 32:
            problems.append("JWT_SECRET must be at least 32 characters")
        if not self.supabase_url or not self.supabase_service_key:
            problems.append("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set")
        if problems:
            raise RuntimeError("Invalid configuration: " + "; ".join(problems))


settings = Settings()
