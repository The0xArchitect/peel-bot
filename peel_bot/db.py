"""Every query the bot makes."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass

import asyncpg

from .jobs import Sticker

MAX_ATTEMPTS = 3
STALE_SECONDS = 90  # a running job without a heartbeat for this long has lost its worker

# How asyncpg reports a connection that died, depending on when it notices.
LOST_CONNECTION = (
    asyncpg.PostgresConnectionError, asyncpg.AdminShutdownError, asyncpg.InterfaceError, asyncpg.InternalClientError,
    ConnectionError,
)

SETTINGS = {"daily_limit", "monthly_worker_seconds"}


@dataclass(frozen=True)
class User:
    id: int
    role: str
    blocked: bool

    @property
    def admin(self) -> bool:
        return self.role == "admin"


@dataclass(frozen=True)
class SavedPack:
    title: str
    file_id: str
    sticker_count: int
    animated: bool
    bytes: int


@dataclass(frozen=True)
class Job:
    id: int
    user_id: int
    chat_id: int
    status_message_id: int
    source: str
    source_hash: str
    title: str
    stickers: list[Sticker]
    attempts: int
    delivered: int


class Busy(Exception):
    """Another worker is on this job."""


class Database:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    @classmethod
    async def connect(cls, url: str) -> "Database":
        # No connection is held while idle, so that Neon can scale to zero. Neon's
        # pooler hands each transaction a different session, which rules out
        # asyncpg's cache of prepared statements.
        return cls(await asyncpg.create_pool(
            url, min_size=0, max_size=4, statement_cache_size=0, max_inactive_connection_lifetime=30, command_timeout=30,
        ))

    async def close(self) -> None:
        await self.pool.close()

    async def _run[T](self, query: Callable[[asyncpg.Connection], Awaitable[T]]) -> T:
        try:
            async with self.pool.acquire() as connection:
                return await query(connection)
        except LOST_CONNECTION:
            # Cloud Run freezes the process between requests, and a connection can die meanwhile.
            await self.pool.expire_connections()
            async with self.pool.acquire() as connection:
                return await query(connection)

    async def _row(self, sql: str, *args) -> asyncpg.Record | None:
        return await self._run(lambda c: c.fetchrow(sql, *args))

    async def _rows(self, sql: str, *args) -> list[asyncpg.Record]:
        return await self._run(lambda c: c.fetch(sql, *args))

    async def _value(self, sql: str, *args):
        return await self._run(lambda c: c.fetchval(sql, *args))

    # Users

    async def seen(self, user_id: int, username: str | None) -> User:
        row = await self._row(
            """insert into users (id, username) values ($1, $2)
               on conflict (id) do update set username = excluded.username, last_seen_at = now()
               returning id, role, blocked""", user_id, username)
        return User(**row)

    async def set_blocked(self, user_id: int, blocked: bool) -> bool:
        """False if there is no such user, or they are an admin."""
        return bool(await self._value(
            "update users set blocked = $2 where id = $1 and role <> 'admin' returning true", user_id, blocked))

    async def log(self, user_id: int, kind: str) -> None:
        await self._value("insert into events (user_id, kind) values ($1, $2)", user_id, kind)

    # Settings

    async def setting(self, key: str) -> str | None:
        return await self._value("select value from settings where key = $1", key)

    async def set_setting(self, key: str, value: str) -> None:
        await self._value(
            """insert into settings (key, value) values ($1, $2)
               on conflict (key) do update set value = excluded.value, updated_at = now()""", key, value)

    # Collections

    async def collect(self, user_id: int, sticker: Sticker) -> bool:
        """False if it was there already."""
        return bool(await self._value(
            """insert into collection_items (user_id, unique_id, file_id, kind, emoji) values ($1, $2, $3, $4, $5)
               on conflict do nothing returning true""",
            user_id, sticker.unique_id, sticker.file_id, sticker.kind, sticker.emoji))

    async def collection(self, user_id: int) -> list[Sticker]:
        return [Sticker(**row) for row in await self._rows(
            "select file_id, unique_id, kind, emoji from collection_items where user_id = $1 order by added_at", user_id)]

    async def collection_size(self, user_id: int) -> int:
        return await self._value("select count(*) from collection_items where user_id = $1", user_id)

    async def clear_collection(self, user_id: int) -> None:
        await self._value("delete from collection_items where user_id = $1", user_id)

    # Finished packs

    async def saved_packs(self, source_hash: str) -> list[SavedPack]:
        return [SavedPack(**row) for row in await self._rows(
            "select title, file_id, sticker_count, animated, bytes from packs where source_hash = $1 order by number",
            source_hash)]

    async def save_packs(self, source: str, source_hash: str, packs: list[SavedPack]) -> None:
        async def insert(connection: asyncpg.Connection) -> None:
            async with connection.transaction():
                await connection.execute("delete from packs where source_hash = $1", source_hash)
                await connection.executemany(
                    """insert into packs (source_hash, number, source, title, file_id, sticker_count, animated, bytes)
                       values ($1, $2, $3, $4, $5, $6, $7, $8)""",
                    [(source_hash, i, source, p.title, p.file_id, p.sticker_count, p.animated, p.bytes)
                     for i, p in enumerate(packs, 1)])
        await self._run(insert)

    async def forget_packs(self, source_hash: str) -> None:
        await self._value("delete from packs where source_hash = $1", source_hash)

    async def log_cached(
        self, user_id: int, chat_id: int, message_id: int, source: str, source_hash: str, title: str,
        sticker_count: int, pack_count: int,
    ) -> None:
        async def write(connection: asyncpg.Connection) -> None:
            async with connection.transaction():
                await connection.execute("update packs set times_sent = times_sent + 1 where source_hash = $1", source_hash)
                await connection.execute(
                    """insert into jobs (user_id, chat_id, status_message_id, source, source_hash, title, sticker_count,
                                         status, from_cache, pack_count, delivered, failed_count, finished_at)
                       values ($1, $2, $3, $4, $5, $6, $7, 'done', true, $8, $8, 0, now())""",
                    user_id, chat_id, message_id, source, source_hash, title, sticker_count, pack_count)
        await self._run(write)

    # Jobs

    async def conversions_today(self, user_id: int) -> int:
        return await self._value(
            """select count(*) from jobs
               where user_id = $1 and not from_cache and created_at > now() - interval '24 hours'""", user_id)

    async def worker_seconds_this_month(self) -> float:
        return await self._value(
            "select coalesce(sum(worker_seconds), 0) from jobs where created_at >= date_trunc('month', now())")

    async def create_job(
        self, user_id: int, chat_id: int, message_id: int, source: str, source_hash: str, title: str,
        stickers: list[Sticker],
    ) -> int | None:
        """None if this person already has the same thing converting."""
        return await self._value(
            """insert into jobs (user_id, chat_id, status_message_id, source, source_hash, title, stickers, sticker_count)
               values ($1, $2, $3, $4, $5, $6, $7::jsonb, $8)
               on conflict (user_id, source) where status in ('queued', 'running') do nothing
               returning id""",
            user_id, chat_id, message_id, source, source_hash, title, json.dumps([asdict(s) for s in stickers]), len(stickers))

    async def claim_job(self, job_id: int) -> Job | None:
        """Start a job. None if it has finished; Busy if another worker has it."""
        row = await self._row(
            """update jobs set status = 'running', attempts = attempts + 1, heartbeat_at = now()
               where id = $1 and (status = 'queued'
                   or (status = 'running' and heartbeat_at < now() - make_interval(secs => $2)))
               returning id, user_id, chat_id, status_message_id, source, source_hash, title, stickers, attempts, delivered""",
            job_id, STALE_SECONDS)
        if row:
            return Job(**{**row, "stickers": [Sticker(**s) for s in json.loads(row["stickers"])]})
        if await self._value("select status from jobs where id = $1", job_id) == "running":
            raise Busy
        return None

    async def heartbeat(self, job_id: int, seconds: float) -> None:
        """Say the job is alive, and count the time spent since the last call."""
        await self._value(
            "update jobs set heartbeat_at = now(), worker_seconds = worker_seconds + $2 where id = $1", job_id, seconds)

    async def delivered(self, job_id: int, count: int) -> None:
        await self._value("update jobs set delivered = $2 where id = $1", job_id, count)

    async def requeue(self, job_id: int, error: str) -> None:
        await self._value(
            "update jobs set status = 'queued', error = $2 where id = $1 and status = 'running'", job_id, error[:500])

    async def finish(self, job_id: int, pack_count: int, failed_count: int) -> None:
        await self._value(
            """update jobs set status = 'done', pack_count = $2, failed_count = $3, error = null, stickers = null,
                               finished_at = now() where id = $1""", job_id, pack_count, failed_count)

    async def fail(self, job_id: int, error: str) -> None:
        await self._value(
            "update jobs set status = 'failed', error = $2, stickers = null, finished_at = now() where id = $1",
            job_id, error[:500])

    # Statistics

    async def stats(self) -> dict:
        row = await self._row("""
            select (select count(*) from users) as users,
                   (select count(*) from users where last_seen_at > now() - interval '7 days') as active_users,
                   (select count(*) from users where blocked) as blocked_users,
                   (select count(*) from events where kind = 'app') as app_downloads,
                   count(*) filter (where status = 'done' and not from_cache) as conversions,
                   count(*) filter (where from_cache) as from_cache,
                   count(*) filter (where status = 'failed') as failed,
                   count(*) filter (where status in ('queued', 'running')) as active_jobs,
                   coalesce(sum(delivered), 0) as packs_sent,
                   coalesce(sum(sticker_count - coalesce(failed_count, 0)) filter (where status = 'done'), 0) as stickers,
                   coalesce(sum(worker_seconds) filter (where created_at >= date_trunc('month', now())), 0) as month_seconds
            from jobs""")
        top = await self._rows("""
            select max(title) as title, count(*) as requests from jobs
            where source not like 'mine-%' and status = 'done' group by source order by count(*) desc, max(title) limit 5""")
        return {**row, "top": [(r["title"], r["requests"]) for r in top]}
