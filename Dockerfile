# Not yet tested: Docker isn't installed on the machine this was written on.
FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY peel_bot ./peel_bot
RUN uv sync --frozen --no-dev --no-managed-python
ENV DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
CMD ["/app/.venv/bin/peel-bot"]
