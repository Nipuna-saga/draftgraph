"""Login/logout/me: the session-cookie lifecycle.

Sessions are a signed httpOnly cookie (backend/auth.py), not a JWT — the SPA
never reads or attaches it itself, the browser does that automatically, and
CORS already has allow_credentials=True configured for exactly this.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response, status

from backend.api.deps import CurrentUserDep, RegistryDep
from backend.api.schemas import LoginRequest, UserOut
from backend.auth import (
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE_SECONDS,
    create_session_token,
    verify_password,
)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=UserOut)
async def login(
    body: LoginRequest, registry: RegistryDep, request: Request, response: Response
) -> UserOut:
    user = await registry.get_user_by_email(body.email)
    if user is None or not verify_password(body.password, user.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")

    settings = request.app.state.settings
    token = create_session_token(user.id, settings.session_secret)
    response.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        httponly=True,
        samesite="lax",
        secure=settings.session_cookie_secure,
        max_age=SESSION_MAX_AGE_SECONDS,
        path="/",
    )
    return UserOut.from_user(user)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUserDep) -> UserOut:
    return UserOut.from_user(user)
