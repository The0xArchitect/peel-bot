"""A real Postgres for the tests: a throwaway one on a local socket, with a fresh database per test."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import asyncpg
import pytest

from peel_bot.db import Database
from peel_bot.migrate import migrate


@pytest.fixture(scope="session")
def postgres():
    if not shutil.which("initdb"):
        pytest.fail("the tests need Postgres: brew install postgresql")
    # Unix socket paths must be short, so not pytest's own temporary folder.
    folder = Path(tempfile.mkdtemp(prefix="peel", dir="/tmp"))
    env = {**os.environ, "LC_ALL": "C", "TZ": "UTC"}
    subprocess.run(["initdb", "-D", folder / "db", "-U", "peel", "--encoding=UTF8", "--auth=trust", "--no-sync"],
                   check=True, capture_output=True, env=env)
    subprocess.run(["pg_ctl", "-D", folder / "db", "-w", "-l", folder / "log",
                    "-o", f"-k {folder} -c listen_addresses='' -c fsync=off", "start"],
                   check=True, capture_output=True, env=env)
    yield folder
    subprocess.run(["pg_ctl", "-D", folder / "db", "-m", "immediate", "stop"], capture_output=True, env=env)
    shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
async def database_url(postgres, request):
    name = f"t{abs(hash(request.node.nodeid))}"
    admin = await asyncpg.connect(f"postgresql://peel@/postgres?host={postgres}")
    await admin.execute(f"create database {name}")
    await admin.close()
    return f"postgresql://peel@/{name}?host={postgres}"


@pytest.fixture
async def db(database_url):
    await migrate(database_url, admin=1)
    database = await Database.connect(database_url)
    yield database
    await database.close()
