FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
WORKDIR /app
# Compiled ahead of time, because every cold start would otherwise pay for it.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1 PATH=/app/.venv/bin:$PATH
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-managed-python --no-install-project
COPY peel_bot ./peel_bot
RUN uv sync --frozen --no-dev --no-managed-python
RUN useradd --system peel
USER peel
ENTRYPOINT ["peel-bot"]
CMD ["web"]
