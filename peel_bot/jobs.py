"""Download, convert and package a list of stickers."""

import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiohttp import ClientError

from . import convert, pack

log = logging.getLogger(__name__)

WORKERS = 4
TIMEOUT_SECONDS = 120
TRIES = 5
PASSING_PROBLEMS = (TelegramNetworkError, TelegramRetryAfter, TelegramServerError, ClientError, TimeoutError)


@dataclass(frozen=True)
class Sticker:
    file_id: str
    unique_id: str
    kind: str  # static, tgs or webm
    emoji: str


@dataclass(frozen=True)
class Result:
    packs: list[pack.PackFile]
    failed: list[tuple[int, Sticker, str]]  # position from 1, sticker, reason


Download = Callable[[str, Path], Awaitable[None]]
Progress = Callable[[int, int], Awaitable[None]]


async def keep_trying(action: Callable[[], Awaitable[None]], first_wait: float = 1.0) -> None:
    """Repeat an action that failed for a reason that usually passes, such as a dropped connection."""
    for attempt in range(TRIES):
        try:
            return await action()
        except PASSING_PROBLEMS as error:
            if attempt == TRIES - 1:
                raise
            wait = max(first_wait * 2**attempt, getattr(error, "retry_after", 0))
            log.info("retrying in %.0fs: %s", wait, error)
            await asyncio.sleep(wait)


class Converter:
    def __init__(self, data: Path, download: Download):
        self.cache = data / "cache"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.download = download
        self.slots = asyncio.Semaphore(WORKERS)

    async def run(self, source: str, title: str, publisher: str, stickers: list[Sticker], progress: Progress) -> Result:
        done = 0

        async def one(sticker: Sticker) -> Path | Exception:
            nonlocal done
            try:
                return await self.webp(sticker)
            except Exception as error:
                log.warning("sticker %s failed: %s", sticker.unique_id, error)
                return error
            finally:
                done += 1
                await progress(done, len(stickers))

        results = await asyncio.gather(*map(one, stickers))
        failed = [(i, s, str(r)) for i, (s, r) in enumerate(zip(stickers, results), 1) if isinstance(r, Exception)]
        good = [(s, r) for s, r in zip(stickers, results) if isinstance(r, Path)]

        groups = pack.plan([s.kind != "static" for s, _ in good])
        titles = pack.pack_titles(title, groups)
        numbers = {True: 0, False: 0}
        packs = []
        for group, name in zip(groups, titles):
            numbers[group.animated] += 1
            paths = await asyncio.gather(*(
                self.webp(good[i][0], animate=group.animated and good[i][0].kind == "static") for i in group.members
            ))
            entries = [(path.read_bytes(), good[i][0].emoji) for i, path in zip(group.members, paths)]
            identifier = pack.pack_id(source, group, numbers[group.animated])
            packs.append(await asyncio.to_thread(pack.build, identifier, name, publisher, group.animated, entries))
        return Result(packs, failed)

    async def webp(self, sticker: Sticker, animate: bool = False) -> Path:
        suffix = "-animated" if animate else ""
        target = self.cache / f"{sticker.unique_id}-v{convert.VERSION}{suffix}.webp"
        async with self.slots:
            if target.exists():
                return target
            source = self.cache / f"{sticker.unique_id}{suffix}.{sticker.kind}"
            try:
                await keep_trying(lambda: self.download(sticker.file_id, source))
                await self.convert(sticker.kind, source, target, animate)
            finally:
                source.unlink(missing_ok=True)
        return target

    async def convert(self, kind: str, source: Path, target: Path, animate: bool) -> None:
        # A separate process, because native decoders can crash or hang on a bad file.
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "peel_bot.convert", kind, str(source), str(target), *(["--animate"] if animate else []),
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), TIMEOUT_SECONDS)
        except BaseException as error:
            if process.returncode is None:
                process.kill()
                await process.wait()
            if isinstance(error, TimeoutError):
                raise convert.ConversionError("took too long") from None
            raise
        if process.returncode < 0:
            raise convert.ConversionError("the decoder crashed on this file")
        if process.returncode:
            raise convert.ConversionError(stderr.decode(errors="replace").strip() or "unknown error")
