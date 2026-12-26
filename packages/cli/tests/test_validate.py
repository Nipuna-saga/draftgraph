"""Tests for the `validate` command's error reporting (arti_cli/main.py)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from arti_cli.main import _describe_error, _validate_config


class _ApiError(Exception):
    def __init__(self, text: str = "raw", **attrs: object):
        super().__init__(text)
        for name, value in attrs.items():
            setattr(self, name, value)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        # OpenAI: body is the error object itself
        (_ApiError(status_code=400, body={"message": "bad param"}), "HTTP 400: bad param"),
        # Anthropic: body wraps it in "error"
        (_ApiError(status_code=401, body={"error": {"message": "bad key"}}), "HTTP 401: bad key"),
        # Google: message and code on the exception
        (_ApiError(code=402, message="no\ncredits"), "HTTP 402: no credits"),
        (RuntimeError("boom"), "boom"),
        (RuntimeError(), "RuntimeError"),
    ],
)
def test_describe_error(exc, expected):
    assert _describe_error(exc) == expected


def test_describe_error_truncates_long_messages():
    assert len(_describe_error(RuntimeError("x" * 1000))) == 300


async def test_validate_prints_the_reason_and_exits_nonzero(capsys):
    provider = MagicMock()
    provider.validate = AsyncMock(side_effect=_ApiError(code=402, message="[no] credits"))
    router = MagicMock()
    router.get_provider.return_value = provider
    config = {"agents": {"planner": {"provider": "google", "model": "gemini-x"}}}

    with (
        patch("arti_cli.main.load_dotenv"),
        patch("arti_cli.main._build_router", return_value=router),
        pytest.raises(SystemExit) as exit_info,
    ):
        await _validate_config(config)

    assert exit_info.value.code == 1
    out = " ".join(capsys.readouterr().out.split())
    assert "planner (gemini-x) — HTTP 402: [no] credits" in out
