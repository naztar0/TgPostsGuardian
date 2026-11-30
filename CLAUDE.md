# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

TgPostsGuardian is a Django 6 project that drives a pool of Telegram **user accounts** (userbots, via Telethon, not the Bot API) to watch Telegram channels. It deletes posts that break view limits, changes channel usernames when deletion counts or stats limits are exceeded, deletes old posts, and records logs and stats. The only web UI is the Django admin, mounted at `/` (`app/urls.py`). There are no custom views. Config is read from `.env` with `envparse` and `python-dotenv` (see `.env.example`). PostgreSQL is the database. Dependencies are managed with `uv` (Python 3.12).

## Commands

Everything runs inside Docker. The main container is `tpg-app`.

```shell
# Dev stack (Dockerfile.dev, runserver on :8000, repo bind-mounted at /app)
docker compose -f docker-compose.base.dev.yml up -d --build
docker exec -it tpg-app sh setup.sh                    # gencompose + makemessages + compilemessages + collectstatic
docker exec -it tpg-app uv run manage.py migrate
docker exec -it tpg-app uv run manage.py init          # interactive: shows a QR code for each active UserBotConfig
docker compose -f docker-compose.gen.dev.yml up -d --build   # starts one container per userbot session

# Clean up sessions whose login was skipped
docker exec -it tpg-app uv run manage.py init --skip-login --remove-skipped

# Run one session's worker loop directly
SESSION_ID=<id> uv run manage.py start
```

In production, `Dockerfile` (multi-stage, uvicorn ASGI on :8246) is used with `docker-compose.base.yml`. Static files are built into `/app/static_build` and must be copied to the mounted `/app/static` volume. Copy `docker-compose.gen.yml` out of the container before starting it. The full sequence is in `README.md`.

There is no test suite (`bot/tests.py` is empty), and no linter or formatter is configured.

## Architecture

### One process per Telegram session
- `UserBotConfig` is what an admin enters: phone number, 2FA password, `worker_instances`, `is_active`. `UserBot` is the resolved Telegram account. `UserBotSession` stores a Telethon `StringSession` in `authorization` plus a `mode` (`SessionMode.LISTENER` or `WORKER`, from `bot/types.py`).
- `manage.py init` → `bot/login.py:init_instances`. No login codes are used anywhere. The first session of each account is the **LISTENER**: if it isn't authorized, `qr_login` prints a QR code in the terminal (segno) to scan from the Telegram app (Settings → Devices → Link Desktop Device), regenerating it when it expires; the scanned account's phone must match the config or it is logged out again (`PhoneMismatch`). The 2FA password comes from the config, or is prompted for. Each extra **WORKER** session exports a login token that the listener client accepts (`AcceptLoginTokenRequest`). Login clients need `receive_updates=True`, because completion arrives as `UpdateLoginToken`.
- `manage.py gencompose` (also run by `setup.sh`) reads `x-bot-base` from `docker-compose.base*.yml`. It writes `docker-compose.gen*.yml` (the base `services`, `networks` and `volumes`, plus one service per session of each active config (`<session_id>_<phone>`, env `SESSION_ID`)). The `docker-compose.gen*.yml` files are generated, so edit the base files instead.
- `manage.py start` → `bot/handlers/main.py` → `bot/handlers/app.py:App`. `SESSION_ID` is read at **module import** in `start.py`, so importing that module without the variable fails. `App` never calls `client.start()` (it would request a login code): an unauthorized session raises `SessionUnauthorized`, which `start` logs and exits on; the fix is re-running `init`.

### `App` (bot/handlers/app.py), where nearly all the logic lives
- **LISTENER** mode sets up the account and refreshes channels, then waits for incoming messages:
  - `ACTION {json}` messages from other userbots or an external bot: `update_username`, `make_post`, `publish_post`. The reply is `/<action> {json}`.
  - Messages from Telegram's service account 777000, stored on `UserBot.last_service_message`.
- **WORKER** mode runs periodic jobs at the same time through `start_jobs` → `utils.loop_wrapper`. That wrapper adds random jitter, handles `FloodWaitError` (sleeps at most `MAX_SLEEP_TIME`), and re-raises on `ConnectionError` or unknown errors so the container restarts. Job intervals come from the `Settings` singleton (django-solo).
- Workers split channels between them in `get_channels` when `Settings.individual_allocations` is on. A worker's index `n` is its position among active WORKER sessions ordered by id.
- Username changes in workers do not happen directly. Workers send `ACTION {"action":"update_username",...}` to the channel owner's account (`utils.send_username_change_request`), and that account's listener does the change. Cooldowns are enforced by `utils.is_username_change_unlocked`.
- Channel IDs come in two forms: `channel_id` is the bare ID stored in the DB, and `Channel.v2_id` is the `-100…` form used in Telethon calls. `update_username_message_handler` converts between them.

### Domain enums
`bot/types.py` defines `LogType`, `LimitationType`, `LimitationAction`, `StatsViewsType`, and `UsernameChangeReason`. The mappings between them are in `bot/conversions.py`. Add new limitation kinds in both places.

### Async + Django ORM
Handlers use Django's async ORM (`aget`, `asave`, `async for`). The comment in `run_until_disconnected` notes one exception: the **first** DB access in a process must go through `channels.db.database_sync_to_async` so stale connections are closed. Some sync-only paths, like `.get` with `select_related` and `.save` in event handlers, use the same wrapper.

### Admin and i18n
- Admin classes live in `bot/admin/`, one per model. The menu grouping comes from `ADMIN_REORDER` in `app/settings.py` (django-modeladmin-reorder). `templates/admin/base_site.html` and `staticfiles/admin/js/limitation.js` customize the admin.
- Verbose names and labels are gettext **message IDs** (e.g. `_('a_userbots')`, `_('created_utc')`), not English text. Real strings live in `.po` files for `en` and `ru`: `locale/` (project) and `bot/locale/`. After adding a msgid, run `makemessages -l en -l ru`, fill in both `.po` files, then `compilemessages`.
- `bot/management/commands/makemessages.py` overrides Django's command. It builds two domains: `django`, which skips `handlers/`, and `bot`, which covers only `bot/handlers` and adds the `bgettext` keyword.

## Known rough edges
- `bot/session.py` (a DB-backed Telethon session, `AppSession`) is unfinished and not wired in. It refers to `models.UBUpdateState` and session fields (`dc_id`, `auth_key`, …) that don't exist yet. Sessions currently use `StringSession`.
