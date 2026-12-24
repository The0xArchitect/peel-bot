"""The whole path with only Telegram's servers faked: webhook over HTTP, queue, worker, Postgres."""

import io
import json
import shutil
import zipfile
from datetime import datetime

import pytest
from aiogram import Bot, methods
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError
from aiogram.types import BufferedInputFile, Chat, Document, File, Message, StickerSet
from aiohttp.test_utils import TestClient, TestServer

from fixtures import disc_frames, make_static, make_tgs, make_webm
from peel_bot.config import Config, load
from peel_bot.db import STALE_SECONDS
from peel_bot.migrate import migrate
from peel_bot.server import make_web, make_worker

ADMIN, PERSON, OTHER = 1, 111, 222


class FakeTelegram(BaseSession):
    def __init__(self, files):
        super().__init__()
        self.files, self.sets, self.calls, self.fail = files, {}, [], {}

    async def make_request(self, bot, method, timeout=None):
        for kind, errors in self.fail.items():
            if isinstance(method, kind) and errors:
                raise errors.pop(0)(method=method, message="test")
        self.calls.append(method)
        if isinstance(method, methods.GetStickerSet):
            if method.name not in self.sets:
                raise TelegramBadRequest(method=method, message="STICKERSET_INVALID")
            return self.sets[method.name]
        if isinstance(method, methods.GetFile):
            return File(file_id=method.file_id, file_unique_id="u", file_path=method.file_id)
        if isinstance(method, (methods.SendMessage, methods.SendDocument, methods.EditMessageText)):
            document = None
            if isinstance(method, methods.SendDocument):
                new = isinstance(method.document, BufferedInputFile)
                document = Document(file_id=f"sent-{len(self.packs())}" if new else method.document, file_unique_id="u")
            return Message(message_id=900 + len(self.calls), date=datetime.now(), document=document, text="x",
                           chat=Chat(id=method.chat_id, type="private")).as_(bot)
        return True

    async def close(self): ...

    async def stream_content(self, url, *args, **kwargs):
        yield (self.files / url.rsplit("/", 1)[1].split("-")[0]).read_bytes()

    def texts(self):
        return [c.text for c in self.calls if isinstance(c, (methods.SendMessage, methods.EditMessageText))]

    def documents(self):
        return [c for c in self.calls if isinstance(c, methods.SendDocument)]

    def packs(self):
        return [zipfile.ZipFile(io.BytesIO(c.document.data)) for c in self.documents()
                if isinstance(c.document, BufferedInputFile)]

    def manifests(self):
        return [json.loads(p.read("pack.json")) for p in self.packs()]


def sticker(name, kind, set_name="Cats", type="regular"):
    return {"file_id": name, "file_unique_id": f"u-{name}", "type": type, "width": 512, "height": 512, "emoji": "😺",
            "is_animated": kind == "tgs", "is_video": kind == "webm", "set_name": set_name}


class World:
    """`queue` holds jobs until `work()` runs them, as Cloud Tasks would."""

    def __init__(self, folder, db):
        make_tgs(folder / "t", frames=12)
        make_webm(folder / "w", disc_frames(6, (512, 512)))
        make_static(folder / "s")
        (folder / "broken").write_bytes(b"junk")
        self.db, self.telegram, self.queue, self.queue_down, self.updates = db, FakeTelegram(folder), [], False, 0
        self.settings = Config("1:x", "")
        bot = Bot("1:x", session=self.telegram, default=DefaultBotProperties(parse_mode="HTML"))
        self.web = TestClient(TestServer(make_web(self.settings, bot, db, self)))
        self.worker = TestClient(TestServer(make_worker(self.settings, bot, db)))

    async def enqueue(self, job_id):
        if self.queue_down:
            raise ConnectionError("queue is down")
        self.queue.append(job_id)

    async def work(self):
        statuses = []
        while self.queue:
            statuses.append((await self.worker.post(f"/jobs/{self.queue.pop(0)}")).status)
        return statuses

    async def update(self, secret=None, **fields):
        self.updates += 1
        response = await self.web.post(
            "/webhook", json={"update_id": self.updates, **fields},
            headers={"X-Telegram-Bot-Api-Secret-Token": self.settings.webhook_secret if secret is None else secret})
        return response.status

    def _message(self, user, chat="private", **fields):
        if (text := fields.get("text", "")).startswith("/"):
            fields["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        return {"message_id": 5, "date": 1_800_000_000, "chat": {"id": user, "type": chat},
                "from": {"id": user, "is_bot": False, "first_name": "A", "username": f"user{user}"}, **fields}

    async def message(self, text=None, user=PERSON, chat="private", **fields):
        return await self.update(message=self._message(user, chat, **({"text": text} if text else {}), **fields))

    async def press(self, data, on, user=PERSON):
        shown = self._message(user, text="?", reply_to_message=self._message(user, sticker=on))
        return await self.update(callback_query={
            "id": "1", "chat_instance": "1", "data": data, "message": shown,
            "from": {"id": user, "is_bot": False, "first_name": "A"}})

    def add_set(self, name, stickers, type="regular"):
        self.telegram.sets[name] = StickerSet(name=name, title=f"{name} & co", sticker_type=type, stickers=stickers)

    @property
    def last(self):
        return self.telegram.texts()[-1]


