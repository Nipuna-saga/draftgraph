"""Admin-only user management: how invite-only accounts get created.

There's no self-serve signup — an admin creates every account through this
API (and the SPA's admin screen). Only list + create in this phase; update/
deactivate is a natural follow-up, not needed for the first cut.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from backend.api.deps import AdminDep, RegistryDep
from backend.api.schemas import (
    CreateModelProfileRequest,
    CreateUserRequest,
    ModelProfileOut,
    ModelSettingOut,
    ModelUsageHistoryOut,
    OpenRouterModelOut,
    UpdateModelSettingRequest,
    UserOut,
    WorkerStatusOut,
)
from backend.auth import hash_password
from backend.openrouter import fetch_openrouter_catalog
from backend.workers import list_worker_status

router = APIRouter(prefix="/admin", tags=["admin"])


async def _resolve_model_setting(role: str, registry: RegistryDep) -> ModelSettingOut | None:
    """The role's current provider/model — an admin override if one exists,
    else config/default.yaml's static assignment. None if `role` isn't a
    recognized role at all."""
    from backend.api.config import get_settings

    override = next((s for s in await registry.list_model_settings() if s.role == role), None)
    if override is not None:
        return ModelSettingOut.from_setting(override)

    cfg = get_settings().pipeline_config.get("agents", {}).get(role)
    if cfg is None:
        return None
    return ModelSettingOut(role=role, provider=cfg["provider"], model=cfg["model"])


@router.get("/users", response_model=list[UserOut])
async def list_users(admin: AdminDep, registry: RegistryDep) -> list[UserOut]:
    return [UserOut.from_user(u) for u in await registry.list_users()]


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def create_user(body: CreateUserRequest, admin: AdminDep, registry: RegistryDep) -> UserOut:
    existing = await registry.get_user_by_email(body.email)
    if existing is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Email already registered")

    user = await registry.create_user(
        email=body.email, password_hash=hash_password(body.password), role=body.role
    )
    return UserOut.from_user(user)


async def _resolve_all_model_settings(registry: RegistryDep) -> list[ModelSettingOut]:
    """Every known role — config/default.yaml's static default for roles with
    no admin override yet, the override itself for roles that have one — so
    a caller always gets the full set, not just the ones someone's touched.
    Shared by the model-settings list endpoint and "save current as
    profile", which needs a complete snapshot to be reproducible later
    regardless of what config/default.yaml looks like at apply-time."""
    # Local import, resolved at call time so tests can monkeypatch
    # backend.api.config.get_settings — same pattern as jobs.py's write endpoints.
    from backend.api.config import get_settings

    defaults = get_settings().pipeline_config.get("agents", {})
    overrides = {s.role: s for s in await registry.list_model_settings()}

    out = []
    for role, cfg in defaults.items():
        override = overrides.get(role)
        if override is not None:
            out.append(ModelSettingOut.from_setting(override))
        else:
            out.append(ModelSettingOut(role=role, provider=cfg["provider"], model=cfg["model"]))
    return out


@router.get("/model-settings", response_model=list[ModelSettingOut])
async def list_model_settings(admin: AdminDep, registry: RegistryDep) -> list[ModelSettingOut]:
    return await _resolve_all_model_settings(registry)


@router.put("/model-settings/{role}", response_model=ModelSettingOut)
async def update_model_setting(
    role: str, body: UpdateModelSettingRequest, admin: AdminDep, registry: RegistryDep
) -> ModelSettingOut:
    setting = await registry.upsert_model_setting(role, body.provider, body.model)
    return ModelSettingOut.from_setting(setting)


@router.delete("/model-settings/{role}", response_model=ModelSettingOut)
async def reset_model_setting(role: str, admin: AdminDep, registry: RegistryDep) -> ModelSettingOut:
    """Clears the admin override so the role falls back to config/
    default.yaml's assignment again."""
    await registry.delete_model_setting(role)
    resolved = await _resolve_model_setting(role, registry)
    if resolved is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Unknown role '{role}'")
    return resolved


