# Changelog

## [0.6.0] - 2026-12-07

> Every Quizmo revive now counts toward the run's limit.

### Removed
- A revive without the current game run is refused ("A revive needs the current game run") instead of costing a flat 1 Token. Only Quizmo 0.2.0 sent those, and every live copy is now newer. Before, it was a way around the 1/2/3 price and the three-revive limit.
- funhub.byant.dev is no longer allowed to call the API. That address was never set up; the hub is at jukebox.byant.dev.

## [0.5.2] - 2026-12-07

> The hub moved to jukebox.byant.dev.

### Removed
- fun.kaibigangpt.com is no longer allowed to call the API. The hub now lives at jukebox.byant.dev, which was already allowed.

## [0.5.1] - 2026-12-07

> Tidy-up after QuizMo's move.

### Removed
- quizmo-mocha.vercel.app is no longer allowed to call the API. It only forwards to quizmo.byant.dev now.

## [0.5.0] - 2026-12-07

> One sign-in for every game on byant.dev.

### Added
- **Shared sign-in**: signing in now also sets a `jbx_session` cookie for `.byant.dev` (secure, and page code can't read it), so mixmo.byant.dev, quizmo.byant.dev and jukebox.byant.dev all share one sign-in and one Token wallet. The API only accepts the cookie on requests from the allowed game sites, and ignores a stale or invalid one. A sign-in token sent in the `Authorization` header still works and takes priority.
- `POST /auth/session`: tells a game whether this browser is signed in, links the game's device to the account (moving its guest Tokens over) and renews the cookie. A game that still holds a sign-in token from before gets the cookie this way.
- `POST /auth/sign-out`: signs this browser out of every game.
- quizmo.byant.dev and jukebox.byant.dev are allowed to call the API. The API now lives at g-api.byant.dev.

The games start using the cookie in their next versions; until then nothing changes for players.

## [0.4.0] - 2026-12-06

> Jukebox Tokens: the server sets every price, so a game can no longer choose what something costs.

### Changed
- `POST /credits/use` now takes an `action` (`mixmo.hint`, `quizmo.revive`, `quizmo.powerup.freeze`, `quizmo.powerup.fifty`, `quizmo.powerup.skip`) and charges the price from the server's list. Before, the game sent the amount itself. Older game versions still work: their `type` is mapped to an action and their `amount` is ignored. An unknown action is refused.
- Spends are logged under the action's name (e.g. `mixmo.hint`) and game.

### Added
- **Revive ladder**: a Quizmo revive costs 1, 2, then 3 Tokens within one run, and a fourth is refused. The game sends its run's `session_token`; without one (Quizmo 0.2.0) a revive costs 1.
- `GET /credits/prices`: the price list, the revive ladder and the Token packs.
- `GET /credits/history`: the latest purchases and spends for the signed-in account, or for the device if not signed in.

## [0.3.2] - 2026-12-06

> A daily keep-alive, so the free production database never pauses.

### Added
- **Daily keep-alive**: Vercel Cron calls `GET /cron/keepalive` once a day (03:00 UTC, set in `vercel.json`). It makes one tiny database read, because Supabase pauses a free project after about 7 days without activity. If the optional `CRON_SECRET` variable is set, the route only accepts Vercel Cron's `Bearer` header; it is rate-limited to 10 calls an hour either way.

## [0.3.1] - 2026-12-06

> Safer score submission for the leaderboard, ready for Quizmo.

### Fixed
- A game session could be used to submit scores more than once when the player wasn't registered yet, because the session was only recorded for known players. The player is now created first, and the session is claimed with the database's unique check, so two submissions at once can't both count.
- After a player beat their own best, the leaderboard kept the date of the old best, so new bests didn't show on the daily and weekly boards.
- The rank returned after a lower score was the rank of that score, not of the player's best.
- Registering a device without a name reset its leaderboard name to "Anonymous".

### Improved
- Leaderboard names are tidied (extra spaces removed, at most 20 characters).

## [0.3.0] - 2026-12-06

> Cloud save, so a signed-in player keeps their progress on every device.

### Added
- **Cloud save**: `GET` and `PUT /progress/{game}` keep one saved state per account and game, up to 100 KB. Run `supabase/migrations/001_save_progress.sql` on existing databases.

### Improved
- Players stay signed in for **30 days** instead of 7.
- Sign-in tokens are checked for their type, so a game-session token can no longer be used as a sign-in.
- The sign-in check is shared by every route (`require_account` in `app/core/auth.py`).

## [0.2.0] - 2026-12-06

> Moves the API from Render to Vercel, on a new locked-down Supabase database.

### Added
- **Vercel hosting**: the FastAPI app runs on Vercel's Python runtime (`[tool.vercel]` in `pyproject.toml`).
- **New database schema** in `supabase/schema.sql`. Every table is closed to browser keys; only the API's server key can read or write.
- Sign-in codes are now **emailed through Resend**. Before, they were stored but never sent, so sign-in only worked in development.
- Route tests in `tests/` (`pytest`).

### Improved
- Credit changes, purchases and sign-in checks each run as **one database transaction**, so two requests at once can't overspend credits or credit the same PayPal order twice.
- Sign-in codes are burned after **5 wrong guesses**, and emails are stored in lower case.
- Purchases check the currency (USD) as well as the amount, and unknown packages are refused before PayPal is called.
- Rate limits use the real visitor IP on Vercel.
- Production refuses to start without a strong `JWT_SECRET` and the Supabase keys, and hides `/docs`.
- CORS allows only the headers and methods the apps use, and adds `funhub.byant.dev`.

### Fixed
- The `X-Device-ID` header was never read (the API looked for `x_device_id`), so the credits and player endpoints rejected every app request.
- Quizmo's `value` and `mega` packages were rejected; Mixmo's `premium-24h` would have removed a credit instead of adding one. It is refused until Mixmo Plus exists.
- Recording a PayPal order wrote `device_id` and `package` columns that the documented `used_order_ids` table (`docs/supabase-migration-v2.sql`) doesn't have.
- Internal error details are no longer sent to the browser.

### Removed
- Render config (`render.yaml`, `Procfile`).

## [0.1.0] - 2025-12-09

> First version on Render: players, credits, OTP sign-in, PayPal checks, game sessions and leaderboards.