@pytest.fixture
async def world(tmp_path, db):
    world = World(tmp_path, db)
    async with world.web, world.worker:
        yield world


def cats(count=3):
    return [sticker(f"t-{i}", "tgs") for i in range(count)]


async def test_link_gives_separate_packs_then_reuses_them(world):
    world.add_set("Cats", [sticker("t-1", "tgs"), sticker("w-1", "webm"), sticker("t-2", "tgs"),
                           *(sticker(f"s-{i}", "static") for i in range(3))])
    assert await world.message("look https://t.me/addstickers/Cats please") == 200
    assert "in the queue" in world.last and not world.telegram.packs()
    assert await world.work() == [200]
    assert [(m["id"], m["animated"], len(m["stickers"])) for m in world.telegram.manifests()] == [
        ("Cats.a1", True, 3), ("Cats.s1", False, 3)]
    assert "Cats &amp; co" in world.last and "6 stickers in 2 packs" in world.last

    # Someone else wants the same set: sent straight away from Telegram's copy.
    await world.message("t.me/addstickers/Cats", user=OTHER)
    assert not world.queue and "6 stickers in 2 packs" in world.last
    assert [d.document for d in world.telegram.documents()[2:]] == ["sent-1", "sent-2"]

    # A changed set is converted again.
    world.add_set("Cats", cats())
    await world.message("t.me/addstickers/Cats", user=OTHER)
    assert len(world.queue) == 1

    stats = await world.db.stats()
    assert (stats["conversions"], stats["from_cache"], stats["packs_sent"], stats["stickers"]) == (1, 1, 4, 12)
    assert stats["month_seconds"] > 0 and stats["top"] == [("Cats & co", 2)]


async def test_saved_packs_that_telegram_lost_are_made_again(world):
    world.add_set("Cats", cats())
    await world.message("t.me/addstickers/Cats")
    await world.work()
    world.telegram.fail[methods.SendDocument] = [TelegramBadRequest]
    await world.message("t.me/addstickers/Cats")
    assert await world.work() == [200] and len(world.telegram.packs()) == 2


async def test_broken_sticker_is_skipped_named_and_not_saved(world):
    world.add_set("Cats", [sticker("t-1", "tgs"), sticker("broken-1", "tgs"), sticker("t-2", "tgs"), sticker("t-3", "tgs")])
    await world.press("pack", sticker("t-1", "tgs"))
    await world.work()
    assert len(world.telegram.manifests()[0]["stickers"]) == 3
    assert "Skipped 1" in world.last and "#2 😺" in world.last
    await world.message("t.me/addstickers/Cats")
    assert len(world.queue) == 1


async def test_collection(world):
    await world.message(sticker=sticker("t-1", "tgs"))
    buttons = world.telegram.calls[-1].reply_markup.inline_keyboard
    assert [row[0].callback_data for row in buttons] == ["pack", "collect"]
    for item in (sticker("t-1", "tgs"), sticker("t-1", "tgs"), sticker("s-1", "static")):
        await world.press("collect", item)
    await world.press("collect", sticker("t-9", "tgs"), user=OTHER)
    await world.message("/done Best of")
    assert "collected 2" in world.last and not world.queue
    await world.press("collect", sticker("w-1", "webm"))
    await world.message("/done Best of")
    await world.work()
    [manifest] = world.telegram.manifests()
    assert (manifest["name"], manifest["animated"], len(manifest["stickers"])) == ("Best of", True, 3)
    await world.message("/collection")
    assert "0 stickers" in world.last
    await world.message("/collection", user=OTHER)
    assert "1 sticker." in world.last


