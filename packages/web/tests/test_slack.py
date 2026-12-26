"""Tests for Slack notifications (backend/slack.py).

Slack is faked behind httpx.MockTransport, so the real SlackClient — request
shape, Slack's ok=false error convention — runs end to end; only the network
is replaced.
"""

from __future__ import annotations

import json

import httpx
import pytest
from arti_core.jobs.gates import GateKind
from arti_core.jobs.models import JobStatus
from arti_core.jobs.registry import JobRegistry

from backend import slack
from backend.api.config import Settings
from backend.db import open_registry


class FakeSlack:
    """chat.postMessage, held in memory. Replies to `#writer` come back with
    the channel's id, as the real API does."""

    def __init__(self) -> None:
        self.posts: list[dict] = []
        self.error: str | None = None
        self.status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/chat.postMessage"
        assert request.headers["authorization"] == "Bearer xoxb-test"
        if self.status != 200:
            return httpx.Response(self.status, text="upstream trouble")
        if self.error:
            return httpx.Response(200, json={"ok": False, "error": self.error})
        body = json.loads(request.content)
        self.posts.append(body)
        return httpx.Response(
            200, json={"ok": True, "channel": "C0WRITER", "ts": f"1700000000.{len(self.posts):06d}"}
        )

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


@pytest.fixture
def fake() -> FakeSlack:
    return FakeSlack()


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "jobs.db"),
        config_path=tmp_path / "default.yaml",
        public_origin="https://writer.example.com/",
        slack_bot_token="xoxb-test",
        slack_channel="#writer",
    )


@pytest.fixture
async def registry(settings) -> JobRegistry:
    reg = open_registry(settings)
    await reg.initialize()
    return reg


@pytest.fixture
async def job(registry, tmp_path):
    return await registry.create_job(
        topic="Why <octopuses> & squid dream",
        preferences={},
        project_path=str(tmp_path / "p"),
        config={},
    )


async def _notify(settings, registry, job_id, fake, reason=None):
    await slack.notify_session_end(
        settings, registry, job_id, reason=reason, transport=fake.transport
    )


class TestSettings:
    def test_enabled_only_with_token_and_channel(self, tmp_path):
        base = {"db_path": "x", "config_path": tmp_path}
        assert not Settings(**base).slack_enabled
        assert not Settings(**base, slack_bot_token="xoxb").slack_enabled
        assert not Settings(**base, slack_channel="#c").slack_enabled
        assert Settings(**base, slack_bot_token="xoxb", slack_channel="#c").slack_enabled


class TestMessages:
    @pytest.mark.parametrize(
        ("kind", "ask"),
        [
            (GateKind.QUERY, "review the research queries"),
            (GateKind.ANGLE, "pick an angle"),
            (GateKind.IMAGE, "review the image prompts"),
        ],
    )
    async def test_parked_at_a_gate_names_the_gate(self, settings, registry, job, fake, kind, ask):
        await registry.create_gate(job.id, kind, {})
        await registry.update_job_status(job.id, JobStatus.AWAITING_INPUT)
        await _notify(settings, registry, job.id, fake)
        assert ask in fake.posts[0]["text"]

    async def test_awaiting_input_without_a_pending_gate_still_says_so(
        self, settings, registry, job, fake
    ):
        await registry.update_job_status(job.id, JobStatus.AWAITING_INPUT)
        await _notify(settings, registry, job.id, fake)
        assert "waiting for your input" in fake.posts[0]["text"]

    async def test_completed(self, settings, registry, job, fake):
        await registry.update_job_status(job.id, JobStatus.COMPLETED)
        await _notify(settings, registry, job.id, fake)
        assert "ready to preview and publish" in fake.posts[0]["text"]

    async def test_failed_includes_the_error_escaped(self, settings, registry, job, fake):
        await registry.update_job_status(job.id, JobStatus.FAILED, error="bad <html> & co")
        await _notify(settings, registry, job.id, fake)
        assert "failed: bad &lt;html&gt; &amp; co" in fake.posts[0]["text"]

    async def test_paused_includes_the_reason(self, settings, registry, job, fake):
        await registry.update_job_status(job.id, JobStatus.PAUSED)
        await _notify(settings, registry, job.id, fake, reason="Budget exceeded ($5.10 of $5.00)")
        assert "paused: Budget exceeded ($5.10 of $5.00)" in fake.posts[0]["text"]

    async def test_still_running_posts_nothing(self, settings, registry, job, fake):
        await registry.update_job_status(job.id, JobStatus.RUNNING)
        await _notify(settings, registry, job.id, fake)
        assert fake.posts == []

    async def test_topic_is_escaped_and_job_is_linked(self, settings, registry, job, fake):
        await registry.update_job_status(job.id, JobStatus.COMPLETED)
        await _notify(settings, registry, job.id, fake)
        text = fake.posts[0]["text"]
        assert text.startswith("*Why &lt;octopuses&gt; &amp; squid dream*")
        assert f"<https://writer.example.com/jobs/{job.id}|Open job>" in text
        assert fake.posts[0]["unfurl_links"] is False

    async def test_no_link_without_a_public_origin(self, settings, registry, job, fake):
        import dataclasses

        no_origin = dataclasses.replace(settings, public_origin=None)
        await registry.update_job_status(job.id, JobStatus.COMPLETED)
        await _notify(no_origin, registry, job.id, fake)
        assert "Open job" not in fake.posts[0]["text"]


class TestThreads:
    async def test_first_message_starts_a_thread_later_ones_reply(
        self, settings, registry, job, fake
    ):
        await registry.create_gate(job.id, GateKind.QUERY, {})
        await registry.update_job_status(job.id, JobStatus.AWAITING_INPUT)
        await _notify(settings, registry, job.id, fake)

        thread = await registry.get_slack_thread(job.id)
        assert thread is not None
        # Stored by id, not the #name it was posted to.
        assert (thread.channel, thread.thread_ts) == ("C0WRITER", "1700000000.000001")
        assert fake.posts[0]["channel"] == "#writer"
        assert "thread_ts" not in fake.posts[0]

        await registry.update_job_status(job.id, JobStatus.COMPLETED)
        await _notify(settings, registry, job.id, fake)
        reply = fake.posts[1]
        assert reply["channel"] == "C0WRITER"
        assert reply["thread_ts"] == "1700000000.000001"
        assert reply["reply_broadcast"] is True


class TestNeverBreaksTheJob:
    async def test_disabled_does_nothing(self, settings, registry, job, fake):
        import dataclasses

        off = dataclasses.replace(settings, slack_bot_token=None)
        await registry.update_job_status(job.id, JobStatus.COMPLETED)
        await _notify(off, registry, job.id, fake)
        assert fake.posts == []

    async def test_slack_error_is_logged_not_raised(self, settings, registry, job, fake, caplog):
        fake.error = "not_in_channel"
        await registry.update_job_status(job.id, JobStatus.COMPLETED)
        await _notify(settings, registry, job.id, fake)
        assert "Could not send the Slack notification" in caplog.text
        assert "not_in_channel" in caplog.text
        assert await registry.get_slack_thread(job.id) is None

    async def test_http_error_is_logged_not_raised(self, settings, registry, job, fake, caplog):
        fake.status = 503
        await registry.update_job_status(job.id, JobStatus.COMPLETED)
        await _notify(settings, registry, job.id, fake)
        assert "Could not send the Slack notification" in caplog.text

    async def test_unknown_job_is_logged_not_raised(self, settings, registry, fake, caplog):
        await _notify(settings, registry, "no-such-job", fake)
        assert "Could not send the Slack notification" in caplog.text
