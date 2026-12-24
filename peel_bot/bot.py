"""The Telegram side: receive stickers and links, reply with .wastickers files."""

import asyncio
import json
import logging
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from html import escape
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramUnauthorizedError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand, BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, TelegramObject,
)
from aiogram.types import Sticker as TelegramSticker
from aiogram.utils.token import TokenValidationError
from magic_filter import RegexpMode

from . import config, pack
from .jobs import Converter, Sticker, keep_trying

log = logging.getLogger(__name__)
router = Router()

SET_LINK = re.compile(r"(?:t|telegram)\.me/addstickers/([A-Za-z0-9_]+)")
EMOJI_LINK = re.compile(r"(?:t|telegram)\.me/addemoji/")
PROGRESS_SECONDS = 2.5
UPLOAD_SECONDS = 300

HELP = (
    "Send me a sticker, or a <code>t.me/addstickers/…</code> link, and I'll turn it into a WhatsApp pack.\n\n"
    "<b>Whole pack:</b> send any sticker from it and tap <i>Convert whole pack</i>.\n"
    "<b>Favourites only:</b> tap <i>Add to my collection</i> on each one, then send <code>/done Pack name</code>.\n\n"
    "You get back a file. Tap it and open it with Peel.\n\n"
    "/collection shows what you've collected, /clear empties it."
)


class Collections:
    """Stickers picked one by one, kept on disk so a restart doesn't lose them."""

    def __init__(self, folder: Path):
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)

    def path(self, user: int) -> Path:
        return self.folder / f"collection-{user}.json"

    def get(self, user: int) -> list[Sticker]:
        path = self.path(user)
        return [Sticker(**s) for s in json.loads(path.read_text())] if path.exists() else []

    def add(self, user: int, sticker: Sticker) -> bool:
        stickers = self.get(user)
        if any(s.unique_id == sticker.unique_id for s in stickers):
            return False
        partial = self.path(user).with_suffix(".part")
        partial.write_text(json.dumps([vars(s) for s in [*stickers, sticker]]))
        partial.replace(self.path(user))
        return True

    def clear(self, user: int) -> None:
        self.path(user).unlink(missing_ok=True)


class OnlyOwner:
    """Drop updates from anyone not listed, telling them their id so the owner can list themselves."""

    def __init__(self, allowed: frozenset[int]):
        self.allowed = allowed

    async def __call__(self, handler: Callable[..., Awaitable], event: TelegramObject, data: dict):
        user = data.get("event_from_user")
        if user and user.id in self.allowed:
            return await handler(event, data)
        if user:
            log.info("ignored user %s, who is not in ALLOWED_USER_IDS", user.id)
        if user and isinstance(event, Message) and event.chat.type == "private":
            await event.answer(
                f"This bot is private. Your Telegram id is <code>{user.id}</code>.\n"
                "If it's your bot, add that to ALLOWED_USER_IDS in .env and restart it."
            )
        return None


def to_sticker(sticker: TelegramSticker) -> Sticker:
    kind = "tgs" if sticker.is_animated else "webm" if sticker.is_video else "static"
    return Sticker(sticker.file_id, sticker.file_unique_id, kind, sticker.emoji or "")


@router.message(CommandStart())
@router.message(Command("help"))
async def on_help(message: Message) -> None:
    await message.answer(HELP)


@router.message(F.sticker)
async def on_sticker(message: Message) -> None:
    sticker = message.sticker
    log.info("got a %s sticker from set %s", to_sticker(sticker).kind, sticker.set_name)
    if sticker.type == "custom_emoji":
        await message.reply("That's a custom emoji. I can only convert stickers.")
        return
    buttons = [[InlineKeyboardButton(text="Add to my collection", callback_data="collect")]]
    if sticker.set_name:
        buttons.insert(0, [InlineKeyboardButton(text="Convert whole pack", callback_data="pack")])
    # The buttons find the sticker again through this reply.
    await message.reply("What should I do with it?", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.in_({"pack", "collect"}))
