from __future__ import annotations

import shutil
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Text, and_, cast, delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from arti_core.jobs.gates import Gate, GateKind, GateStatus
from arti_core.jobs.schema import (
    gates_table,
    jobs_table,
    metadata_obj,
    model_profiles_table,
    model_settings_table,
    publications_table,
    slack_threads_table,
    stages_table,
    users_table,
)

from .models import (
    Job,
    JobStatus,
    ModelProfile,
    ModelSetting,
    Publication,
    PublicationStatus,
    SlackThread,
    StageRecord,
    StageStatus,
    StageType,
    User,
    UserRole,
)


def _now() -> datetime:
    """Current time as an aware UTC datetime.

    Timestamp columns are real DateTime types (see schema.UTCDateTime), so values
    pass through as datetimes — no ISO-string round-tripping in either direction.
    """
    return datetime.now(UTC)


def _row_to_job(row: Mapping[str, Any]) -> Job:
    return Job(
        id=row["id"],
        short_id=row["short_id"],
        topic=row["topic"],
        preferences=row["preferences"],
        project_path=row["project_path"],
        status=JobStatus(row["status"]),
        current_stage=StageType(row["current_stage"]) if row["current_stage"] else None,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        completed_at=row["completed_at"],
        error=row["error"],
        config_snapshot=row["config_snapshot"],
        # Defensive: the column is nullable, and rows written before it had a
        # default would decode to None rather than an empty list.
        tags=row["tags"] or [],
        total_tokens_used=row["total_tokens_used"],
        total_api_calls=row["total_api_calls"],
        revision_count=row["revision_count"],
        final_score=row["final_score"],
        live_cost_usd=row["live_cost_usd"],
        live_input_tokens=row["live_input_tokens"],
        live_output_tokens=row["live_output_tokens"],
        final_article_markdown=row["final_article_markdown"],
        final_article_has_images=bool(row["final_article_has_images"]),
        owner_id=row["owner_id"],
        queue_job_id=row["queue_job_id"],
    )


def _row_to_user(row: Mapping[str, Any]) -> User:
    return User(
        id=row["id"],
        email=row["email"],
        password_hash=row["password_hash"],
        role=UserRole(row["role"]),
        created_at=row["created_at"],
    )


def _row_to_model_setting(row: Mapping[str, Any]) -> ModelSetting:
    return ModelSetting(
        role=row["role"],
        provider=row["provider"],
        model=row["model"],
        updated_at=row["updated_at"],
    )


