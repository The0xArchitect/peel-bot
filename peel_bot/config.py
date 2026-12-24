import hashlib
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    token: str
    database_url: str
    publisher: str = "Peel"
    # Where conversions run. Needed only by the web role.
    worker_url: str = ""
    queue: str = ""  # projects/<project>/locations/<region>/queues/<name>
    service_account: str = ""

    @property
    def webhook_secret(self) -> str:
        """Telegram repeats this in every webhook call, which proves the call is Telegram's."""
        return hashlib.sha256(f"webhook:{self.token}".encode()).hexdigest()


def read_env(env_file: Path = Path(".env")) -> dict[str, str]:
    """The environment, over the values in .env if there is one."""
    values = {}
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            key, found, value = line.partition("=")
            if found and not key.lstrip().startswith("#"):
                values[key.strip()] = value.strip().strip("\"'")
    return values | os.environ


def load(env_file: Path = Path(".env")) -> Config:
    values = read_env(env_file)
    for name in ("PEEL_BOT_TOKEN", "DATABASE_URL"):
        if not values.get(name):
            raise SystemExit(f"{name} is missing. See .env.example.")
    return Config(
        token=values["PEEL_BOT_TOKEN"],
        database_url=values["DATABASE_URL"],
        publisher=(values.get("PUBLISHER") or "Peel")[:128],
        worker_url=values.get("WORKER_URL", "").rstrip("/"),
        queue=values.get("TASKS_QUEUE", ""),
        service_account=values.get("TASKS_SERVICE_ACCOUNT", ""),
    )