async def on_button(query: CallbackQuery, bot: Bot, **data) -> None:
    log.info("button pressed: %s", query.data)
    replied = getattr(query.message, "reply_to_message", None)
    if not replied or not replied.sticker:
        await query.answer("I can't find that sticker any more. Please send it again.", show_alert=True)
        return
    if query.data == "pack":
        await query.answer()
        await query.message.edit_reply_markup(reply_markup=None)
        await convert_set(query.message, bot, replied.sticker.set_name, **data)
        return
    collections: Collections = data["collections"]
    added = collections.add(query.from_user.id, to_sticker(replied.sticker))
    count = len(collections.get(query.from_user.id))
    await query.answer("Added" if added else "Already in your collection")
    hint = (
        "Send <code>/done Pack name</code> when you're ready." if count >= pack.MIN_STICKERS
        else f"WhatsApp needs at least {pack.MIN_STICKERS}."
    )
    await say(query.message, f"In your collection ({count} so far). {hint}")


@router.message(F.text.regexp(SET_LINK, mode=RegexpMode.SEARCH) | F.caption.regexp(SET_LINK, mode=RegexpMode.SEARCH))
async def on_link(message: Message, bot: Bot, **data) -> None:
    await convert_set(message, bot, SET_LINK.search(message.text or message.caption)[1], **data)


@router.message(F.text.regexp(EMOJI_LINK, mode=RegexpMode.SEARCH))
async def on_emoji_link(message: Message) -> None:
    await message.answer("That's a custom emoji pack. I can only convert sticker packs.")


@router.message(Command("collection"))
async def on_collection(message: Message, collections: Collections) -> None:
    count = len(collections.get(message.from_user.id))
    await message.answer(f"Your collection has {count} sticker{'' if count == 1 else 's'}.")


@router.message(Command("clear"))
async def on_clear(message: Message, collections: Collections) -> None:
    collections.clear(message.from_user.id)
    await message.answer("Collection emptied.")


@router.message(Command("done"))
async def on_done(message: Message, command: CommandObject, collections: Collections, **data) -> None:
    stickers = collections.get(message.from_user.id)
    if len(stickers) < pack.MIN_STICKERS:
        await message.answer(
            f"WhatsApp needs at least {pack.MIN_STICKERS} stickers in a pack and you've collected {len(stickers)}."
        )
        return
    title = (command.args or "").strip() or "My stickers"
    if await deliver(message, f"mine-{title}", title, stickers, **data):
        collections.clear(message.from_user.id)


@router.message()
async def on_other(message: Message) -> None:
    await message.answer(HELP)


async def convert_set(message: Message, bot: Bot, name: str, **data) -> None:
    try:
        found = await bot.get_sticker_set(name)
    except TelegramBadRequest:
        await message.answer("Telegram says that sticker pack doesn't exist.")
        return
    if found.sticker_type == "custom_emoji":
        await message.answer("That's a custom emoji pack. I can only convert sticker packs.")
        return
    await deliver(message, found.name, found.title, [to_sticker(s) for s in found.stickers], **data)