async def test_only_telegram_can_call_the_webhook(world):
    assert await world.update(secret="wrong", message=world._message(PERSON, text="hi")) == 401
    assert not world.telegram.calls
    assert (await world.web.post("/jobs/1")).status == 404  # the public service runs no jobs


async def test_groups_are_ignored(world):
    await world.message("t.me/addstickers/Cats", chat="group")
    assert not world.telegram.calls


async def test_pressing_twice_converts_once(world):
    world.add_set("Cats", cats())
    await world.message("t.me/addstickers/Cats")
    await world.message("t.me/addstickers/Cats")
    assert len(world.queue) == 1 and "already working" in world.last


async def test_daily_and_monthly_limits_apply_to_everyone_but_admins(world):
    for i in range(4):
        world.add_set(f"Set{i}", cats())
    await world.message("/set daily_limit 2", user=ADMIN)
    for i in range(3):
        await world.message(f"t.me/addstickers/Set{i}")
    assert len(world.queue) == 2 and "2 conversions for today" in world.last

    await world.message("/set monthly_worker_seconds 0", user=ADMIN)
    await world.message("t.me/addstickers/Set3", user=OTHER)
    assert len(world.queue) == 2 and "this month's free" in world.last
    await world.message("t.me/addstickers/Set3", user=ADMIN)
    assert len(world.queue) == 3


async def test_app_download(world):
    await world.message("/app")
    assert "isn't available" in world.last
    apk = {"file_id": "apk-1", "file_unique_id": "a", "file_name": "Peel.apk", "file_size": 16_000_000}
    caption = {"caption": "/setapp", "caption_entities": [{"type": "bot_command", "offset": 0, "length": 7}]}
    await world.message(user=PERSON, document=apk, **caption)
    assert await world.db.setting("app_file_id") is None  # not an admin
    await world.message("/setapp", user=ADMIN)
    assert "Send me the APK" in world.last
    await world.message(user=ADMIN, document=apk, **caption)
    assert "Peel.apk" in world.last
    await world.message("/app")
    assert world.telegram.documents()[-1].document == "apk-1"
    await world.message("/setapp", user=ADMIN, reply_to_message=world._message(ADMIN, document={**apk, "file_id": "apk-2"}))
    await world.message("/app")
    assert world.telegram.documents()[-1].document == "apk-2"
    assert (await world.db.stats())["app_downloads"] == 2


async def test_admin_commands(world):
    await world.message("hello")
    assert "/stats" not in world.last
    await world.message("/stats")
    assert "Usage" not in world.last
    await world.message("/stats", user=ADMIN)
    assert "People: 2" in world.last and "of 600 minutes" in world.last
    await world.message(f"/block {PERSON}", user=ADMIN)
    before = len(world.telegram.calls)
    await world.message("hello")
    await world.press("collect", sticker("t-1", "tgs"))
    assert len(world.telegram.calls) == before
    await world.message(f"/unblock {PERSON}", user=ADMIN)
    await world.message("hello")
    assert "Send me a sticker" in world.last
    await world.message(f"/block {ADMIN}", user=ADMIN)
    assert "they're an admin" in world.last
    await world.message("/set app_file_id 5", user=ADMIN)
    assert "Limits right now" in world.last


async def test_clear_replies_for_things_it_cannot_do(world):
    world.add_set("Two", cats(2))
    world.add_set("Emo", cats(1), "custom_emoji")
    for text, expected in [("t.me/addstickers/Nope", "doesn't exist"), ("t.me/addstickers/Two", "fewer than 3"),
                           ("t.me/addstickers/Emo", "custom emoji"), ("https://t.me/addemoji/Emo", "custom emoji"),
                           ("hello", "Send me a sticker")]:
        await world.message(text)
        assert expected in world.last
    assert not world.queue


async def test_queue_and_database_trouble_is_reported(world, monkeypatch):
    world.add_set("Cats", cats())
    world.queue_down = True
    await world.message("t.me/addstickers/Cats")
    assert "couldn't start" in world.last
    world.queue_down = False
    await world.message("t.me/addstickers/Cats")  # not stuck as "already working"
    assert len(world.queue) == 1

    async def broken(*_):
        raise OSError("no database")
    monkeypatch.setattr(world.db, "collection_size", broken)
    assert await world.message("/collection") == 200
    assert "went wrong" in world.last


