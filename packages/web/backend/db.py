"""The one place that decides SQLite vs. Postgres for the web app.

Every `JobRegistry(...)` construction in this repo should go through
`open_registry` rather than picking `db_path=` or `url=` itself — otherwise
the choice drifts out of sync across the API, the worker, and tests.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from arti_core.jobs.registry import JobRegistry

if TYPE_CHECKING:
    from backend.api.config import Settings


def open_registry(settings: Settings) -> JobRegistry:
    """A JobRegistry pointed at whichever database this deployment uses.

    `db_url` (AGENTIC_DB_URL) wins when set — required for Postgres, since
    that's the only way to express a non-SQLite connection. `db_path` remains
    the zero-config default for local dev, matching the CLI's own SQLite file.
    """
    if settings.db_url:
        return JobRegistry(url=settings.db_url)
    return JobRegistry(db_path=settings.db_path)


def is_postgres(settings: Settings) -> bool:
    """Whether this deployment can run the procrastinate-backed queue (Phase
    5) and the Postgres LISTEN/NOTIFY broadcaster — both require real
    Postgres, unlike the rest of this app which works against SQLite too."""
    return settings.db_url is not None and settings.db_url.startswith("postgresql")
