"""Drive the real dispatcher with real update objects; only Telegram's server is faked."""

import io
import json
import shutil
import zipfile
from datetime import datetime

import pytest
from aiogram import Bot, methods
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import CallbackQuery, Chat, Message, StickerSet, Update, User
from aiogram.types import Sticker as TelegramSticker

from fixtures import disc_frames, make_static, make_tgs, make_webm
from peel_bot.bot import dispatcher, router
from peel_bot.config import Config, load
from peel_bot.jobs import Converter

OWNER, STRANGER = 111, 222
CHAT = Chat(id=OWNER, type="private")


class FakeTelegram(BaseSession):
    def __init__(self, sets):
        super().__init__()
        self.sets, self.calls, self.uploads_fail = sets, [], False

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, methods.GetStickerSet):
            if method.name not in self.sets:
                from aiogram.exceptions import TelegramBadRequest
                raise TelegramBadRequest(method=method, message="STICKERSET_INVALID")
            return self.sets[method.name]
        if isinstance(method, methods.SendDocument) and self.uploads_fail:
            raise TelegramNetworkError(method=method, message="Connection reset by peer")
        if isinstance(method, (methods.SendMessage, methods.SendDocument, methods.EditMessageText)):
            return Message(message_id=999, date=datetime.now(), chat=CHAT, text="x").as_(bot)
        return True

    async def close(self): ...
    async def stream_content(self, *a, **k):
        yield b""

    def texts(self):
        return [c.text for c in self.calls if isinstance(c, (methods.SendMessage, methods.EditMessageText))]

    def packs(self):
        return [zipfile.ZipFile(io.BytesIO(c.document.data)) for c in self.calls
                if isinstance(c, methods.SendDocument)]


def sticker(name, kind, set_name="Cats", type_="regular"):
    return TelegramSticker(file_id=name, file_unique_id=f"u-{name}", type=type_, width=512, height=512, emoji="😺",
                           is_animated=kind == "tgs", is_video=kind == "webm", set_name=set_name)


class World:
    def __init__(self, tmp_path):
        self.files, data = tmp_path / "files", tmp_path / "data"
        self.files.mkdir()
        make_tgs(self.files / "t", frames=12)
        make_webm(self.files / "w", disc_frames(6, (512, 512)))
        make_static(self.files / "s")
        (self.files / "broken").write_bytes(b"junk")
        self.downloads, self.fail_first = [], 0
        self.telegram = FakeTelegram({})
        self.bot = Bot("1:x", session=self.telegram, default=DefaultBotProperties(parse_mode="HTML"))
        router._parent_router = None  # the module's router is reused between tests
        settings = Config("1:x", frozenset({OWNER}), data, "Peel")
        self.dispatcher = dispatcher(settings, Converter(data, self.download))

    async def download(self, file_id, target):
        if self.fail_first:
            self.fail_first -= 1
            raise TelegramNetworkError(method=None, message="Connection reset by peer")
        self.downloads.append(file_id)
        shutil.copy(self.files / file_id.split("-")[0], target)

    def add_set(self, name, stickers, type_="regular"):
        self.telegram.sets[name] = StickerSet(name=name, title=f"{name} & co", sticker_type=type_, stickers=stickers)

    async def message(self, user=OWNER, **fields):
        message = Message(message_id=1, date=datetime.now(), chat=Chat(id=user, type="private"),
                          from_user=User(id=user, is_bot=False, first_name="A"), **fields)
        await self.dispatcher.feed_update(self.bot, Update(update_id=1, message=message))

    async def press(self, data, on, user=OWNER):
        sent = Message(message_id=1, date=datetime.now(), chat=CHAT, sticker=on)
        shown = Message(message_id=2, date=datetime.now(), chat=CHAT, text="?", reply_to_message=sent)
        query = CallbackQuery(id="1", from_user=User(id=user, is_bot=False, first_name="A"), chat_instance="1",
                              data=data, message=shown)
        await self.dispatcher.feed_update(self.bot, Update(update_id=1, callback_query=query))


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