async def test_a_retry_continues_after_the_packs_already_sent(world, monkeypatch):
    monkeypatch.setattr("peel_bot.jobs.TRIES", 1)
    world.add_set("Cats", [*cats(), *(sticker(f"s-{i}", "static") for i in range(3))])
    await world.message("t.me/addstickers/Cats")
    [job] = world.queue
    real, sent = world.telegram.make_request, []

    async def second_upload_fails(bot, method, timeout=None):
        if isinstance(method, methods.SendDocument):
            sent.append(method)
            if len(sent) == 2:
                raise TelegramNetworkError(method=method, message="reset")
        return await real(bot, method, timeout)
    monkeypatch.setattr(world.telegram, "make_request", second_upload_fails)

    assert await world.work() == [500] and "trying again" in world.last
    world.queue = [job]
    assert await world.work() == [200] and "6 stickers in 2 packs" in world.last
    assert [m["id"] for m in world.telegram.manifests()] == ["Cats.a1", "Cats.s1"]
    world.queue = [job]
    assert await world.work() == [200] and len(world.telegram.packs()) == 2  # a stray repeat does nothing


async def test_gives_up_after_three_attempts(world, monkeypatch):
    monkeypatch.setattr("peel_bot.jobs.TRIES", 1)
    world.add_set("Cats", cats())
    await world.message("t.me/addstickers/Cats")
    world.telegram.fail[methods.SendDocument] = [TelegramNetworkError] * 9
    world.queue *= 4
    assert await world.work() == [500, 500, 200, 200]
    assert "something went wrong" in world.last and (await world.db.stats())["failed"] == 1


async def test_blocking_the_bot_ends_the_job(world):
    world.add_set("Cats", cats())
    await world.message("t.me/addstickers/Cats")
    world.telegram.fail[methods.SendDocument] = [TelegramForbiddenError]
    assert await world.work() == [200] and (await world.db.stats())["failed"] == 1


async def test_a_job_belongs_to_one_worker_until_it_goes_quiet(world):
    world.add_set("Cats", cats())
    await world.message("t.me/addstickers/Cats")
    [job] = world.queue
    assert (await world.db.claim_job(job)).attempts == 1
    assert await world.work() == [503]
    await world.db._value(
        "update jobs set heartbeat_at = now() - make_interval(secs => $1) where id = $2", STALE_SECONDS + 1, job)
    world.queue = [job]
    assert await world.work() == [200] and len(world.telegram.packs()) == 1


async def test_dropped_downloads_are_retried(world, monkeypatch):
    waits = []

    async def no_wait(attempt, wait):
        waits.append(wait)
    monkeypatch.setattr("peel_bot.jobs.pause", no_wait)
    world.add_set("Cats", cats())
    await world.message("t.me/addstickers/Cats")
    world.telegram.fail[methods.GetFile] = [TelegramNetworkError] * 2
    await world.work()
    assert len(waits) == 2 and "3 stickers in 1 pack" in world.last and "Skipped" not in world.last


async def test_migrations_run_once_and_name_an_admin(database_url):
    assert await migrate(database_url) == ["001_init"]
    assert await migrate(database_url, admin=7) == []


async def test_the_database_survives_a_lost_connection(db):
    await db.seen(PERSON, "a")
    async with db.pool.acquire() as connection:
        victim = await connection.fetchval("select pg_backend_pid()")
    import asyncpg
    killer = await asyncpg.connect(db.pool._connect_args[0])
    await killer.execute("select pg_terminate_backend($1)", victim)
    await killer.close()
    assert (await db.seen(PERSON, "b")).id == PERSON


def test_config(tmp_path, monkeypatch):
    for name in ("PEEL_BOT_TOKEN", "DATABASE_URL", "PUBLISHER"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    with pytest.raises(SystemExit, match="PEEL_BOT_TOKEN"):
        load(env)
    env.write_text('# note\nPEEL_BOT_TOKEN="1:a=b"\nDATABASE_URL=postgresql://x?a=b\n')
    settings = load(env)
    assert settings.token == "1:a=b" and settings.database_url == "postgresql://x?a=b"
    assert settings.webhook_secret.isalnum() and "1:a" not in settings.webhook_secret
