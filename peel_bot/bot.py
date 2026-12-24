"""What the bot does with each message and button."""

import logging
import re
from collections.abc import Awaitable, Callable
from html import escape
from typing import Protocol

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand, BotCommandScopeChat, CallbackQuery, ErrorEvent, InlineKeyboardButton, InlineKeyboardMarkup, Message,
    TelegramObject,
)
from aiogram.types import Sticker as TelegramSticker
from magic_filter import RegexpMode

from . import pack
from .config import Config
from .db import SETTINGS, Database, User
from .jobs import Sticker, source_hash
from .messages import say, send_pack, summary, too_few

log = logging.getLogger(__name__)

SET_LINK = re.compile(r"(?:t|telegram)\.me/addstickers/([A-Za-z0-9_]+)")
EMOJI_LINK = re.compile(r"(?:t|telegram)\.me/addemoji/")

HELP = (
    "Send me a sticker, or a <code>t.me/addstickers/…</code> link, and I'll turn it into a WhatsApp pack.\n\n"
    "<b>Whole pack:</b> send any sticker from it and tap <i>Convert whole pack</i>.\n"
    "<b>Favourites only:</b> tap <i>Add to my collection</i> on each one, then send <code>/done Pack name</code>.\n\n"
    "You get back a file. Tap it and open it with the Peel app, which adds it to WhatsApp. "
    "Send /app to get Peel for Android.\n\n"
    "/collection shows what you've collected, /clear empties it."
)
ADMIN_HELP = (
    "<b>Admin</b>\n"
    "/stats: usage so far\n"
    "/setapp: send it as the caption of an APK, or as a reply to one, to change what /app sends\n"
    "/block and /unblock, followed by a user id\n"
    "/set daily_limit 10: conversions per person per day\n"
    "/set monthly_worker_seconds 36000: total conversion time per month"
)
COMMANDS = [
    BotCommand(command="app", description="Get the Peel app for Android"),
    BotCommand(command="done", description="Turn my collection into a pack: /done Name"),
    BotCommand(command="collection", description="Show how many stickers I've collected"),
    BotCommand(command="clear", description="Empty my collection"),
    BotCommand(command="help", description="How this works"),
]
ADMIN_COMMANDS = [
    *COMMANDS,
    BotCommand(command="stats", description="Usage so far"),
    BotCommand(command="setapp", description="Reply to an APK to make it the one /app sends"),
    BotCommand(command="set", description="Change a limit: /set daily_limit 10"),
    BotCommand(command="block", description="Block a user id"),
    BotCommand(command="unblock", description="Unblock a user id"),
]


class Queue(Protocol):
    async def enqueue(self, job_id: int) -> None: ...


class Access:
    """Note who is here, and stop people who are blocked. Everyone else may use the bot."""

    def __init__(self, db: Database):
        self.db = db

    async def __call__(self, handler: Callable[..., Awaitable], event: TelegramObject, data: dict):
        sender = data.get("event_from_user")
        if not sender or sender.is_bot:
            return None
        user = await self.db.seen(sender.id, sender.username)
        if user.blocked:
            log.info("ignored blocked user %d", user.id)
            return None
        data["user"] = user
        return await handler(event, data)


def is_admin(_: TelegramObject, user: User) -> bool:
    return user.admin


def to_sticker(sticker: TelegramSticker) -> Sticker:
    kind = "tgs" if sticker.is_animated else "webm" if sticker.is_video else "static"
    return Sticker(sticker.file_id, sticker.file_unique_id, kind, sticker.emoji or "")


# Everyone


async def on_help(message: Message, user: User) -> None:
    await message.answer(f"{HELP}\n\n{ADMIN_HELP}" if user.admin else HELP)


async def on_app(message: Message, user: User, db: Database) -> None:
    file_id = await db.setting("app_file_id")
    if not file_id:
        await message.answer("The app isn't available here yet. Please try again later.")
        return
    await message.answer_document(file_id, caption=(
        "<b>Peel for Android</b>\n"
        "Tap the file to install it. Android will ask you to allow installs from Telegram the first time."
    ))
    await db.log(user.id, "app")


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


async def on_button(query: CallbackQuery, bot: Bot, user: User, db: Database, **data) -> None:
    replied = getattr(query.message, "reply_to_message", None)
    if not replied or not replied.sticker:
        await query.answer("I can't find that sticker any more. Please send it again.", show_alert=True)
        return
    if query.data == "pack":
        await query.answer()
        await convert_set(query.message, bot, replied.sticker.set_name, user=user, db=db, **data)
        return
    added = await db.collect(user.id, to_sticker(replied.sticker))
    count = await db.collection_size(user.id)
    await query.answer("Added" if added else "Already in your collection")
    hint = (
        "Send <code>/done Pack name</code> when you're ready." if count >= pack.MIN_STICKERS
        else f"WhatsApp needs at least {pack.MIN_STICKERS}."
    )
    await say(bot, query.message.chat.id, query.message.message_id, f"In your collection ({count} so far). {hint}")


