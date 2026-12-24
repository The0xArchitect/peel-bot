import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    token: str
    allowed: frozenset[int]
    data: Path
    publisher: str


def load(env_file: Path = Path(".env")) -> Config:
    """Settings from the environment, then from .env."""
    values = {}
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            key, found, value = line.partition("=")
            if found and not key.lstrip().startswith("#"):
                values[key.strip()] = value.strip().strip("\"'")
    values |= os.environ
    token = values.get("BOT_TOKEN", "")
    if not token:
        raise SystemExit("BOT_TOKEN is missing. Copy .env.example to .env and paste in the token from @BotFather.")
    ids = values.get("ALLOWED_USER_IDS", "").replace(",", " ").split()
    if not all(i.isdigit() for i in ids):
        raise SystemExit("ALLOWED_USER_IDS must be numbers separated by commas.")
    return Config(
        token=token,
        allowed=frozenset(map(int, ids)),
        data=Path(values.get("DATA_DIR") or "data"),
        publisher=(values.get("PUBLISHER") or "Peel")[:128],
    )
