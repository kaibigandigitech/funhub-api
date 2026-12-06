# FunHub API

Centralized Python FastAPI backend for all FunHub games (MixMo, QuizMo, etc.)

## Features

- **Unified Credits System** - Credits work across all games
- **OTP Authentication** - Passwordless email verification
- **Cloud Save** - Signed-in players keep their game progress across devices
- **Anti-Cheat** - Signed game sessions with score validation
- **PayPal Integration** - Server-side payment verification
- **Leaderboards** - Daily, weekly, and all-time rankings

## API Endpoints

### Health
- `GET /health` - Health check

### Players
- `POST /players/register` - Register anonymous player
- `GET /players/me` - Get player info

### Authentication
- `POST /auth/request-otp` - Request 6-digit OTP code
- `POST /auth/verify-otp` - Verify OTP and get session token

### Credits
- `GET /credits` - Get the Tokens balance
- `POST /auth/session` - Is this browser signed in? Uses the shared `jbx_session` cookie (set on sign-in for `.byant.dev`), links the device and renews the cookie
- `POST /auth/sign-out` - Sign out of every game
- `POST /credits/use` - Spend Tokens on an action, e.g. `{"action": "mixmo.hint"}`. The server's price list sets the cost; Quizmo revives also send `session_token` and cost 1, 2, then 3 in one run
- `GET /credits/prices` - The price list and Token packs
- `GET /credits/history` - Recent purchases and spends
- `POST /credits/verify-purchase` - Verify PayPal payment

### Cloud save
- `GET /progress/{game}` - Get the signed-in account's saved state (`data` is `null` if none)
- `PUT /progress/{game}` - Save state, body `{"data": {...}}`, up to 100 KB. The game merges devices before saving.

Both need a sign-in: the shared `jbx_session` cookie, or `Authorization: Bearer <session token>` from `/auth/verify-otp`.

### Games
- `POST /games/{game}/start` - Start game session (returns anti-cheat token)

### Leaderboard
- `GET /leaderboard/{game}` - Get leaderboard (daily/weekly/alltime)
- `POST /leaderboard/{game}/submit` - Submit score with session token
- `GET /leaderboard/{game}/me` - Get player's rank

## Local Development

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt pytest
copy .env.example .env   # then fill it in
uvicorn app.main:app --reload --port 8000
```

With `ENVIRONMENT=development`, `/docs` is available and `/auth/request-otp` returns the code in the response instead of emailing it.

Run the tests with `pytest`. They use a stand-in database client and need no Supabase project.

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `SUPABASE_URL` | yes | Supabase project URL |
| `SUPABASE_SERVICE_ROLE_KEY` | yes | Supabase **secret** key (`sb_secret_...`) or legacy `service_role` key. Server-only. |
| `JWT_SECRET` | yes | 32+ random characters for signing session and game tokens |
| `RESEND_API_KEY` | for sign-in | Resend API key for emailing sign-in codes |
| `OTP_EMAIL_FROM` | for sign-in | Sender, e.g. `FunHub <no-reply@byant.dev>` (domain verified in Resend) |
| `PAYPAL_CLIENT_ID` / `PAYPAL_CLIENT_SECRET` | for purchases | PayPal REST app keys (live in production) |
| `ENVIRONMENT` | no | `production` (default) or `development` |
| `ALLOWED_ORIGINS` | no | Comma-separated browser origins; defaults in `app/core/config.py` |
| `COOKIE_DOMAIN` | no | Domain of the shared sign-in cookie; defaults to `.byant.dev` (ignored in development) |
| `CRON_SECRET` | recommended | 16+ random characters. Vercel Cron sends it to `/cron/keepalive`, and other callers are refused. Without it the route is open (rate-limited). |

The daily keep-alive in `vercel.json` stops Supabase from pausing the free production project. Vercel runs cron jobs only on production deployments, and the Hobby plan allows one run a day.

## Database

Create a Supabase project and run `supabase/schema.sql` once in the SQL Editor. It creates every table, the credit, purchase, sign-in and cloud-save functions, and seeds the `mixmo` and `quizmo` games.

Row-level security is on for every table with no policies, and the browser roles (`anon`, `authenticated`) have no privileges, so only this API, using the secret key, can read or write data.

To update a database created from an older `schema.sql`, run the files in `supabase/migrations/` that it hasn't had yet, in order:

| File | Version | Adds |
|------|---------|------|
| `001_save_progress.sql` | 0.3.0 | `save_progress` function for cloud save |

## Deployment (Vercel)

The app is served from `app.main:app` (set in `pyproject.toml` under `[tool.vercel]`).

1. Import this repo as a new Vercel project. Vercel detects FastAPI; leave build settings as they are.
2. Add the environment variables above for Production (and Preview if you use it).
3. Deploy, then open `/health`.

Rate limits are kept in memory per running instance, so on Vercel they slow abuse down rather than enforce a hard global cap.