async def on_link(message: Message, bot: Bot, **data) -> None:
    await convert_set(message, bot, SET_LINK.search(message.text or message.caption)[1], **data)


async def on_emoji_link(message: Message) -> None:
    await message.answer("That's a custom emoji pack. I can only convert sticker packs.")


async def on_collection(message: Message, user: User, db: Database) -> None:
    count = await db.collection_size(user.id)
    await message.answer(f"Your collection has {count} sticker{'' if count == 1 else 's'}.")


async def on_clear(message: Message, user: User, db: Database) -> None:
    await db.clear_collection(user.id)
    await message.answer("Collection emptied.")


async def on_done(message: Message, command: CommandObject, bot: Bot, user: User, db: Database, **data) -> None:
    stickers = await db.collection(user.id)
    if len(stickers) < pack.MIN_STICKERS:
        await message.answer(
            f"WhatsApp needs at least {pack.MIN_STICKERS} stickers in a pack and you've collected {len(stickers)}."
        )
        return
    title = (command.args or "").strip()[:pack.MAX_NAME] or "My stickers"
    if await request(message, bot, f"mine-{title}", title, stickers, user=user, db=db, **data):
        await db.clear_collection(user.id)


async def convert_set(message: Message, bot: Bot, name: str, **data) -> None:
    try:
        found = await bot.get_sticker_set(name)
    except TelegramBadRequest:
        await message.answer("Telegram says that sticker pack doesn't exist.")
        return
    if found.sticker_type == "custom_emoji":
        await message.answer("That's a custom emoji pack. I can only convert sticker packs.")
        return
    await request(message, bot, found.name, found.title, [to_sticker(s) for s in found.stickers], **data)


async def request(
    message: Message, bot: Bot, source: str, title: str, stickers: list[Sticker],
    user: User, db: Database, settings: Config, queue: Queue, **_,
) -> bool:
    """Send the finished packs if there are any, or queue a conversion. True if either happened."""
    name = f"<b>{escape(title)}</b>"
    if len(stickers) < pack.MIN_STICKERS:
        await message.answer(too_few(title))
        return False
    key = source_hash(source, title, settings.publisher, stickers)
    if await send_saved(message, bot, source, title, key, len(stickers), user, db):
        return True

    if not user.admin:
        limit = int(await db.setting("daily_limit"))
        if await db.conversions_today(user.id) >= limit:
            await message.answer(f"That's your {limit} conversions for today. Please come back tomorrow.")
            return False
        if await db.worker_seconds_this_month() >= int(await db.setting("monthly_worker_seconds")):
            await message.answer("I've used up this month's free conversion time. I'll be back on the 1st.")
            return False

    status = await message.answer(f"{name}: in the queue…")
    job_id = await db.create_job(user.id, message.chat.id, status.message_id, source, key, title, stickers)
    if job_id is None:
        await say(bot, message.chat.id, status.message_id, f"{name}: I'm already working on that one.")
        return False
    try:
        await queue.enqueue(job_id)
    except Exception as error:
        log.exception("could not queue job %d", job_id)
        await db.fail(job_id, f"not queued: {error}")
        await say(bot, message.chat.id, status.message_id, f"{name}: I couldn't start that. Please try again.")
        return False
    log.info("queued job %d: %d stickers", job_id, len(stickers))
    return True


async def send_saved(
    message: Message, bot: Bot, source: str, title: str, key: str, sticker_count: int, user: User, db: Database,
) -> bool:
    packs = await db.saved_packs(key)
    if not packs:
        return False
    try:
        for item in packs:
            await send_pack(bot, message.chat.id, item.title, item.sticker_count, item.animated, item.file_id)
    except TelegramBadRequest as error:
        log.warning("saved packs of %s no longer work: %s", source, error)
        await db.forget_packs(key)
        return False
    done = await message.answer(summary(title, packs, []))
    await db.log_cached(user.id, message.chat.id, done.message_id, source, key, title, sticker_count, len(packs))
    return True


# Admins


