# TgPostsGuardian

TgPostsGuardian guards Telegram channels using a pool of ordinary Telegram **user accounts** ("userbots"), not the Bot API. For every channel you add, it can:

- delete posts that go over a view limit (total views, or views gained within a time window),
- change the channel's public @username when too many posts were deleted in a day, or when the channel's language or traffic-source statistics cross a limit,
- delete posts older than a set number of days,
- keep logs of every deletion and username change, plus daily view statistics.

Everything is configured in a web admin panel (Django admin, English and Russian).

## How it works

```
                 Django admin (tpg-app)
                          │  configure
                          ▼
                      PostgreSQL
                          ▲
        ┌─────────────────┼──────────────────┐
  listener session   worker session …   worker session …     one container each
   (per account)     (N per account)
```

- You add each Telegram account in the admin panel as a **userbot** (phone number, 2FA password, number of worker sessions).
- `manage.py init` logs each account in by showing a **QR code in the terminal**; no SMS or login codes are involved. That first session becomes the account's **listener**. The listener then logs in the account's extra **worker** sessions on its own.
- Every session runs in its own Docker container. `manage.py gencompose` writes a compose file with one service per session.
- **Workers** do the periodic work: joining channels, checking post views and statistics, deleting posts, deleting old posts. With *individual allocations* switched on in Settings, the channels are split evenly between the workers.
- **Listeners** don't poll. They handle requests sent to them as Telegram messages, most importantly changing the username of a channel their account owns (workers ask the owning account's listener to do it).

## Requirements

- Docker with the Compose plugin.
- A PostgreSQL database. It isn't part of the compose files. The containers can reach a database on the Docker host as `host.docker.internal`.
- A Telegram `API_ID` and `API_HASH` from <https://my.telegram.org>.
- The Telegram accounts you'll use as userbots, with the Telegram app logged in on a phone, to scan the QR codes.

## Configuration

Copy `.env.example` to `.env` in the project root and fill it in. It's read at startup. In production it's copied into the image at build time, so create it before building.

| Variable | Meaning |
|---|---|
| `API_ID`, `API_HASH` | Telegram API credentials. |
| `POSTGRESQL_HOST`, `POSTGRESQL_PORT`, `POSTGRESQL_USER`, `POSTGRESQL_PASSWORD`, `POSTGRESQL_DB` | Database connection. |
| `WEBHOOK_DOMAIN` | Domain the admin panel is served on (used for allowed hosts and CSRF). |
| `BOT_ADMINS` | Comma-separated Telegram user IDs. Required; must not be empty. |
| `SECRET_KEY` | Django secret key. |
| `LOG_LEVEL` | Optional. `DEBUG` also turns on Django debug mode. The dev image sets `DEBUG`, production `WARNING`. |

## First-time setup

The commands below are for development. For production, see [Production](#production), which uses the same steps with different files.

**1. Start the admin container.**

```shell
docker compose -f docker-compose.base.dev.yml up -d --build
docker exec -it tpg-app sh setup.sh          # translations and static files
docker exec -it tpg-app uv run manage.py migrate
docker exec -it tpg-app uv run manage.py createsuperuser
```

The admin panel is now at <http://localhost:8000>.

**2. Configure it in the admin panel.**

- **UserBots configs:** add each account (phone number, 2FA password if it has one, number of worker instances).
- **Settings:**
  - *Userbots chat invite*: invite hash of a group shared by all userbot accounts. Each session joins it on startup if its account isn't a member yet. If the group requires admin approval, approve the join requests in Telegram.
  - *Chatlist invite*: slug of a chat folder link containing the channels to guard. Workers join every channel in it.
  - *Archive channel ID*: the channel posts are copied from, if you use post publishing.
  - Check intervals and username-change options.
- **Channels:** add the channels to guard (by ID) and attach **Limitations** to them. The account that publicly administers a channel is detected as its owner automatically.

**3. Log the accounts in.**

```shell
docker exec -it tpg-app uv run manage.py init
```

For every account that isn't logged in yet, a QR code is printed. On the phone, open Telegram → **Settings → Devices → Link Desktop Device** and scan it. Codes expire after about 30 seconds and a new one is printed automatically. If the account has a 2FA password and none is saved in its config, you're asked to type it. Scanning with an account whose phone number doesn't match the config is rejected.

**4. Start the userbot containers.**

```shell
docker exec -it tpg-app uv run manage.py gencompose
docker compose -f docker-compose.gen.dev.yml up -d --build
```

`gencompose` must run *after* `init`, because it creates one service per session that exists. The generated file also contains the admin container, so from now on it replaces `docker-compose.base.dev.yml`.

## Production

Production uses `docker-compose.base.yml` and `Dockerfile`: the admin panel runs under uvicorn on port **8246**, and static files are written to `/srv/tg-posts-guardian/static` on the host. Put a reverse proxy in front that serves `/static/` from that folder and forwards everything else to port 8246.

```shell
mkdir -p /srv/tg-posts-guardian/static \
    && chown -R 10001:10001 /srv/tg-posts-guardian \
    && chmod -R 775 /srv/tg-posts-guardian

docker compose -f docker-compose.base.yml up -d --build
docker exec -it tpg-app uv run manage.py migrate
docker exec -it tpg-app sh -c "cp -r /app/static_build/* /app/static/"
docker exec -it tpg-app uv run manage.py createsuperuser
```

Then configure the admin panel (step 2 above) and continue:

```shell
docker exec -it tpg-app uv run manage.py init
docker exec -it tpg-app uv run manage.py gencompose
docker cp tpg-app:/app/docker-compose.gen.yml .
docker compose -f docker-compose.gen.yml up -d --build
```

The production container has no access to the project folder, so the generated file has to be copied out with `docker cp`.

## Day-to-day tasks

**Add an account or change its number of workers:** edit it in the admin panel, then run steps 3 and 4 again. Accounts and sessions that are already logged in are left as they are.

**Remove an account:** delete its config in the admin panel (or untick *Active* to keep its data but stop its containers), then:

```shell
docker exec -it tpg-app uv run manage.py init --skip-login
docker exec -it tpg-app uv run manage.py gencompose
docker compose -f docker-compose.gen.dev.yml up -d --remove-orphans
```

`init` removes the userbots of deleted configs. `--remove-orphans` stops the containers of sessions that are no longer in the generated file.

**A session was logged out** (for example, terminated from the phone): its container logs `… is not authorized, log in again with manage.py init` and stops. Run `manage.py init` to scan a new QR code, then restart the containers.

**Drop accounts that can't be logged in:**

```shell
docker exec -it tpg-app uv run manage.py init --skip-login --remove-skipped
```

`--skip-login` shows no QR codes and skips every account that isn't logged in. `--remove-skipped` deletes those accounts' userbots.

**Check what a session is doing:** services in the generated file are named `<session id>_<phone>`:

```shell
docker compose -f docker-compose.gen.dev.yml logs -f <session id>_<phone>
```
