# One image for every Nachi service; the command picks which one runs:
#   docker run nachi:dev nachi.agents.tutor --topology topologies/t2-compose.toml
# nexus-a2a comes from PyPI (--no-sources), exactly as an outside user installs it.
FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.12.6 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --no-sources --no-dev --no-install-project

COPY src ./src
COPY curriculum ./curriculum
COPY migrations ./migrations
COPY topologies ./topologies
COPY alembic.ini ./
RUN uv sync --no-sources --no-dev

RUN useradd --create-home --uid 1000 nachi && mkdir /data && chown nachi /data
USER nachi

ENV PATH="/app/.venv/bin:$PATH" \
    NACHI_DATA_DIR=/data \
    NACHI_DATABASE_URL=sqlite+aiosqlite:////data/learner.db

ENTRYPOINT ["python", "-m"]
CMD ["nachi.gateway", "--topology", "topologies/t2-compose.toml"]