async def test_link_gives_separate_animated_and_static_packs(world):
    world.add_set("Cats", [sticker("t-1", "tgs"), sticker("w-1", "webm"), sticker("t-2", "tgs"),
                           *(sticker(f"s-{i}", "static") for i in range(3))])
    await world.message(text="look https://t.me/addstickers/Cats please")
    manifests = [json.loads(p.read("pack.json")) for p in world.telegram.packs()]
    assert [(m["id"], m["animated"], len(m["stickers"])) for m in manifests] == [("Cats.a1", True, 3), ("Cats.s1", False, 3)]
    assert manifests[0]["stickers"][0]["emojis"] == ["😺"]
    assert "Cats &amp; co" in world.telegram.texts()[-1] and "6 stickers in 2 packs" in world.telegram.texts()[-1]
    # Converting again uses the cache.
    before = len(world.downloads)
    await world.message(text="t.me/addstickers/Cats")
    assert len(world.downloads) == before and len(world.telegram.packs()) == 4


async def test_broken_sticker_is_skipped_and_named(world):
    world.add_set("Cats", [sticker("t-1", "tgs"), sticker("broken-1", "tgs"), sticker("t-2", "tgs"), sticker("t-3", "tgs")])
    await world.press("pack", sticker("t-1", "tgs"))
    assert len(json.loads(world.telegram.packs()[0].read("pack.json"))["stickers"]) == 3
    assert "Skipped 1" in world.telegram.texts()[-1] and "#2 😺" in world.telegram.texts()[-1]


async def test_collection(world):
    await world.message(sticker=sticker("t-1", "tgs"))
    buttons = world.telegram.calls[-1].reply_markup.inline_keyboard
    assert [row[0].callback_data for row in buttons] == ["pack", "collect"]
    for item in (sticker("t-1", "tgs"), sticker("t-1", "tgs"), sticker("s-1", "static")):
        await world.press("collect", item)
    await world.message(text="/done Best of")
    assert "collected 2" in world.telegram.texts()[-1] and not world.telegram.packs()
    await world.press("collect", sticker("w-1", "webm"))
    await world.message(text="/done Best of")
    manifest = json.loads(world.telegram.packs()[0].read("pack.json"))
    assert (manifest["name"], manifest["animated"], len(manifest["stickers"])) == ("Best of", True, 3)
    await world.message(text="/collection")
    assert "0 stickers" in world.telegram.texts()[-1]


async def test_dropped_connections_are_retried(world, monkeypatch):
    waits = []
    async def no_wait(seconds):
        waits.append(seconds)
    monkeypatch.setattr("peel_bot.jobs.asyncio.sleep", no_wait)
    world.fail_first = 2
    world.add_set("Cats", [sticker(f"t-{i}", "tgs") for i in range(3)])
    await world.message(text="t.me/addstickers/Cats")
    assert "3 stickers in 1 pack" in world.telegram.texts()[-1] and "Skipped" not in world.telegram.texts()[-1]
    assert len(waits) == 2

    world.telegram.uploads_fail = True
    await world.message(text="t.me/addstickers/Cats")
    assert "couldn't send" in world.telegram.texts()[-1]


async def test_strangers_get_nothing_but_their_id(world):
    world.add_set("Cats", [sticker(f"t-{i}", "tgs") for i in range(3)])
    await world.message(user=STRANGER, text="t.me/addstickers/Cats")
    await world.press("pack", sticker("t-1", "tgs"), user=STRANGER)
    assert len(world.telegram.calls) == 1 and str(STRANGER) in world.telegram.texts()[0]
    assert not world.downloads


async def test_clear_replies_for_things_it_cannot_do(world):
    world.add_set("Two", [sticker("t-1", "tgs"), sticker("t-2", "tgs")])
    world.add_set("Emo", [sticker("t-1", "tgs")], "custom_emoji")
    for text, expected in [("t.me/addstickers/Nope", "doesn't exist"), ("t.me/addstickers/Two", "fewer than 3"),
                           ("t.me/addstickers/Emo", "custom emoji"), ("https://t.me/addemoji/Emo", "custom emoji"),
                           ("hello", "Send me a sticker")]:
        await world.message(text=text)
        assert expected in world.telegram.texts()[-1]
    assert not world.telegram.packs()


def test_config(tmp_path, monkeypatch):
    for name in ("BOT_TOKEN", "ALLOWED_USER_IDS", "DATA_DIR", "PUBLISHER"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    with pytest.raises(SystemExit, match="BOT_TOKEN"):
        load(env)
    env.write_text('# note\nBOT_TOKEN="1:a=b"\nALLOWED_USER_IDS=1, 2\n')
    assert load(env).token == "1:a=b" and load(env).allowed == {1, 2}