def _row_to_model_profile(row: Mapping[str, Any]) -> ModelProfile:
    return ModelProfile(
        id=row["id"],
        name=row["name"],
        assignments=row["assignments"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_publication(row: Mapping[str, Any]) -> Publication:
    return Publication(
        id=row["id"],
        job_id=row["job_id"],
        slug=row["slug"],
        branch=row["branch"],
        pr_number=row["pr_number"],
        pr_url=row["pr_url"],
        head_sha=row["head_sha"],
        status=PublicationStatus(row["status"]),
        preview_url=row["preview_url"],
        live_url=row["live_url"],
        created_by=row["created_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        merged_at=row["merged_at"],
    )


def _row_to_gate(row: Mapping[str, Any]) -> Gate:
    return Gate(
        id=row["id"],
        job_id=row["job_id"],
        kind=GateKind(row["kind"]),
        payload=row["payload"],
        status=GateStatus(row["status"]),
        answer=row["answer"],
        created_at=row["created_at"],
        resolved_at=row["resolved_at"],
    )


def _row_to_stage(row: Mapping[str, Any]) -> StageRecord:
    return StageRecord(
        id=row["id"],
        job_id=row["job_id"],
        stage_type=StageType(row["stage_type"]),
        stage_label=row["stage_label"],
        status=StageStatus(row["status"]),
        started_at=row["started_at"],
        completed_at=row["completed_at"],
        duration_seconds=row["duration_seconds"],
        attempt_number=row["attempt_number"],
        agent_role=row["agent_role"],
        model_used=row["model_used"],
        tokens_used=row["tokens_used"],
        input_tokens=row["input_tokens"] or 0,
        output_tokens=row["output_tokens"] or 0,
        input_hash=row["input_hash"],
        output_path=row["output_path"],
        error=row["error"],
        metadata=row["metadata"] or {},
        created_at=row["created_at"],
    )


class AmbiguousJobIdError(Exception):
    pass


class JobNotFoundError(Exception):
    pass


class JobRegistry:
    """Central registry for all pipeline jobs.

    Backed by SQLAlchemy Core, so the same implementation serves both dialects:
    SQLite for the CLI (zero setup, a local file) and Postgres for the web app
    (concurrent writers across processes). Pass `db_path` for SQLite or an
    explicit `url` for anything else.
    """

    def __init__(self, db_path: str = "data/jobs.db", *, url: str | None = None):
        # `db_path` stays the primary parameter so every existing call site —
        # CLI, tests, and the web app — keeps working unchanged.
        self.db_path = db_path
        self.url = url or f"sqlite+aiosqlite:///{db_path}"
        self._is_sqlite = self.url.startswith("sqlite")

        # SQLite gets NullPool so each operation opens and closes its own
        # connection, matching the previous aiosqlite behavior. Pooling a
        # file-backed SQLite database across the scheduler's concurrent tasks
        # invites "database is locked". Postgres uses the default pool, which is
        # the entire point of moving there.
        #
        # pool_pre_ping + pool_recycle: a pooled connection idle long enough
        # gets silently dropped (Postgres, Docker networking, or anything in
        # between can do this), and without pre_ping SQLAlchemy hands it out
        # anyway — the request then fails with asyncpg's "connection is
        # closed" instead of transparently reconnecting. Harmless on SQLite's
        # NullPool (nothing to ping — every connection is already fresh).
        self._engine: AsyncEngine = create_async_engine(
            self.url,
            poolclass=NullPool if self._is_sqlite else None,
            pool_pre_ping=True,
            pool_recycle=1800,
        )

    async def dispose(self) -> None:
        """Release pooled connections. Worth calling on API/worker shutdown."""
        await self._engine.dispose()

    async def initialize(self) -> None:
        """Create tables and indexes if they don't exist. Call once on startup."""
        if self._is_sqlite:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        async with self._engine.begin() as conn:
            await conn.run_sync(metadata_obj.create_all)

    # ── Job CRUD ──────────────────────────────────────────────────────────────

    async def create_job(
        self,
        topic: str,
        preferences: dict,
        project_path: str,
        config: dict,
        owner_id: str | None = None,
    ) -> Job:
        full_id = str(uuid.uuid4())
        short_id = full_id.replace("-", "")[:8]
        now = _now()
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(jobs_table).values(
                    id=full_id,
                    short_id=short_id,
                    topic=topic,
                    preferences=preferences,
                    project_path=project_path,
                    status=JobStatus.CREATED.value,
                    created_at=now,
                    updated_at=now,
                    config_snapshot=config,
                    tags=[],
                    owner_id=owner_id,
                )
            )
        return Job(
            id=full_id,
            short_id=short_id,
            topic=topic,
            preferences=preferences,
            project_path=project_path,
            status=JobStatus.CREATED,
            created_at=now,
            updated_at=now,
            config_snapshot=config,
            owner_id=owner_id,
        )

    async def get_job(self, job_id: str) -> Job:
        """Fetch job by full or partial ID. Raises if not found or ambiguous."""
        async with self._engine.connect() as conn:
            # Try exact match first
            result = await conn.execute(select(jobs_table).where(jobs_table.c.id == job_id))
            row = result.mappings().first()
            if row:
                return _row_to_job(row)

            # Try prefix match
            result = await conn.execute(
                select(jobs_table).where(jobs_table.c.id.like(f"{job_id}%"))
            )
            rows = result.mappings().all()

        if not rows:
            raise JobNotFoundError(f"No job found matching '{job_id}'")
        if len(rows) > 1:
            ids = [r["short_id"] for r in rows]
            raise AmbiguousJobIdError(
                f"Multiple jobs match '{job_id}': {ids}. Use a longer prefix."
            )
        return _row_to_job(rows[0])

    async def update_job_status(
        self,
        job_id: str,
        status: JobStatus,
        error: str | None = None,
        current_stage: StageType | None = None,
    ) -> None:
        now = _now()
        completed_at = now if status == JobStatus.COMPLETED else None
        async with self._engine.begin() as conn:
            await conn.execute(
                update(jobs_table)
                .where(jobs_table.c.id == job_id)
                .values(
                    status=status.value,
                    error=error,
                    updated_at=now,
                    completed_at=func.coalesce(completed_at, jobs_table.c.completed_at),
                    current_stage=func.coalesce(
                        current_stage.value if current_stage else None,
                        jobs_table.c.current_stage,
                    ),
                )
            )

    async def list_jobs_with_live_usage(self) -> list[Job]:
        """Every job a worker is running right now, oldest first.

        Only meaningful when execution happens out-of-process (the
        procrastinate worker tier): the API process serving this query has no
        in-memory Orchestrator to ask, so "what's running and how much has it
        spent" has to come from here instead. live_cost_usd is set on every
        checkpoint and cleared the moment a session stops (see
        clear_live_usage), so a non-NULL value is exactly "still running".

        Several workers each run one job, so any number can be live at once —
        anything totalling spend must sum all of them, not pick one.
        """
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(jobs_table)
                .where(jobs_table.c.live_cost_usd.is_not(None))
                .order_by(jobs_table.c.created_at)
            )
            rows = result.mappings().all()
        return [_row_to_job(row) for row in rows]

    async def snapshot_live_usage(
        self, job_id: str, cost_usd: float, input_tokens: int, output_tokens: int
    ) -> None:
        """Record the in-flight session's spend so far. Called by whichever
        worker is running this job on every checkpoint — see schema.py's
        jobs_table comment on why this can't just be an in-process value."""
        async with self._engine.begin() as conn:
            await conn.execute(
                update(jobs_table)
                .where(jobs_table.c.id == job_id)
                .values(
                    live_cost_usd=cost_usd,
                    live_input_tokens=input_tokens,
                    live_output_tokens=output_tokens,
                )
            )

    async def clear_live_usage(self, job_id: str) -> None:
        """Called when a job stops running for any reason (done, parked,
        failed, cancelled) — a stale live-cost snapshot would otherwise look
        like the job is still spending money."""
        async with self._engine.begin() as conn:
            await conn.execute(
                update(jobs_table)
                .where(jobs_table.c.id == job_id)
                .values(live_cost_usd=None, live_input_tokens=None, live_output_tokens=None)
            )

    async def save_final_article(self, job_id: str, markdown: str, *, has_images: bool) -> None:
        """Mirror the finished article's markdown into the job row.

        Called from wherever final/article*.md is written to disk (the
        harmonize agent, and the images handler for the with-images variant),
        so a web tier's article endpoint can read it straight from Postgres
        instead of needing filesystem access to the job folder.
        """
        async with self._engine.begin() as conn:
            await conn.execute(
                update(jobs_table)
                .where(jobs_table.c.id == job_id)
                .values(final_article_markdown=markdown, final_article_has_images=has_images)
            )

    async def list_jobs(
        self,
        status: JobStatus | None = None,
        topic_search: str | None = None,
        tag: str | None = None,
        limit: int = 20,
        offset: int = 0,
        owner_id: str | None = None,
    ) -> list[Job]:
        conditions = []
        if status:
            conditions.append(jobs_table.c.status == status.value)
        if topic_search:
            conditions.append(jobs_table.c.topic.like(f"%{topic_search}%"))
        if owner_id is not None:
            conditions.append(jobs_table.c.owner_id == owner_id)
        if tag:
            # Substring match against the serialised JSON array. Crude, but the
            # only form that works identically on SQLite and Postgres; a real
            # containment operator would be Postgres-only.
            conditions.append(cast(jobs_table.c.tags, Text).like(f'%"{tag}"%'))

        # Built as SQLAlchemy expressions rather than an interpolated WHERE
        # string, which is what retired this method's `# nosec B608`.
        query = select(jobs_table)
        if conditions:
            query = query.where(and_(*conditions))
        query = query.order_by(jobs_table.c.created_at.desc()).limit(limit).offset(offset)

        async with self._engine.connect() as conn:
            result = await conn.execute(query)
            rows = result.mappings().all()
        return [_row_to_job(r) for r in rows]

    async def get_job_by_topic(self, topic: str) -> list[Job]:
        return await self.list_jobs(topic_search=topic, limit=100)

    # ── Users (Phase 4 auth) ─────────────────────────────────────────────────

    async def create_user(
        self, email: str, password_hash: str, role: UserRole = UserRole.USER
    ) -> User:
        full_id = str(uuid.uuid4())
        now = _now()
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(users_table).values(
                    id=full_id,
                    email=email,
                    password_hash=password_hash,
                    role=role.value,
                    created_at=now,
                )
            )
        return User(id=full_id, email=email, password_hash=password_hash, role=role, created_at=now)

    async def get_user_by_id(self, user_id: str) -> User | None:
        async with self._engine.connect() as conn:
            result = await conn.execute(select(users_table).where(users_table.c.id == user_id))
            row = result.mappings().first()
        return _row_to_user(row) if row else None

    async def get_user_by_email(self, email: str) -> User | None:
        async with self._engine.connect() as conn:
            result = await conn.execute(select(users_table).where(users_table.c.email == email))
            row = result.mappings().first()
        return _row_to_user(row) if row else None

    async def list_users(self) -> list[User]:
        async with self._engine.connect() as conn:
            result = await conn.execute(select(users_table).order_by(users_table.c.created_at))
            rows = result.mappings().all()
        return [_row_to_user(r) for r in rows]

    # ── Model settings (admin-configurable per-role model routing) ────────────

    async def list_model_settings(self) -> list[ModelSetting]:
        async with self._engine.connect() as conn:
            result = await conn.execute(select(model_settings_table))
            rows = result.mappings().all()
        return [_row_to_model_setting(r) for r in rows]

    async def upsert_model_setting(self, role: str, provider: str, model: str) -> ModelSetting:
        now = _now()
        async with self._engine.begin() as conn:
            result = await conn.execute(
                update(model_settings_table)
                .where(model_settings_table.c.role == role)
                .values(provider=provider, model=model, updated_at=now)
            )
            if result.rowcount == 0:
                await conn.execute(
                    insert(model_settings_table).values(
                        role=role, provider=provider, model=model, updated_at=now
                    )
                )
        return ModelSetting(role=role, provider=provider, model=model, updated_at=now)

    async def delete_model_setting(self, role: str) -> None:
        """Clears an admin override so the role falls back to config/
        default.yaml's assignment again. A no-op if there was no override."""
        async with self._engine.begin() as conn:
            await conn.execute(
                delete(model_settings_table).where(model_settings_table.c.role == role)
            )

    # ── Model profiles (named, saved model_settings combinations) ─────────────
    # `assignments` is taken as given — resolving it (merging config/
    # default.yaml's static defaults with any active model_settings
    # override for every role) is the caller's job, since the registry has
    # no notion of config/default.yaml. See backend/api/routers/admin.py's
    # _resolve_model_setting for that merge.

    async def list_model_profiles(self) -> list[ModelProfile]:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(model_profiles_table).order_by(model_profiles_table.c.name)
            )
            rows = result.mappings().all()
        return [_row_to_model_profile(r) for r in rows]

    async def get_model_profile(self, profile_id: str) -> ModelProfile | None:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(model_profiles_table).where(model_profiles_table.c.id == profile_id)
            )
            row = result.mappings().first()
        return _row_to_model_profile(row) if row else None

    async def create_model_profile(
        self, name: str, assignments: dict[str, dict[str, str]]
    ) -> ModelProfile:
        profile_id = str(uuid.uuid4())
        now = _now()
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(model_profiles_table).values(
                    id=profile_id,
                    name=name,
                    assignments=assignments,
                    created_at=now,
                    updated_at=now,
                )
            )
        return ModelProfile(
            id=profile_id, name=name, assignments=assignments, created_at=now, updated_at=now
        )

    async def delete_model_profile(self, profile_id: str) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                delete(model_profiles_table).where(model_profiles_table.c.id == profile_id)
            )

    # ── Publications (article → site-repo pull request) ──────────────────────
    # The registry only records what happened; talking to GitHub is the web
    # app's job (backend/publish.py), the same split as model profiles.

    async def create_publication(
        self,
        job_id: str,
        *,
        slug: str,
        branch: str,
        pr_number: int,
        pr_url: str,
        head_sha: str,
        created_by: str | None,
    ) -> Publication:
        pub_id = str(uuid.uuid4())
        now = _now()
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(publications_table).values(
                    id=pub_id,
                    job_id=job_id,
                    slug=slug,
                    branch=branch,
                    pr_number=pr_number,
                    pr_url=pr_url,
                    head_sha=head_sha,
                    status=PublicationStatus.OPEN.value,
                    created_by=created_by,
                    created_at=now,
                    updated_at=now,
                )
            )
        return Publication(
            id=pub_id,
            job_id=job_id,
            slug=slug,
            branch=branch,
            pr_number=pr_number,
            pr_url=pr_url,
            head_sha=head_sha,
            created_by=created_by,
            created_at=now,
            updated_at=now,
        )

    async def get_latest_publication(self, job_id: str) -> Publication | None:
        """The job's most recent publication — the one that matters, since an
        older one can only be a closed (abandoned) PR."""
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(publications_table)
                .where(publications_table.c.job_id == job_id)
                .order_by(publications_table.c.created_at.desc())
                .limit(1)
            )
            row = result.mappings().first()
        return _row_to_publication(row) if row else None

    async def update_publication(
        self,
        pub_id: str,
        *,
        status: PublicationStatus | None = None,
        preview_url: str | None = None,
        live_url: str | None = None,
    ) -> Publication:
        """Set whichever fields are given; None leaves a field unchanged (none
        of these ever go back to NULL once known). Moving to MERGED stamps
        merged_at."""
        now = _now()
        values: dict[str, Any] = {"updated_at": now}
        if status is not None:
            values["status"] = status.value
            if status == PublicationStatus.MERGED:
                values["merged_at"] = now
        if preview_url is not None:
            values["preview_url"] = preview_url
        if live_url is not None:
            values["live_url"] = live_url
        return await self._set_publication(pub_id, values)

    async def repoint_publication(self, pub_id: str, head_sha: str) -> Publication:
        """The PR's branch got a new commit (the article was re-rendered):
        record it, and forget the preview URL — it showed the old commit, and
        the new one's preview is found from head_sha like the first was."""
        return await self._set_publication(
            pub_id, {"head_sha": head_sha, "preview_url": None, "updated_at": _now()}
        )

    async def _set_publication(self, pub_id: str, values: dict[str, Any]) -> Publication:
        async with self._engine.begin() as conn:
            await conn.execute(
                update(publications_table).where(publications_table.c.id == pub_id).values(values)
            )
            result = await conn.execute(
                select(publications_table).where(publications_table.c.id == pub_id)
            )
            row = result.mappings().one()
        return _row_to_publication(row)

    # ── Slack threads ─────────────────────────────────────────────────────────

    async def get_slack_thread(self, job_id: str) -> SlackThread | None:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(slack_threads_table).where(slack_threads_table.c.job_id == job_id)
            )
            row = result.mappings().first()
        if row is None:
            return None
        return SlackThread(job_id=row["job_id"], channel=row["channel"], thread_ts=row["thread_ts"])

    async def save_slack_thread(self, job_id: str, *, channel: str, thread_ts: str) -> SlackThread:
        """Record the thread a job's first Slack message started. Called once
        per job; a second call for the same job is a bug and raises."""
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(slack_threads_table).values(
                    job_id=job_id, channel=channel, thread_ts=thread_ts, created_at=_now()
                )
            )
        return SlackThread(job_id=job_id, channel=channel, thread_ts=thread_ts)

    # ── Pipeline state checkpoint ─────────────────────────────────────────────

    async def save_state(self, job_id: str, state: dict) -> None:
        """Persist the PipelineState checkpoint for a job.

        Authoritative for resume. Takes a plain dict (from
        `PipelineState.model_dump(mode="json")`) so this layer stays unaware of
        the state model.
        """
        async with self._engine.begin() as conn:
            await conn.execute(
                update(jobs_table).where(jobs_table.c.id == job_id).values(state=state)
            )

    async def load_state(self, job_id: str) -> dict | None:
        """Return the stored checkpoint, or None if the job has none yet."""
        async with self._engine.connect() as conn:
            result = await conn.execute(select(jobs_table.c.state).where(jobs_table.c.id == job_id))
            row = result.first()
        return row[0] if row and row[0] else None

    async def set_queue_job_id(self, job_id: str, queue_job_id: int) -> None:
        """Records procrastinate's own bigint id for the session just
        deferred, so a later "Stop" call can find the right job to abort."""
        async with self._engine.begin() as conn:
            await conn.execute(
                update(jobs_table)
                .where(jobs_table.c.id == job_id)
                .values(queue_job_id=queue_job_id)
            )

    async def tag_job(self, job_id: str, tags: list[str]) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                update(jobs_table)
                .where(jobs_table.c.id == job_id)
                .values(tags=tags, updated_at=_now())
            )

    async def delete_job(self, job_id: str, delete_files: bool = False) -> None:
        job = await self.get_job(job_id)
        async with self._engine.begin() as conn:
            await conn.execute(delete(gates_table).where(gates_table.c.job_id == job.id))
            await conn.execute(
                delete(publications_table).where(publications_table.c.job_id == job.id)
            )
            await conn.execute(
                delete(slack_threads_table).where(slack_threads_table.c.job_id == job.id)
            )
            await conn.execute(delete(stages_table).where(stages_table.c.job_id == job.id))
            await conn.execute(delete(jobs_table).where(jobs_table.c.id == job.id))
        if delete_files and Path(job.project_path).exists():
            shutil.rmtree(job.project_path)

    # ── Human gates ───────────────────────────────────────────────────────────

    async def create_gate(self, job_id: str, kind: GateKind, payload: dict) -> Gate:
        """Record a decision the pipeline is waiting on a person for."""
        gate_id = str(uuid.uuid4())
        now = _now()
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(gates_table).values(
                    id=gate_id,
                    job_id=job_id,
                    kind=kind.value,
                    payload=payload,
                    status=GateStatus.PENDING.value,
                    created_at=now,
                )
            )
        return Gate(id=gate_id, job_id=job_id, kind=kind, payload=payload, created_at=now)

    async def find_gate(self, job_id: str, kind: GateKind, status: GateStatus) -> Gate | None:
        """Most recent gate of a kind in a given state, or None.

        A parked handler calls this on resume: a RESOLVED gate means the answer is
        available and it can proceed; a PENDING one means it should park again
        rather than create a duplicate.
        """
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(gates_table)
                .where(
                    and_(
                        gates_table.c.job_id == job_id,
                        gates_table.c.kind == kind.value,
                        gates_table.c.status == status.value,
                    )
                )
                .order_by(gates_table.c.created_at.desc())
                .limit(1)
            )
            row = result.mappings().first()
        return _row_to_gate(row) if row else None

    async def resolve_gate(self, gate_id: str, answer: dict) -> None:
        """Record the human's answer.

        Deliberately a single UPDATE so that, once a queue exists, resolving the
        gate and re-enqueueing the job can share one transaction — avoiding a
        window where the gate is answered but nothing picks the job back up
        (see productionization_plan.md §8).
        """
        async with self._engine.begin() as conn:
            await conn.execute(
                update(gates_table)
                .where(gates_table.c.id == gate_id)
                .values(
                    status=GateStatus.RESOLVED.value,
                    answer=answer,
                    resolved_at=_now(),
                )
            )

    async def consume_gate(self, gate_id: str) -> None:
        """Mark a resolved gate's answer as acted upon.

        The database-backed gate callables call this immediately after reading
        the answer, so a later gate of the same kind (an image "regenerate"
        round, say) can't replay it.
        """
        async with self._engine.begin() as conn:
            await conn.execute(
                update(gates_table)
                .where(gates_table.c.id == gate_id)
                .values(status=GateStatus.CONSUMED.value)
            )

    async def cancel_gates(self, job_id: str) -> None:
        """Mark every pending gate on a job cancelled — used when a job is
        abandoned so a stale prompt doesn't linger in the dashboard."""
        async with self._engine.begin() as conn:
            await conn.execute(
                update(gates_table)
                .where(
                    and_(
                        gates_table.c.job_id == job_id,
                        gates_table.c.status == GateStatus.PENDING.value,
                    )
                )
                .values(status=GateStatus.CANCELLED.value, resolved_at=_now())
            )

    # ── Stage CRUD ────────────────────────────────────────────────────────────

    async def create_stage(
        self,
        job_id: str,
        stage_type: StageType,
        label: str,
        agent_role: str | None = None,
        model_used: str | None = None,
    ) -> StageRecord:
        stage_id = str(uuid.uuid4())
        now = _now()
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(stages_table).values(
                    id=stage_id,
                    job_id=job_id,
                    stage_type=stage_type.value,
                    stage_label=label,
                    status=StageStatus.PENDING.value,
                    agent_role=agent_role,
                    model_used=model_used,
                    created_at=now,
                )
            )
        return StageRecord(
            id=stage_id,
            job_id=job_id,
            stage_type=stage_type,
            stage_label=label,
            agent_role=agent_role,
            model_used=model_used,
            created_at=now,
        )

    async def start_stage(self, stage_id: str, model_used: str | None = None) -> None:
        now = _now()
        async with self._engine.begin() as conn:
            await conn.execute(
                update(stages_table)
                .where(stages_table.c.id == stage_id)
                .values(
                    status=StageStatus.RUNNING.value,
                    started_at=now,
                    model_used=func.coalesce(model_used, stages_table.c.model_used),
                )
            )

    async def complete_stage(
        self,
        stage_id: str,
        tokens_used: int = 0,
        output_path: str | None = None,
        metadata: dict | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        now = _now()
        async with self._engine.begin() as conn:
            result = await conn.execute(
                select(stages_table.c.started_at, stages_table.c.job_id).where(
                    stages_table.c.id == stage_id
                )
            )
            row = result.mappings().first()

            duration = None
            if row and row["started_at"]:
                # Aware UTC on both dialects thanks to UTCDateTime, so this
                # subtraction can't hit the naive/aware TypeError.
                duration = (datetime.now(UTC) - row["started_at"]).total_seconds()

            await conn.execute(
                update(stages_table)
                .where(stages_table.c.id == stage_id)
                .values(
                    status=StageStatus.COMPLETED.value,
                    completed_at=now,
                    duration_seconds=duration,
                    tokens_used=tokens_used,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    output_path=output_path,
                    metadata=metadata or {},
                )
            )
            # Update job totals
            if row:
                await conn.execute(
                    update(jobs_table)
                    .where(jobs_table.c.id == row["job_id"])
                    .values(
                        total_tokens_used=jobs_table.c.total_tokens_used + tokens_used,
                        total_api_calls=jobs_table.c.total_api_calls + 1,
                        updated_at=now,
                    )
                )

    async def fail_stage(self, stage_id: str, error: str) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                update(stages_table)
                .where(stages_table.c.id == stage_id)
                .values(status=StageStatus.FAILED.value, error=error)
            )

    async def get_stages(self, job_id: str) -> list[StageRecord]:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(stages_table)
                .where(stages_table.c.job_id == job_id)
                .order_by(stages_table.c.created_at.asc())
            )
            rows = result.mappings().all()
        return [_row_to_stage(r) for r in rows]

    async def get_last_completed_stage(self, job_id: str) -> StageRecord | None:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(stages_table)
                .where(
                    and_(
                        stages_table.c.job_id == job_id,
                        stages_table.c.status == StageStatus.COMPLETED.value,
                    )
                )
                .order_by(stages_table.c.completed_at.desc())
                .limit(1)
            )
            row = result.mappings().first()
        return _row_to_stage(row) if row else None

    async def get_failed_stages(self, job_id: str) -> list[StageRecord]:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(stages_table).where(
                    and_(
                        stages_table.c.job_id == job_id,
                        stages_table.c.status == StageStatus.FAILED.value,
                    )
                )
            )
            rows = result.mappings().all()
        return [_row_to_stage(r) for r in rows]

    async def get_role_usage_stats(self, agent_role: str) -> tuple[float, float, int]:
        """(avg_input_tokens, avg_output_tokens, sample_count) across every
        completed stage ever run for this role — the basis for the model
        settings admin screen's cost estimate. (0.0, 0.0, 0) if the role has
        never completed a stage."""
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(
                    func.avg(stages_table.c.input_tokens),
                    func.avg(stages_table.c.output_tokens),
                    func.count(),
                ).where(
                    and_(
                        stages_table.c.agent_role == agent_role,
                        stages_table.c.status == StageStatus.COMPLETED.value,
                    )
                )
            )
            avg_input, avg_output, count = result.one()
        if not count:
            return (0.0, 0.0, 0)
        return (float(avg_input or 0.0), float(avg_output or 0.0), count)

    # ── Analytics ─────────────────────────────────────────────────────────────

    async def get_job_summary(self, job_id: str) -> dict:
        """Full summary: job info + all stages. Ready for Rich table display."""
        job = await self.get_job(job_id)
        stages = await self.get_stages(job_id)
        return {
            "job": job.model_dump(),
            "stages": [s.model_dump() for s in stages],
        }

    async def get_stage_timeline(self, job_id: str) -> list[dict]:
        stages = await self.get_stages(job_id)
        return [
            {
                "label": s.stage_label,
                "status": s.status.value,
                "duration_seconds": s.duration_seconds,
                "tokens_used": s.tokens_used,
                "model": s.model_used,
            }
            for s in stages
        ]
