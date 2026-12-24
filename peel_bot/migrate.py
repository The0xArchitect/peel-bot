"""Apply new migrations in order: python -m peel_bot.migrate

Uses DATABASE_URL_UNPOOLED, because schema changes shouldn't go through the pooler.
If ADMIN_USER_ID is set, that user becomes an admin.
"""

import asyncio
import os
from pathlib import Path

import asyncpg

FOLDER = Path(__file__).parent / "migrations"


async def migrate(url: str, admin: int | None = None) -> list[str]:
    connection = await asyncpg.connect(url)
    applied = []
    try:
        async with connection.transaction():
            # Only one migration at a time. Released when the transaction ends.
            await connection.execute("select pg_advisory_xact_lock(7335)")
            await connection.execute(
                "create table if not exists migrations (name text primary key, applied_at timestamptz not null default now())"
            )
            done = {row["name"] for row in await connection.fetch("select name from migrations")}
            for path in sorted(FOLDER.glob("*.sql")):
                if path.stem not in done:
                    await connection.execute(path.read_text())
                    await connection.execute("insert into migrations (name) values ($1)", path.stem)
                    applied.append(path.stem)
            if admin:
                await connection.execute(
                    "insert into users (id, role) values ($1, 'admin') on conflict (id) do update set role = 'admin'", admin
                )
    finally:
        await connection.close()
    return applied


def main() -> None:
    from .config import read_env

    env = read_env()
    admin = env.get("ADMIN_USER_ID")
    applied = asyncio.run(migrate(env["DATABASE_URL_UNPOOLED"], int(admin) if admin else None))
    print("Applied:", ", ".join(applied) or "nothing new")


if __name__ == "__main__":
    main()
