"""Seed the very first admin account.

There's no self-serve signup — every account is created through the
admin-only /api/admin/users endpoint (and the SPA's admin screen). That means
nothing can create the *first* account, since it requires an admin to already
exist. Run this once per deployment:

    python -m backend.scripts.create_admin --email you@example.com --password ...

Idempotent: re-running with an email that already exists is a no-op, not an
error, so it's safe to include in a deploy script without checking first.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass

from arti_core.jobs.models import UserRole

from backend.auth import hash_password
from backend.db import open_registry


async def _main(email: str, password: str) -> None:
    # Local import, resolved at call time rather than module load time, so
    # tests can monkeypatch backend.api.config.get_settings and have it take
    # effect — matching the pattern in backend/api/routers/jobs.py.
    from backend.api.config import get_settings

    settings = get_settings()
    registry = open_registry(settings)
    await registry.initialize()

    existing = await registry.get_user_by_email(email)
    if existing is not None:
        print(f"{email} already exists (role={existing.role.value}) — nothing to do.")
        return

    user = await registry.create_user(
        email=email, password_hash=hash_password(password), role=UserRole.ADMIN
    )
    print(f"Created admin {user.email} ({user.id})")


if __name__ == "__main__":  # pragma: no cover — CLI entrypoint, covered by _main's own tests
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", required=True)
    parser.add_argument(
        "--password", help="Prompted for interactively if omitted, to avoid shell history."
    )
    args = parser.parse_args()
    password = args.password or getpass.getpass("Password: ")
    asyncio.run(_main(args.email, password))
