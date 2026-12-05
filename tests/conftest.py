import os

# Settings are read at import time; give the tests their own, never the local .env.
os.environ.update(
    {
        "ENVIRONMENT": "production",
        "JWT_SECRET": "test-secret-" + "x" * 40,
        "SUPABASE_URL": "https://example.supabase.co",
        "SUPABASE_SERVICE_ROLE_KEY": "sb_secret_test",
        "RESEND_API_KEY": "",
        "PAYPAL_CLIENT_ID": "id",
        "PAYPAL_CLIENT_SECRET": "secret",
    }
)
