"""Tests for Slack's /write slash command (routers/slack.py, and the parsing
and signing helpers in backend/slack.py).

Requests are signed exactly as Slack signs them, and Slack's Web API is faked
behind httpx.MockTransport; the job's run is stubbed (runner.start_new), so
everything up to enqueueing the pipeline is the real code path.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx
import pytest
from arti_core.jobs.models import UserRole
from arti_core.jobs.registry import JobRegistry

from backend import runner
from backend import slack as slack_mod
from backend.api import config as config_mod
from backend.api.app import create_app
from backend.api.config import Settings
from backend.auth import hash_password
from backend.db import open_registry

_SECRET = "signing-secret"
# The real class, kept before the `fake` fixture swaps the module attribute.
_RealSlackClient = slack_mod.SlackClient


class FakeSlack:
    """users.info and chat.postMessage, held in memory."""

    def __init__(self) -> None:
        self.emails = {"U1": "writer@test.com", "U2": "stranger@test.com"}
        self.posts: list[dict] = []
        self.views: list[dict] = []
        self.users_info_error: str | None = None
        self.views_open_error: str | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/users.info":
            if self.users_info_error:
                return httpx.Response(200, json={"ok": False, "error": self.users_info_error})
            user = request.url.params["user"]
            profile = {"email": self.emails[user]} if user in self.emails else {}
            return httpx.Response(200, json={"ok": True, "user": {"id": user, "profile": profile}})
        if request.url.path == "/api/views.open":
            if self.views_open_error:
                return httpx.Response(200, json={"ok": False, "error": self.views_open_error})
            self.views.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        assert request.url.path == "/api/chat.postMessage"
        self.posts.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "channel": "C0", "ts": "1.000001"})


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "jobs.db"),
        config_path=tmp_path / "default.yaml",
        projects_dir=tmp_path / "projects",
        pipeline_config={"agents": {}},
        public_origin="https://writer.example",
        slack_bot_token="xoxb-test",
        slack_channel="#ag-writer",
        slack_signing_secret=_SECRET,
    )


@pytest.fixture
async def registry(settings) -> JobRegistry:
    reg = open_registry(settings)
    await reg.initialize()
    await reg.create_user(
        email="writer@test.com", password_hash=hash_password("pw-123456"), role=UserRole.USER
    )
    return reg


@pytest.fixture
def fake(monkeypatch) -> FakeSlack:
    fake = FakeSlack()
    monkeypatch.setattr(
        slack_mod,
        "SlackClient",
        lambda token, transport=None: _RealSlackClient(
            token, transport=httpx.MockTransport(fake.handler)
        ),
    )
    return fake


@pytest.fixture
def started(monkeypatch) -> AsyncMock:
    start = AsyncMock()
    monkeypatch.setattr(runner, "start_new", start)
    return start


@pytest.fixture
async def client(settings, registry, monkeypatch):
    monkeypatch.setattr(config_mod, "get_settings", lambda: settings)
    app = create_app(settings)
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
        app.router.lifespan_context(app),
    ):
        yield ac


def _signed(form: dict, *, secret: str = _SECRET, timestamp: int | None = None):
    body = urlencode(form).encode()
    ts = str(int(time.time()) if timestamp is None else timestamp)
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
    headers = {
        "content-type": "application/x-www-form-urlencoded",
        "x-slack-request-timestamp": ts,
        "x-slack-signature": sig,
    }
    return {"content": body, "headers": headers}


async def _write(client, text: str, user: str = "U1") -> httpx.Response:
    form = {"command": "/write", "text": text, "user_id": user, "channel_id": "C0"}
    return await client.post("/api/slack/commands", **_signed(form))


# ── Signature ─────────────────────────────────────────────────────────────────


class TestVerifySignature:
    def _sig(self, ts: str, body: bytes) -> str:
        return (
            "v0="
            + hmac.new(
                _SECRET.encode(), b"v0:" + ts.encode() + b":" + body, hashlib.sha256
            ).hexdigest()
        )

    def test_accepts_a_fresh_correct_signature(self):
        ok = slack_mod.verify_signature(
            _SECRET, timestamp="1000", body=b"a=1", signature=self._sig("1000", b"a=1"), now=1010
        )
        assert ok

    def test_rejects_a_tampered_body(self):
        assert not slack_mod.verify_signature(
            _SECRET, timestamp="1000", body=b"a=2", signature=self._sig("1000", b"a=1"), now=1010
        )

    def test_rejects_an_old_request_even_if_signed(self):
        assert not slack_mod.verify_signature(
            _SECRET, timestamp="1000", body=b"a=1", signature=self._sig("1000", b"a=1"), now=1400
        )

    def test_rejects_a_non_numeric_timestamp(self):
        assert not slack_mod.verify_signature(
            _SECRET, timestamp="soon", body=b"", signature="v0=x", now=1000
        )


# ── Parsing ───────────────────────────────────────────────────────────────────


class TestParseWriteCommand:
    def test_topic_only_uses_the_web_form_defaults(self):
        body = slack_mod.parse_write_command("Why octopuses dream")
        assert (body.topic, body.word_count, body.style) == (
            "Why octopuses dream",
            1200,
            "informative",
        )

    def test_words_and_style_options(self):
        body = slack_mod.parse_write_command(
            " Why octopuses dream | words=900 | Style = Holmes and Watson dialogue "
        )
        assert body.word_count == 900
        assert body.style == "Holmes and Watson dialogue"

    @pytest.mark.parametrize("text", ["", "   ", "help"])
    def test_empty_or_help_shows_usage(self, text):
        with pytest.raises(ValueError, match="/write <topic>"):
            slack_mod.parse_write_command(text)

    @pytest.mark.parametrize("option", ["colour=red", "words", "style="])
    def test_unknown_or_malformed_option(self, option):
        with pytest.raises(ValueError, match="Didn't understand"):
            slack_mod.parse_write_command(f"A topic | {option}")

    def test_non_numeric_words(self):
        with pytest.raises(ValueError, match="must be a number"):
            slack_mod.parse_write_command("A topic | words=lots")

    def test_out_of_range_values_are_reported(self):
        with pytest.raises(ValueError, match="word_count"):
            slack_mod.parse_write_command("A topic | words=5")
        with pytest.raises(ValueError, match="topic"):
            slack_mod.parse_write_command("ab")


# ── The endpoint ──────────────────────────────────────────────────────────────


class TestSlashCommand:
    async def test_starts_a_job_owned_by_the_matching_user(self, client, registry, fake, started):
        resp = await _write(client, "Why octopuses dream | words=900")
        assert resp.status_code == 200
        body = resp.json()
        assert body["response_type"] == "ephemeral"
        assert "Started *Why octopuses dream* (900 words, informative)" in body["text"]

        [job] = await registry.list_jobs()
        user = await registry.get_user_by_email("writer@test.com")
        assert job.owner_id == user.id
        assert job.preferences["word_count"] == 900
        started.assert_awaited_once()

    async def test_starts_the_jobs_thread(self, client, registry, fake, started):
        await _write(client, "Why octopuses dream | words=1200")
        [job] = await registry.list_jobs()
        [post] = fake.posts
        assert post["channel"] == "#ag-writer"
        assert "started by <@U1>" in post["text"]
        assert f"https://writer.example/jobs/{job.id}" in post["text"]
        thread = await registry.get_slack_thread(job.id)
        assert (thread.channel, thread.thread_ts) == ("C0", "1.000001")

    async def test_a_failed_thread_post_still_starts_the_job(
        self, client, registry, fake, started, monkeypatch, caplog
    ):
        async def _broken_post(self, channel, text, *, thread_ts=None):
            raise slack_mod.SlackError("not_in_channel")

        monkeypatch.setattr(_RealSlackClient, "post_message", _broken_post)
        resp = await _write(client, "Why octopuses dream | words=1200")
        assert "Started" in resp.json()["text"]
        assert len(await registry.list_jobs()) == 1
        assert "Could not start the Slack thread" in caplog.text

    async def test_unknown_email_is_refused(self, client, registry, fake, started):
        resp = await _write(client, "Why octopuses dream", user="U2")
        assert "isn't a Writer account" in resp.json()["text"]
        assert await registry.list_jobs() == []
        started.assert_not_awaited()

    async def test_profile_without_an_email_is_refused(self, client, registry, fake, started):
        resp = await _write(client, "Why octopuses dream", user="U-bot")
        assert "isn't a Writer account" in resp.json()["text"]

    async def test_users_info_failure_is_reported(self, client, registry, fake, started):
        fake.users_info_error = "missing_scope"
        resp = await _write(client, "Why octopuses dream | words=1200")
        assert "Couldn't look up your Slack profile" in resp.json()["text"]
        assert await registry.list_jobs() == []

    async def test_options_without_a_topic_reply_with_usage(self, client, registry, fake, started):
        resp = await _write(client, " | words=900")
        assert "/write <topic>" in resp.json()["text"]
        assert await registry.list_jobs() == []

    async def test_budget_refusal_is_relayed(
        self, client, registry, fake, started, settings, monkeypatch
    ):
        import dataclasses

        from backend import budget as budget_mod

        broke = dataclasses.replace(settings, budget_usd=1.0)
        monkeypatch.setattr(config_mod, "get_settings", lambda: broke)

        async def _spent(registry, live_costs=None):
            return 5.0

        monkeypatch.setattr(budget_mod, "compute_spent", _spent)
        resp = await _write(client, "Why octopuses dream | words=1200")
        assert "Couldn't start it: Budget exhausted" in resp.json()["text"]
        started.assert_not_awaited()

    async def test_unknown_command(self, client, fake, started):
        form = {"command": "/other", "text": "x", "user_id": "U1"}
        resp = await client.post("/api/slack/commands", **_signed(form))
        assert "Unknown command `/other`" in resp.json()["text"]

    async def test_bad_signature_is_401(self, client, registry, fake, started):
        form = {"command": "/write", "text": "Why octopuses dream", "user_id": "U1"}
        resp = await client.post("/api/slack/commands", **_signed(form, secret="wrong"))
        assert resp.status_code == 401
        assert await registry.list_jobs() == []

    async def test_stale_timestamp_is_401(self, client, fake, started):
        form = {"command": "/write", "text": "x", "user_id": "U1"}
        resp = await client.post(
            "/api/slack/commands", **_signed(form, timestamp=int(time.time()) - 3600)
        )
        assert resp.status_code == 401

    async def test_404_when_not_configured(self, client, settings, monkeypatch):
        import dataclasses

        off = dataclasses.replace(settings, slack_signing_secret=None)
        monkeypatch.setattr(config_mod, "get_settings", lambda: off)
        resp = await client.post("/api/slack/commands", content=b"")
        assert resp.status_code == 404


# ── The /write form ───────────────────────────────────────────────────────────


def _submission(values: dict, user: str = "U1") -> dict:
    payload = {
        "type": "view_submission",
        "user": {"id": user},
        "view": {"callback_id": "write_job", "state": {"values": values}},
    }
    return _signed({"payload": json.dumps(payload)})


def _values(topic="Why octopuses dream", words="900", style="storytelling", custom=None) -> dict:
    return {
        "topic": {"topic": {"value": topic}},
        "words": {"words": {"value": words}},
        "style": {"style": {"selected_option": {"value": style}}},
        "custom_style": {"custom_style": {"value": custom}},
    }


class TestWriteForm:
    async def test_write_without_options_opens_the_form_prefilled(
        self, client, registry, fake, started
    ):
        form = {
            "command": "/write",
            "text": "Why octopuses dream",
            "user_id": "U1",
            "trigger_id": "trig-1",
        }
        resp = await client.post("/api/slack/commands", **_signed(form))
        assert resp.status_code == 200 and resp.content == b""
        [opened] = fake.views
        assert opened["trigger_id"] == "trig-1"
        view = opened["view"]
        assert view["callback_id"] == "write_job"
        topic, words, style, custom = view["blocks"]
        assert topic["element"]["initial_value"] == "Why octopuses dream"
        assert words["element"]["initial_value"] == "1200"
        values = [o["value"] for o in style["element"]["options"]]
        assert values[0] == "informative" and "Holmes and Watson dialogue" in values
        assert style["element"]["initial_option"]["value"] == "informative"
        assert custom["optional"] is True
        assert await registry.list_jobs() == []

    async def test_bare_write_opens_an_empty_form(self, client, fake, started):
        await _write(client, "")
        assert "initial_value" not in fake.views[0]["view"]["blocks"][0]["element"]

    async def test_help_still_replies_with_usage(self, client, fake, started):
        resp = await _write(client, "help")
        assert "opens a form" in resp.json()["text"]
        assert fake.views == []

    async def test_form_needs_a_writer_account_first(self, client, fake, started):
        resp = await _write(client, "", user="U2")
        assert "isn't a Writer account" in resp.json()["text"]
        assert fake.views == []

    async def test_a_form_that_wont_open_falls_back_to_usage(self, client, fake, started):
        fake.views_open_error = "expired_trigger_id"
        resp = await _write(client, "Why octopuses dream")
        assert "Couldn't open the form" in resp.json()["text"]

    async def test_submitting_starts_the_job_with_the_chosen_style(
        self, client, registry, fake, started
    ):
        resp = await client.post("/api/slack/interactions", **_submission(_values()))
        assert resp.status_code == 200 and resp.content == b""  # closes the form
        [job] = await registry.list_jobs()
        assert job.topic == "Why octopuses dream"
        assert job.preferences == {"word_count": 900, "style": "storytelling"}
        assert "started by <@U1>" in fake.posts[0]["text"]
        started.assert_awaited_once()

    async def test_a_custom_style_wins_over_the_selection(self, client, registry, fake, started):
        await client.post(
            "/api/slack/interactions", **_submission(_values(custom=" a pirate captain's log "))
        )
        [job] = await registry.list_jobs()
        assert job.preferences["style"] == "a pirate captain's log"

    @pytest.mark.parametrize(
        ("values", "block", "message"),
        [
            (_values(topic="ab"), "topic", "at least 3"),
            (_values(words="50"), "words", "greater than or equal to 100"),
            (_values(words="lots"), "words", "whole number"),
        ],
    )
    async def test_problems_go_back_into_the_form(
        self, client, registry, fake, started, values, block, message
    ):
        resp = await client.post("/api/slack/interactions", **_submission(values))
        body = resp.json()
        assert body["response_action"] == "errors"
        assert message in body["errors"][block]
        assert await registry.list_jobs() == []

    async def test_missing_fields_fall_back_to_the_defaults(self, client, registry, fake, started):
        await client.post(
            "/api/slack/interactions",
            **_submission({"topic": {"topic": {"value": "Why octopuses dream"}}}),
        )
        [job] = await registry.list_jobs()
        assert job.preferences == {"word_count": 1200, "style": "informative"}

    async def test_an_unknown_submitter_is_told_in_the_form(self, client, registry, fake, started):
        resp = await client.post("/api/slack/interactions", **_submission(_values(), user="U2"))
        assert "isn't a Writer account" in resp.json()["errors"]["topic"]

    async def test_a_profile_lookup_failure_is_told_in_the_form(
        self, client, registry, fake, started
    ):
        fake.users_info_error = "missing_scope"
        resp = await client.post("/api/slack/interactions", **_submission(_values()))
        assert "Couldn't look up your Slack profile" in resp.json()["errors"]["topic"]

    async def test_a_budget_refusal_is_told_in_the_form(
        self, client, registry, fake, started, settings, monkeypatch
    ):
        import dataclasses

        from backend import budget as budget_mod

        monkeypatch.setattr(
            config_mod, "get_settings", lambda: dataclasses.replace(settings, budget_usd=1.0)
        )

        async def _spent(registry, live_costs=None):
            return 5.0

        monkeypatch.setattr(budget_mod, "compute_spent", _spent)
        resp = await client.post("/api/slack/interactions", **_submission(_values()))
        assert "Couldn't start it: Budget exhausted" in resp.json()["errors"]["topic"]
        started.assert_not_awaited()


async def test_the_web_form_gets_the_same_styles(client, registry):
    from backend.api.schemas import STYLE_PRESETS

    await client.post("/api/auth/login", json={"email": "writer@test.com", "password": "pw-123456"})
    resp = await client.get("/api/styles")
    assert resp.status_code == 200
    assert [(s["label"], s["value"]) for s in resp.json()] == STYLE_PRESETS
