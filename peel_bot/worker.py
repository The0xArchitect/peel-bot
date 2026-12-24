"""Run one conversion job. Cloud Tasks calls this and tries again if it fails."""

import asyncio
import contextlib
import logging
import tempfile
import time
from html import escape
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import BufferedInputFile

from . import pack
from .config import Config
from .db import MAX_ATTEMPTS, Database, Job, SavedPack
from .jobs import Converter
from .messages import say, send_pack, summary, too_few

log = logging.getLogger(__name__)

PROGRESS_SECONDS = 2.5
HEARTBEAT_SECONDS = 20


async def run_job(bot: Bot, db: Database, settings: Config, job_id: int) -> None:
    """Raises if the job should be tried again."""
    job = await db.claim_job(job_id)
    if job is None:
        log.info("job %d has nothing left to do", job_id)
        return
    name = f"<b>{escape(job.title)}</b>"

    async def status(text: str) -> None:
        await say(bot, job.chat_id, job.status_message_id, text)

    if job.attempts > MAX_ATTEMPTS:
        # Only reached when a worker died without a word, such as by running out of memory.
        await db.fail(job.id, "the worker stopped every time")
        await status(f"{name}: this one keeps failing, sorry.")
        return

    log.info("job %d: %d stickers, attempt %d", job.id, len(job.stickers), job.attempts)
    try:
        async with beating(db, job.id):
            await convert_and_send(bot, db, settings, job)
    except pack.TooFewStickers:
        await db.fail(job.id, "too few usable stickers")
        await status(too_few(job.title))
    except TelegramForbiddenError:
        await db.fail(job.id, "the user blocked the bot")
    except Exception as error:
        log.exception("job %d failed", job.id)
        reason = f"{type(error).__name__}: {error}"
        if job.attempts >= MAX_ATTEMPTS:
            await db.fail(job.id, reason)
            await status(f"{name}: something went wrong, sorry. Please try again later.")
            return
        await db.requeue(job.id, reason)
        await status(f"{name}: that didn't work, trying again soon…")
        raise


async def convert_and_send(bot: Bot, db: Database, settings: Config, job: Job) -> None:
    name = f"<b>{escape(job.title)}</b>"
    last = time.monotonic()

    async def progress(done: int, total: int) -> None:
        nonlocal last
        if done < total and time.monotonic() - last >= PROGRESS_SECONDS:
            last = time.monotonic()
            await say(bot, job.chat_id, job.status_message_id, f"{name}: converted {done} of {total}")

    async def download(file_id: str, target: Path) -> None:
        await bot.download(file_id, target)

    with tempfile.TemporaryDirectory() as folder:
        result = await Converter(Path(folder), download).run(
            job.source, job.title, settings.publisher, job.stickers, progress)
    await say(bot, job.chat_id, job.status_message_id, f"{name}: sending…")

    saved = []
    for number, item in enumerate(result.packs, 1):
        if number <= job.delivered:
            continue  # sent by an earlier attempt
        sent = await send_pack(
            bot, job.chat_id, item.title, item.count, item.animated, BufferedInputFile(item.data, item.filename))
        await db.delivered(job.id, number)
        saved.append(SavedPack(item.title, sent.document.file_id, item.count, item.animated, len(item.data)))

    # Keep only complete, flawless results: the next request may well do better.
    if len(saved) == len(result.packs) and not result.failed:
        await db.save_packs(job.source, job.source_hash, saved)
    await db.finish(job.id, len(result.packs), len(result.failed))
    counts = [SavedPack(p.title, "", p.count, p.animated, len(p.data)) for p in result.packs]
    await say(bot, job.chat_id, job.status_message_id, summary(job.title, counts, result.failed))
    log.info("job %d done: %d packs, %d skipped", job.id, len(result.packs), len(result.failed))


@contextlib.asynccontextmanager
async def beating(db: Database, job_id: int):
    """Keep the job marked as alive, and count the time it takes."""
    last = time.monotonic()

    async def beat() -> None:
        nonlocal last
        now = time.monotonic()
        spent, last = now - last, now
        await db.heartbeat(job_id, spent)

    async def loop() -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            try:
                await beat()
            except Exception:
                log.warning("missed a heartbeat for job %d", job_id, exc_info=True)

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        with contextlib.suppress(Exception):
            await beat()
