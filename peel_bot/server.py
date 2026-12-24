"""The two web services, both from this image:

    peel-bot web       public: takes Telegram's webhook and answers quickly
    peel-bot worker    private: Cloud Tasks calls it to run conversions
    peel-bot register URL    point Telegram's webhook at URL
"""

import asyncio
import logging
import os
import sys

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.webhook.aiohttp_server import SimpleRequestHandler
from aiohttp import web

from . import bot as handlers
from .config import Config, load, read_env
from .db import Busy, Database
from .tasks import CloudTasks
from .worker import run_job

log = logging.getLogger(__name__)


async def health(_: web.Request) -> web.Response:
    return web.Response(text="ok")


def make_web(settings: Config, bot: Bot, db: Database, queue: handlers.Queue) -> web.Application:
    app = web.Application()
    app.router.add_get("/", health)
    # Not in the background: Cloud Run gives us no CPU once we have replied.
    SimpleRequestHandler(
        handlers.make_dispatcher(settings, db, queue), bot, handle_in_background=False, secret_token=settings.webhook_secret,
    ).register(app, path="/webhook")
    return app


def make_worker(settings: Config, bot: Bot, db: Database) -> web.Application:
    async def job(request: web.Request) -> web.Response:
        try:
            await run_job(bot, db, settings, int(request.match_info["id"]))
        except Busy:
            return web.Response(status=503, text="another worker has this job")
        except Exception as error:
            return web.Response(status=500, text=type(error).__name__)
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_post(r"/jobs/{id:\d+}", job)
    return app


async def serve(role: str) -> web.Application:
    settings = load()
    db = await Database.connect(settings.database_url)
    bot = make_bot(settings)
    if role == "web":
        app = make_web(settings, bot, db, CloudTasks(settings.queue, settings.worker_url, settings.service_account))
    else:
        app = make_worker(settings, bot, db)

    async def close(_: web.Application) -> None:
        await bot.session.close()
        await db.close()

    app.on_cleanup.append(close)
    return app


def make_bot(settings: Config) -> Bot:
    return Bot(settings.token, default=DefaultBotProperties(parse_mode="HTML"))


async def register(url: str) -> None:
    settings = load()
    admin = read_env().get("ADMIN_USER_ID")
    async with make_bot(settings) as bot:
        await handlers.register(bot, settings, url.rstrip("/"), [int(admin)] if admin else [])
        info = await bot.get_webhook_info()
        print(f"@{(await bot.me()).username} webhook:", info.url, "| waiting updates:", info.pending_update_count)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    match sys.argv[1:]:
        case ["web" | "worker" as role]:
            web.run_app(serve(role), port=int(os.environ.get("PORT", 8080)), print=None)
        case ["register", url]:
            asyncio.run(register(url))
        case _:
            raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
