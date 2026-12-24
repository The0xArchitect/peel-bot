"""Sending and wording shared by the bot and the worker."""

import logging
from html import escape

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile, Message

from . import pack
from .db import SavedPack
from .jobs import Sticker, keep_trying

log = logging.getLogger(__name__)

UPLOAD_SECONDS = 300


async def say(bot: Bot, chat_id: int, message_id: int, text: str) -> None:
    """Edit a status message. Failing to is never worth stopping a conversion for."""
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id)
    except TelegramAPIError as error:
        log.debug("could not update status: %s", error)


async def send_pack(bot: Bot, chat_id: int, title: str, count: int, animated: bool, file: BufferedInputFile | str) -> Message:
    """`file` is the pack itself, or the id of one Telegram already has."""
    kind = "animated" if animated else "static"
    sent: list[Message] = []

    async def upload() -> None:
        sent.append(await bot.send_document(
            chat_id, file, caption=f"<b>{escape(title)}</b>\n{count} {kind} stickers. Tap to open in Peel.",
            disable_content_type_detection=True, request_timeout=UPLOAD_SECONDS,
        ))

    await keep_trying(upload)
    return sent[0]


def summary(title: str, packs: list[SavedPack], failed: list[tuple[int, Sticker, str]]) -> str:
    count = sum(p.sticker_count for p in packs)
    text = f"<b>{escape(title)}</b>: done, {count} stickers in {len(packs)} pack{'' if len(packs) == 1 else 's'}."
    if failed:
        shown = ", ".join(f"#{position} {sticker.emoji}".strip() for position, sticker, _ in failed[:20])
        text += f"\n\nSkipped {len(failed)} I couldn't convert: {shown}"
    return text


def too_few(title: str) -> str:
    return (
        f"<b>{escape(title)}</b> has fewer than {pack.MIN_STICKERS} usable stickers, and WhatsApp needs at least "
        f"{pack.MIN_STICKERS}. Add them to your collection and combine them with others instead."
    )
