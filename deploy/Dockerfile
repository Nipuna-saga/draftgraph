# Built with the repo root as context: `docker build -f deploy/Dockerfile .`
# (docker-compose files in this directory set `context: ..`).
#
# One image serves three roles (api / worker / migrate), selected by the
# command each docker-compose service runs — the code and dependencies are
# identical, only the entrypoint differs.
#
# Layers are ordered so third-party dependencies (large, rarely changing) are
# installed before any of this repo's source is copied. A code-only change
# rebuilds — and a registry pull re-downloads — just the last few small
# layers, not the whole dependency set.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.12.3 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

# 1. Dependencies only, from the lock file. Every member's pyproject.toml is
#    needed for uv to read the workspace, but no member is installed yet.
COPY pyproject.toml uv.lock ./
COPY packages/core/pyproject.toml packages/core/pyproject.toml
COPY packages/cli/pyproject.toml packages/cli/pyproject.toml
COPY packages/web/pyproject.toml packages/web/pyproject.toml
RUN uv sync --frozen --no-dev --package arti-web --no-install-workspace

# 2. This repo's code: the core library and the web backend (the CLI isn't
#    part of the deployed app). Then install the two members themselves —
#    editable, so the dev stack's bind mounts over /app/packages/... take
#    effect; in production the source is simply what's baked in here.
COPY packages/core packages/core
COPY packages/web/backend packages/web/backend
COPY config config
RUN uv sync --frozen --no-dev --package arti-web

ENV PATH=/app/.venv/bin:$PATH \
    AGENTIC_REPO=/app

EXPOSE 8000
