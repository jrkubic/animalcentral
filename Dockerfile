# animalcentral itself (the map server and the watch loop), for `docker compose --profile app` (README, Running it
# in Docker). Multi-arch: python:3.12-slim and the uv image are built for amd64 and arm64, so the same file builds on a
# PC and on a 64-bit Raspberry Pi. Dependencies are installed from uv.lock before the source is copied, so a code
# change rebuilds in seconds.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

ENV PATH="/app/.venv/bin:$PATH"
# Run as a user, not root: the container only reads team files and talks to the database and vendors.
RUN useradd --system --uid 10001 animalcentral
USER animalcentral

ENTRYPOINT ["animalcentral"]
CMD ["--help"]