async def deliver(
    message: Message, source: str, title: str, stickers: list[Sticker],
    converter: Converter, settings: config.Config, busy: asyncio.Lock, **_,
) -> bool:
    """Convert and send. True if at least one pack was sent."""
    name = f"<b>{escape(title)}</b>"
    status = await message.answer(f"{name}: waiting for the current job…" if busy.locked() else f"{name}: starting…")
    async with busy:
        log.info("converting %s: %d stickers", source, len(stickers))
        started = last = time.monotonic()

        async def progress(done: int, total: int) -> None:
            nonlocal last
            if done < total and time.monotonic() - last >= PROGRESS_SECONDS:
                last = time.monotonic()
                await say(status, f"{name}: converted {done} of {total}")

        try:
            result = await converter.run(source, title, settings.publisher, stickers, progress)
        except pack.TooFewStickers:
            await say(status, (
                f"{name} has fewer than {pack.MIN_STICKERS} usable stickers, and WhatsApp needs at least "
                f"{pack.MIN_STICKERS}. Add them to your collection and combine them with others instead."
            ))
            return False
        except Exception:
            log.exception("converting %s failed", source)
            await say(status, f"{name}: something went wrong. The details are in the bot's log.")
            return False

        log.info("converted %s in %.0fs: %d packs, %d failed", source, time.monotonic() - started,
                 len(result.packs), len(result.failed))
        await say(status, f"{name}: sending…")
        for item in result.packs:
            kind = "animated" if item.animated else "static"
            try:
                await send(message, item, f"<b>{escape(item.title)}</b>\n{item.count} {kind} stickers. Tap to open in Peel.")
            except TelegramAPIError:
                log.exception("sending %s failed", item.filename)
                await say(status, f"{name}: I converted it but couldn't send it. Try again, the next run will be quick.")
                return False
        await say(status, summary(name, result.packs, result.failed))
        return True


async def send(message: Message, item: pack.PackFile, caption: str) -> None:
    async def upload() -> None:
        sent = await message.answer_document(
            BufferedInputFile(item.data, item.filename), caption=caption,
            disable_content_type_detection=True, request_timeout=UPLOAD_SECONDS,
        )
        # Android chooses which apps can open the file by this type.
        log.info("sent %s (%d KB) as %s", item.filename, len(item.data) // 1024,
                 sent.document.mime_type if sent.document else "unknown")

    await keep_trying(upload)


def summary(name: str, packs: list[pack.PackFile], failed: list[tuple[int, Sticker, str]]) -> str:
    text = f"{name}: done, {sum(p.count for p in packs)} stickers in {len(packs)} pack{'' if len(packs) == 1 else 's'}."
    if failed:
        shown = ", ".join(f"#{position} {sticker.emoji}".strip() for position, sticker, _ in failed[:20])
        text += f"\n\nSkipped {len(failed)} I couldn't convert: {shown}"
    return text


async def say(message: Message, text: str) -> None:
    """Edit a status message. Failing to is never worth stopping a conversion for."""
    try:
        await message.edit_text(text)
    except TelegramAPIError as error:
        log.debug("could not update status: %s", error)


def dispatcher(settings: config.Config, converter: Converter) -> Dispatcher:
    result = Dispatcher(
        settings=settings, converter=converter, collections=Collections(settings.data), busy=asyncio.Lock()
    )
    guard = OnlyOwner(settings.allowed)
    result.message.outer_middleware(guard)
    result.callback_query.outer_middleware(guard)
    result.include_router(router)
    return result


async def run() -> None:
    settings = config.load()
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise SystemExit(f"{tool} is missing. Install it with: brew install ffmpeg")
    if not settings.allowed:
        log.warning("ALLOWED_USER_IDS is empty, so nobody can use the bot yet. Message it to learn your id.")
    async with Bot(settings.token, default=DefaultBotProperties(parse_mode="HTML")) as bot:
        async def download(file_id: str, target: Path) -> None:
            await bot.download(file_id, target)

        await bot.set_my_commands([
            BotCommand(command="done", description="Turn my collection into a pack: /done Name"),
            BotCommand(command="collection", description="Show how many stickers I've collected"),
            BotCommand(command="clear", description="Empty my collection"),
            BotCommand(command="help", description="How this works"),
        ])
        me = await bot.me()
        log.info("Running as @%s. Press Ctrl+C to stop.", me.username)
        await dispatcher(settings, Converter(settings.data, download)).start_polling(bot)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except (TelegramUnauthorizedError, TokenValidationError):
        raise SystemExit("Telegram rejected BOT_TOKEN. Check it against the one @BotFather gave you.") from None


if __name__ == "__main__":
    main()
