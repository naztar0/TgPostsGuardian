import logging
import asyncio
import getpass
import sys
from datetime import datetime, timezone
import segno
from telethon import TelegramClient, types, events
from telethon.sessions import StringSession
from telethon.tl.types import UpdateLoginToken
from telethon.tl.types.auth import LoginToken, LoginTokenSuccess, LoginTokenMigrateTo
from telethon.tl.functions.auth import ExportLoginTokenRequest, AcceptLoginTokenRequest, ImportLoginTokenRequest
from telethon.errors.rpcerrorlist import SessionPasswordNeededError
from django.conf import settings
from bot import models
from bot.types import SessionMode

# How many QR codes to show (each lives ~30 s) before giving up on an account
QR_LOGIN_ATTEMPTS = 10


class SkipLogin(Exception): pass
class PhoneMismatch(Exception): pass


def _digits(phone: str | None) -> str:
    return ''.join(c for c in phone or '' if c.isdigit())


def _new_client(authorization: str | None) -> TelegramClient:
    # receive_updates is required: login tokens are confirmed through UpdateLoginToken
    return TelegramClient(StringSession(authorization), settings.API_ID, settings.API_HASH, receive_updates=True)


def print_qr(url: str, phone_number: str):
    print(f'\nLog in {phone_number}: Telegram app -> Settings -> Devices -> Link Desktop Device, then scan:\n')
    qr = segno.make(url, error='l')
    try:
        # Compact mode draws two rows per line with Unicode half blocks
        '▀▄█'.encode(sys.stdout.encoding or 'ascii')
        qr.terminal(compact=True)
    except UnicodeEncodeError:
        qr.terminal()
    print(f'\n{url}\n', flush=True)


async def sign_in_with_password(client: TelegramClient, config: models.UserBotConfig) -> types.User:
    password = config.password or getpass.getpass(f'2FA password for {config.phone_number}: ')
    return await client.sign_in(password=password)


async def qr_login(client: TelegramClient, config: models.UserBotConfig) -> types.User:
    """Log `client` in by showing QR codes in the terminal until one is scanned."""
    await client.connect()
    qr = await client.qr_login()

    for _ in range(QR_LOGIN_ATTEMPTS):
        print_qr(qr.url, config.phone_number)
        try:
            user = await qr.wait()
            break
        except asyncio.TimeoutError:
            logging.warning('QR code expired, generating a new one')
            await qr.recreate()
        except SessionPasswordNeededError:
            user = await sign_in_with_password(client, config)
            break
    else:
        logging.warning(f'No QR code was scanned for {config.phone_number}')
        raise SkipLogin()

    if user.phone and _digits(user.phone) != _digits(config.phone_number):
        # Someone scanned with a different account: drop that authorization again
        await client.log_out()
        raise PhoneMismatch(f'Scanned with +{user.phone}, expected {config.phone_number}')

    logging.warning(f'Logged in {config.phone_number} via QR code')
    return user


def update_login_token_handler(
        event: asyncio.Event,
        client: TelegramClient,
        config: models.UserBotConfig,
        session: models.UserBotSession
):
    # noinspection PyProtectedMember
    async def handle(_event: UpdateLoginToken):
        logging.info(f'Received login token')
        try:
            response = await client(ExportLoginTokenRequest(settings.API_ID, settings.API_HASH, []))
            if isinstance(response, LoginTokenMigrateTo):
                await client._switch_dc(response.dc_id)
                response = await client(ImportLoginTokenRequest(response.token))
            if isinstance(response, LoginTokenSuccess):
                logging.warning(f'Login token successfully accepted')
                await client._on_login(response.authorization.user)
                session.authorization = client.session.save()
                await session.asave()
        except SessionPasswordNeededError:
            await sign_in_with_password(client, config)
            logging.warning(f'Login with password successful')
            session.authorization = client.session.save()
            await session.asave()
        finally:
            event.set()
    return handle


async def login_worker(
        listener_client: TelegramClient,
        config: models.UserBotConfig,
        session: models.UserBotSession
):
    """Authorize a worker session by having the (already logged-in) listener accept its login token."""
    client = _new_client(session.authorization)
    try:
        await client.connect()
        if await client.is_user_authorized():
            return

        event = asyncio.Event()
        client.add_event_handler(
            update_login_token_handler(event, client, config, session),
            events.Raw(types.UpdateLoginToken)
        )
        login_token: LoginToken = await client(ExportLoginTokenRequest(settings.API_ID, settings.API_HASH, []))
        timeout = (login_token.expires - datetime.now(tz=timezone.utc)).total_seconds()
        await listener_client(AcceptLoginTokenRequest(login_token.token))
        await asyncio.wait_for(event.wait(), timeout)

        if not await client.is_user_authorized():
            logging.error(f'Worker session {session.id} of {config.phone_number} was not authorized')
    finally:
        # noinspection PyUnresolvedReferences
        await client.disconnect()


async def init_instances(config: models.UserBotConfig, skip_login: bool, remove_skipped: bool):
    session = await models.UserBotSession.objects \
        .filter(userbot__phone_number=config.phone_number) \
        .order_by('id') \
        .select_related('userbot') \
        .afirst()

    listener_client = _new_client(session.authorization if session else None)
    try:
        await listener_client.connect()

        if not await listener_client.is_user_authorized():
            if skip_login:
                raise SkipLogin()
            await qr_login(listener_client, config)

        user: types.User = await listener_client.get_me()
        userbot, _ = await models.UserBot.objects.aupdate_or_create(
            user_id=user.id,
            defaults={
                'username': user.username,
                'first_name': user.first_name,
                'last_name': user.last_name,
                'phone_number': config.phone_number,
            }
        )

        authorization = listener_client.session.save()
        if not session:
            session = await models.UserBotSession.objects.acreate(
                mode=SessionMode.LISTENER,
                userbot=userbot,
                authorization=authorization
            )
        elif session.authorization != authorization:
            session.authorization = authorization
            await session.asave()

        sessions: list[models.UserBotSession | None] = [
            x async for x in
            models.UserBotSession.objects.filter(userbot__phone_number=config.phone_number).order_by('id').all()
        ][1:]

        sessions.extend([None] * (config.worker_instances - len(sessions)))

        for worker_session in sessions:
            if worker_session is None:
                worker_session = await models.UserBotSession.objects.acreate(mode=SessionMode.WORKER, userbot=userbot)
            await login_worker(listener_client, config, worker_session)
    except SkipLogin:
        if remove_skipped:
            await models.UserBot.objects.filter(phone_number=config.phone_number).adelete()
        raise
    finally:
        # noinspection PyUnresolvedReferences
        await listener_client.disconnect()