async def on_stats(message: Message, db: Database) -> None:
    s = await db.stats()
    limit = int(await db.setting("monthly_worker_seconds"))
    lines = [
        "<b>Usage</b>",
        f"People: {s['users']}, {s['active_users']} active this week, {s['blocked_users']} blocked",
        f"Conversions: {s['conversions']} done, {s['failed']} failed, {s['active_jobs']} in progress",
        f"Sent again without converting: {s['from_cache']}",
        f"Packs sent: {s['packs_sent']}, holding {s['stickers']} stickers",
        f"App downloads: {s['app_downloads']}",
        f"Conversion time this month: {s['month_seconds'] / 60:.0f} of {limit / 60:.0f} minutes",
    ]
    if s["top"]:
        lines += ["", "<b>Most requested</b>", *(f"{escape(title)}: {count}" for title, count in s["top"])]
    await message.answer("\n".join(lines))


async def on_set_app(message: Message, db: Database) -> None:
    file = message.document or (message.reply_to_message and message.reply_to_message.document)
    if not file or not (file.file_name or "").lower().endswith(".apk"):
        await message.answer("Send me the APK with /setapp as its caption, or reply /setapp to one you've sent.")
        return
    await db.set_setting("app_file_id", file.file_id)
    await message.answer(f"/app now sends <b>{escape(file.file_name)}</b> ({file.file_size / 1e6:.1f} MB).")


async def on_set(message: Message, command: CommandObject, db: Database) -> None:
    key, _, value = (command.args or "").partition(" ")
    if key not in SETTINGS or not re.fullmatch(r"\d{1,9}", value.strip()):
        current = [f"/set {k} {await db.setting(k)}" for k in sorted(SETTINGS)]
        await message.answer("Limits right now:\n" + "\n".join(current))
        return
    await db.set_setting(key, value.strip())
    await message.answer(f"{key} is now {value.strip()}.")


async def on_block(message: Message, command: CommandObject, db: Database) -> None:
    blocked = command.command == "block"
    if not re.fullmatch(r"\d{1,18}", command.args or ""):
        await message.answer(f"Add the user's id: /{command.command} 123456")
        return
    if await db.set_blocked(int(command.args), blocked):
        await message.answer(f"{command.args} is now {'blocked' if blocked else 'unblocked'}.")
    else:
        await message.answer("There's no such user, or they're an admin.")


async def on_error(event: ErrorEvent, bot: Bot) -> bool:
    """Tell the person. Handled here so that Telegram doesn't send the same update again and again."""
    log.error("update %d failed", event.update.update_id, exc_info=event.exception)
    message = event.update.message or (event.update.callback_query and event.update.callback_query.message)
    if message:
        try:
            await bot.send_message(message.chat.id, "Something went wrong on my side. Please try again in a moment.")
        except Exception:
            log.exception("could not report the failure")
    return True


def make_router() -> Router:
    router = Router()
    router.message.filter(F.chat.type == "private")
    admin = Router()
    admin.message.filter(is_admin)
    admin.message.register(on_stats, Command("stats"))
    admin.message.register(on_set_app, Command("setapp"))
    admin.message.register(on_set, Command("set"))
    admin.message.register(on_block, Command("block", "unblock"))
    router.include_router(admin)

    everyone = Router()
    everyone.message.register(on_help, CommandStart())
    everyone.message.register(on_help, Command("help"))
    everyone.message.register(on_app, Command("app"))
    everyone.message.register(on_collection, Command("collection"))
    everyone.message.register(on_clear, Command("clear"))
    everyone.message.register(on_done, Command("done"))
    everyone.message.register(on_sticker, F.sticker)
    everyone.message.register(
        on_link, F.text.regexp(SET_LINK, mode=RegexpMode.SEARCH) | F.caption.regexp(SET_LINK, mode=RegexpMode.SEARCH))
    everyone.message.register(on_emoji_link, F.text.regexp(EMOJI_LINK, mode=RegexpMode.SEARCH))
    everyone.message.register(on_help)
    everyone.callback_query.register(on_button, F.data.in_({"pack", "collect"}))
    router.include_router(everyone)
    return router


def make_dispatcher(settings: Config, db: Database, queue: Queue) -> Dispatcher:
    dispatcher = Dispatcher(settings=settings, db=db, queue=queue)
    access = Access(db)
    dispatcher.message.outer_middleware(access)
    dispatcher.callback_query.outer_middleware(access)
    dispatcher.errors.register(on_error)
    dispatcher.include_router(make_router())
    return dispatcher


async def register(bot: Bot, settings: Config, url: str, admins: list[int]) -> None:
    """Point Telegram at this bot and list its commands. Done once per deployment."""
    await bot.set_my_commands(COMMANDS)
    for admin in admins:
        await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin))
    await bot.set_webhook(
        f"{url}/webhook", secret_token=settings.webhook_secret, allowed_updates=["message", "callback_query"],
        max_connections=10,
    )
