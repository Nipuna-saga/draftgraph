"""Settings for the API process, resolved from environment variables.

Phase 0 reads the *pipeline repo's* existing `config/default.yaml` and SQLite
job registry, so the dashboard shows real jobs the CLI has already produced with
no migration. Phase 1 replaces `db_path` with a SQLAlchemy URL pointing at
Postgres (see the plan in the pipeline repo: docs/productionization_plan.md).

`AGENTIC_REPO` points at the checkout root (where `config/`, `data/` and
`projects/` live); it defaults to this monorepo's own root, and the Docker
image sets it explicitly.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

# Fallback when AGENTIC_SESSION_SECRET is unset. Fine for local dev — being a
# fixed string means sessions survive a process restart, unlike a freshly
# generated random value would. Real risk if it ships that way, which is why
# get_settings() warns loudly if this is still active on a Postgres deployment.
# Public by design (B105): it only ever signs local-dev cookies.
_DEV_SESSION_SECRET = "dev-insecure-secret-change-me"  # nosec B105

# The monorepo root: packages/web/backend/api/config.py → four levels up.
_REPO_ROOT = Path(__file__).resolve().parents[4]


def _pipeline_root() -> Path:
    """The checkout root, where config/ and data/ live."""
    return Path(os.getenv("AGENTIC_REPO") or _REPO_ROOT)


def _load_pipeline_config(path: Path) -> dict:
    if not path.exists():
        return {}
    with open(path) as f:
        return yaml.safe_load(f) or {}


@dataclass(frozen=True)
class Settings:
    """Immutable per-process settings."""

    db_path: str
    config_path: Path
    # Full SQLAlchemy URL, e.g. "postgresql+asyncpg://user:pass@host/db". When
    # set, this wins over db_path entirely — see open_registry() in
    # backend/db.py, the single place that decides between the two. Required
    # for the procrastinate-backed queue (Phase 5), which has no SQLite
    # connector; db_path alone still works for the interim in-process runner.
    db_url: str | None = None
    # Where web-created job folders go. The pipeline writes drafts, research and
    # images here; the interim in-process runner shares this disk with the API.
    projects_dir: Path = Path("projects")
    pipeline_config: dict = field(default_factory=dict)
    # Origins allowed to call the API from a browser. The SPA runs on a Vite dev
    # server during development, hence the localhost defaults.
    cors_origins: tuple[str, ...] = ("http://localhost:5173", "http://127.0.0.1:5173")
    # Hard spend ceiling across every job, enforced by the backend (not just
    # displayed): None means unlimited. Set for a shared/testing deployment
    # where you want a session to fail closed rather than run up a bill.
    budget_usd: float | None = None
    # Signs the session cookie (backend/auth.py). Must be set to a real secret
    # outside local dev — anyone who knows it can forge a session for any user.
    session_secret: str = _DEV_SESSION_SECRET
    # Cookies only sent over HTTPS. False for local http dev; set true behind
    # TLS in any real deployment.
    session_cookie_secure: bool = False
    # Publishing to the site (backend/publish.py). The site repo as
    # "owner/name", and a token that can push branches and open/merge PRs on
    # it — a fine-grained PAT scoped to that one repo (Contents + Pull
    # requests: read/write, Deployments: read). Publishing is disabled unless
    # both are set.
    publish_repo: str | None = None
    publish_github_token: str | None = None
    publish_base_branch: str = "main"
    # The live site's origin, for building an article's live URL (articles
    # are served at /<slug>). Optional — without it a merged publication
    # just links to its PR.
    publish_site_url: str | None = None
    # This app's own public origin, for linking a PR or a Slack message back
    # to its job.
    public_origin: str | None = None
    # Slack notifications (backend/slack.py): the bot's token (xoxb-...) and
    # the channel to post in — a channel id (C0123...) or a #name. Disabled
    # unless both are set.
    slack_bot_token: str | None = None
    slack_channel: str | None = None
    # Verifies requests Slack sends us (the /write command): the app's
    # signing secret, from its Basic Information page. Inbound Slack is off
    # unless this and slack_enabled are set.
    slack_signing_secret: str | None = None

    @property
    def publish_enabled(self) -> bool:
        return bool(self.publish_repo and self.publish_github_token)

    @property
    def slack_enabled(self) -> bool:
        return bool(self.slack_bot_token and self.slack_channel)

    @property
    def slack_commands_enabled(self) -> bool:
        return self.slack_enabled and bool(self.slack_signing_secret)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    pipeline_root = _pipeline_root()

    config_path = Path(os.getenv("AGENTIC_CONFIG") or pipeline_root / "config" / "default.yaml")
    pipeline_config = _load_pipeline_config(config_path)

    db_path = (
        os.getenv("AGENTIC_DB")
        or pipeline_config.get("storage", {}).get("db_path")
        or str(pipeline_root / "data" / "jobs.db")
    )
    db_url = os.getenv("AGENTIC_DB_URL") or None

    projects_dir = Path(os.getenv("AGENTIC_PROJECTS") or pipeline_root / "projects")

    budget_env = os.getenv("AGENTIC_BUDGET_USD")
    budget_usd = float(budget_env) if budget_env else None

    origins_env = os.getenv("AGENTIC_CORS_ORIGINS")
    cors_origins = (
        tuple(o.strip() for o in origins_env.split(",") if o.strip())
        if origins_env
        else Settings.cors_origins
    )

    session_secret = os.getenv("AGENTIC_SESSION_SECRET") or _DEV_SESSION_SECRET
    session_cookie_secure = os.getenv("AGENTIC_SESSION_COOKIE_SECURE", "").lower() in (
        "1",
        "true",
        "yes",
    )
    if session_secret == _DEV_SESSION_SECRET and db_url is not None:
        logger.warning(
            "AGENTIC_SESSION_SECRET is unset — using the insecure dev default "
            "while pointed at Postgres. Set a real secret before exposing this "
            "deployment to anyone."
        )

    return Settings(
        db_path=db_path,
        db_url=db_url,
        config_path=config_path,
        projects_dir=projects_dir,
        budget_usd=budget_usd,
        pipeline_config=pipeline_config,
        cors_origins=cors_origins,
        session_secret=session_secret,
        session_cookie_secure=session_cookie_secure,
        publish_repo=os.getenv("AGENTIC_PUBLISH_REPO") or None,
        publish_github_token=os.getenv("AGENTIC_PUBLISH_GITHUB_TOKEN") or None,
        publish_base_branch=os.getenv("AGENTIC_PUBLISH_BASE_BRANCH") or "main",
        publish_site_url=os.getenv("AGENTIC_PUBLISH_SITE_URL") or None,
        public_origin=os.getenv("PUBLIC_ORIGIN") or None,
        slack_bot_token=os.getenv("AGENTIC_SLACK_BOT_TOKEN") or None,
        slack_channel=os.getenv("AGENTIC_SLACK_CHANNEL") or None,
        slack_signing_secret=os.getenv("AGENTIC_SLACK_SIGNING_SECRET") or None,
    )