@router.get("/openrouter/models", response_model=list[OpenRouterModelOut])
async def list_openrouter_models(admin: AdminDep) -> list[OpenRouterModelOut]:
    catalog = await fetch_openrouter_catalog()
    return [OpenRouterModelOut.from_catalog_entry(m) for m in catalog]


@router.get("/model-settings/{role}/usage-history", response_model=ModelUsageHistoryOut)
async def get_model_usage_history(
    role: str, admin: AdminDep, registry: RegistryDep
) -> ModelUsageHistoryOut:
    """This role's own historical average tokens/call, from every completed
    stage it has ever run — used to estimate cost for a candidate model
    before switching. 404 for an unrecognized role; a *recognized* role with
    no runs yet still returns 200 with sample_calls=0, not a 404."""
    current = await _resolve_model_setting(role, registry)
    if current is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Unknown role '{role}'")

    avg_input, avg_output, sample_calls = await registry.get_role_usage_stats(role)
    return ModelUsageHistoryOut(
        provider=current.provider,
        model=current.model,
        avg_input_tokens=avg_input,
        avg_output_tokens=avg_output,
        sample_calls=sample_calls,
    )


@router.get("/model-profiles", response_model=list[ModelProfileOut])
async def list_model_profiles(admin: AdminDep, registry: RegistryDep) -> list[ModelProfileOut]:
    return [ModelProfileOut.from_profile(p) for p in await registry.list_model_profiles()]


@router.post("/model-profiles", response_model=ModelProfileOut, status_code=status.HTTP_201_CREATED)
async def create_model_profile(
    body: CreateModelProfileRequest, admin: AdminDep, registry: RegistryDep
) -> ModelProfileOut:
    """Snapshots every role's *currently effective* provider/model (override
    or config default, via _resolve_all_model_settings) under a name, so
    applying it later reproduces this exact combination — not just "whatever
    had an active override at save time"."""
    existing = {p.name for p in await registry.list_model_profiles()}
    if body.name in existing:
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail=f"A profile named '{body.name}' already exists"
        )

    current = await _resolve_all_model_settings(registry)
    assignments = {s.role: {"provider": s.provider, "model": s.model} for s in current}
    profile = await registry.create_model_profile(body.name, assignments)
    return ModelProfileOut.from_profile(profile)


@router.post("/model-profiles/{profile_id}/apply", response_model=list[ModelSettingOut])
async def apply_model_profile(
    profile_id: str, admin: AdminDep, registry: RegistryDep
) -> list[ModelSettingOut]:
    """Upserts a model_settings override for every role in the profile —
    always creates explicit overrides, even for a role whose assignment
    happens to match config/default.yaml already, so the profile's
    combination survives a later YAML change."""
    profile = await registry.get_model_profile(profile_id)
    if profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"No profile with id '{profile_id}'")

    for role, assignment in profile.assignments.items():
        await registry.upsert_model_setting(role, assignment["provider"], assignment["model"])
    return await _resolve_all_model_settings(registry)


@router.delete("/model-profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_model_profile(profile_id: str, admin: AdminDep, registry: RegistryDep) -> None:
    await registry.delete_model_profile(profile_id)


@router.get("/workers", response_model=list[WorkerStatusOut])
async def get_workers(admin: AdminDep, registry: RegistryDep) -> list[WorkerStatusOut]:
    """What each worker process is doing right now — idle, or which job and
    which stage of it, without tailing logs. Empty list on a SQLite
    deployment: jobs run in-process there (backend/runner.py), so there's no
    procrastinate worker fleet to report on."""
    from backend.api.config import get_settings
    from backend.db import is_postgres

    settings = get_settings()
    if not is_postgres(settings):
        return []
    assert settings.db_url is not None  # is_postgres() already confirmed this
    statuses = await list_worker_status(settings.db_url, registry)
    return [WorkerStatusOut.from_status(s) for s in statuses]
