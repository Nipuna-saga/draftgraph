"""Tests for Slack button clicks (routers/slack.py's /interactions) and the
buttons themselves (backend/slack.py's blocks).

Clicks are signed exactly as Slack signs them; Slack's Web API and the
click's response_url are faked behind httpx.MockTransport. Starlette runs a
response's background tasks before the ASGI call returns, so each request
below has been fully handled — response_url reply included — once it's
awaited. Resuming the pipeline is stubbed (runner.start_resume); GitHub is
stubbed at backend.publish's three entry points, which test_publish.py
covers against a fake GitHub.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import time
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx
import pytest
from arti_core.jobs.gates import GateKind, GateStatus
from arti_core.jobs.models import JobStatus, PublicationStatus, UserRole
from arti_core.jobs.registry import JobRegistry

from backend import publish as publish_mod
from backend import runner
from backend import slack as slack_mod
from backend.api import config as config_mod
from backend.api.app import create_app
from backend.api.config import Settings
from backend.auth import hash_password
from backend.db import open_registry

_SECRET = "signing-secret"
_RESPONSE_URL = "https://hooks.slack.com/actions/T0/1/abc"
_RealSlackClient = slack_mod.SlackClient
# Hashed once: password hashing is deliberately slow, and nothing here logs in.
_PASSWORD_HASH = hash_password("pw-123456")


class FakeSlack:
    """users.info, chat.postMessage, and response_url replies, in memory."""

    def __init__(self) -> None:
        self.emails = {
            "U-OWNER": "owner@test.com",
            "U-ADMIN": "admin@test.com",
            "U-OTHER": "other@test.com",
        }
        self.posts: list[dict] = []
        self.responses: list[dict] = []
        self.users_info_error: str | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "hooks.slack.com":
            assert "authorization" not in request.headers
            self.responses.append(json.loads(request.content))
            return httpx.Response(200, text="ok")
        if request.url.path == "/api/users.info":
            if self.users_info_error:
                return httpx.Response(200, json={"ok": False, "error": self.users_info_error})
            user = request.url.params["user"]
            profile = {"email": self.emails[user]} if user in self.emails else {}
            return httpx.Response(200, json={"ok": True, "user": {"id": user, "profile": profile}})
        assert request.url.path == "/api/chat.postMessage"
        self.posts.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "channel": "C0", "ts": "1.000001"})

    @property
    def response(self) -> dict:
        [only] = self.responses
        return only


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
        publish_repo="owner/site",
        publish_github_token="token",
    )


@pytest.fixture
async def registry(settings) -> JobRegistry:
    reg = open_registry(settings)
    await reg.initialize()
    for email, role in (
        ("owner@test.com", UserRole.USER),
        ("admin@test.com", UserRole.ADMIN),
        ("other@test.com", UserRole.USER),
    ):
        await reg.create_user(email=email, password_hash=_PASSWORD_HASH, role=role)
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
def resumed(monkeypatch) -> AsyncMock:
    resume = AsyncMock()
    monkeypatch.setattr(runner, "start_resume", resume)
    return resume


@pytest.fixture
async def client(settings, registry, monkeypatch):
    monkeypatch.setattr(config_mod, "get_settings", lambda: settings)
    app = create_app(settings)
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
        app.router.lifespan_context(app),
    ):
        yield ac


@pytest.fixture
async def job(registry, tmp_path):
    owner = await registry.get_user_by_email("owner@test.com")
    return await registry.create_job(
        topic="Why octopuses dream",
        preferences={},
        project_path=str(tmp_path / "p"),
        config={},
        owner_id=owner.id,
    )


async def _parked(registry, job, kind: GateKind, payload: dict):
    gate = await registry.create_gate(job.id, kind, payload)
    await registry.update_job_status(job.id, JobStatus.AWAITING_INPUT)
    return gate


def _click(action_id: str, value: dict, user: str = "U-OWNER") -> dict:
    payload = {
        "type": "block_actions",
        "user": {"id": user},
        "response_url": _RESPONSE_URL,
        "actions": [{"action_id": action_id, "value": json.dumps(value)}],
    }
    body = urlencode({"payload": json.dumps(payload)}).encode()
    ts = str(int(time.time()))
    sig = (
        "v0=" + hmac.new(_SECRET.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
    )
    return {
        "content": body,
        "headers": {
            "content-type": "application/x-www-form-urlencoded",
            "x-slack-request-timestamp": ts,
            "x-slack-signature": sig,
        },
    }


async def _post_click(client, action_id: str, value: dict, user: str = "U-OWNER"):
    resp = await client.post("/api/slack/interactions", **_click(action_id, value, user))
    assert resp.status_code == 200
    return resp


# ── The buttons on notifications ──────────────────────────────────────────────


class TestBlocks:
    async def test_query_gate_lists_queries_with_an_approve_button(
        self, settings, registry, job, fake
    ):
        gate = await _parked(registry, job, GateKind.QUERY, {"queries": ["q <1>", "q2"]})
        await slack_mod.notify_session_end(settings, registry, job.id)
        [post] = fake.posts
        assert "review the research queries" in post["text"]
        listing = post["blocks"][1]["text"]["text"]
        assert "• q &lt;1&gt;" in listing and "• q2" in listing
        [approve] = post["blocks"][2]["elements"]
        assert approve["action_id"] == "gate_queries_approve"
        assert json.loads(approve["value"]) == {"j": job.id, "g": gate.id}

    async def test_angle_gate_has_a_choose_button_per_angle(self, settings, registry, job, fake):
        angles = [
            {"id": i, "title": f"T{i}", "description": "d", "target_audience": "a", "tone": "t"}
            for i in (1, 2)
        ]
        gate = await _parked(registry, job, GateKind.ANGLE, {"angles": angles})
        await slack_mod.notify_session_end(settings, registry, job.id)
        blocks = fake.posts[0]["blocks"]
        choices = [b["accessory"] for b in blocks if "accessory" in b]
        assert [json.loads(c["value"]) for c in choices] == [
            {"j": job.id, "g": gate.id, "a": 1},
            {"j": job.id, "g": gate.id, "a": 2},
        ]
        assert blocks[-1]["elements"][0]["action_id"] == "gate_angle_regenerate"

    async def test_image_gate_offers_approve_skip_regenerate(self, settings, registry, job, fake):
        prompts = [{"title": "Header", "placement": "Article header"}]
        await _parked(registry, job, GateKind.IMAGE, {"prompts": prompts})
        await slack_mod.notify_session_end(settings, registry, job.id)
        blocks = fake.posts[0]["blocks"]
        assert "*Header* — Article header" in blocks[1]["text"]["text"]
        assert [e["action_id"] for e in blocks[2]["elements"]] == [
            "gate_images_approve",
            "gate_images_skip",
            "gate_images_regenerate",
        ]

    async def test_empty_payloads_still_render(self, settings, registry, job, fake):
        await _parked(registry, job, GateKind.QUERY, {})
        await slack_mod.notify_session_end(settings, registry, job.id)
        assert fake.posts[0]["blocks"][1]["text"]["text"] == "_(none)_"

    async def test_long_section_text_is_truncated_to_slacks_limit(
        self, settings, registry, job, fake
    ):
        await _parked(registry, job, GateKind.QUERY, {"queries": ["x" * 500] * 10})
        await slack_mod.notify_session_end(settings, registry, job.id)
        text = fake.posts[0]["blocks"][1]["text"]["text"]
        assert len(text) == 3000 and text.endswith("…")

    async def test_finished_job_offers_open_preview(self, settings, registry, job, fake):
        await registry.update_job_status(job.id, JobStatus.COMPLETED)
        await slack_mod.notify_session_end(settings, registry, job.id)
        [button] = fake.posts[0]["blocks"][1]["elements"]
        assert button["action_id"] == "publish_open"

    async def test_no_preview_button_without_publishing(self, settings, registry, job, fake):
        no_publish = dataclasses.replace(settings, publish_github_token=None)
        await registry.update_job_status(job.id, JobStatus.COMPLETED)
        await slack_mod.notify_session_end(no_publish, registry, job.id)
        assert "blocks" not in fake.posts[0]

    async def test_respond_refuses_a_non_slack_url(self, fake):
        client = slack_mod.SlackClient("xoxb-test")
        try:
            with pytest.raises(slack_mod.SlackError, match="outside Slack"):
                await client.respond("https://evil.example/hook", {})
        finally:
            await client.aclose()


# ── Gate buttons ──────────────────────────────────────────────────────────────


class TestGateButtons:
    async def test_approve_queries_answers_with_the_proposed_ones(
        self, client, registry, job, fake, resumed
    ):
        gate = await _parked(registry, job, GateKind.QUERY, {"queries": ["a", "b"]})
        await _post_click(client, "gate_queries_approve", {"j": job.id, "g": gate.id})

        resolved = await registry.find_gate(job.id, GateKind.QUERY, GateStatus.RESOLVED)
        assert resolved.answer == {"queries": ["a", "b"]}
        resumed.assert_awaited_once()
        assert fake.response["replace_original"] is True
        assert fake.response["text"] == "*Why octopuses dream* — <@U-OWNER> approved the queries."

    async def test_choose_angle(self, client, registry, job, fake, resumed):
        angles = [{"id": 2, "title": "Dream <science>"}]
        gate = await _parked(registry, job, GateKind.ANGLE, {"angles": angles})
        await _post_click(client, "gate_angle_choose", {"j": job.id, "g": gate.id, "a": 2})
        resolved = await registry.find_gate(job.id, GateKind.ANGLE, GateStatus.RESOLVED)
        assert resolved.answer == {"angle_id": 2}
        assert "chose angle 2: Dream &lt;science&gt;" in fake.response["text"]

    @pytest.mark.parametrize(
        ("kind", "action_id", "answer", "verb"),
        [
            (
                GateKind.ANGLE,
                "gate_angle_regenerate",
                {"action": "regenerate"},
                "asked for other angles",
            ),
            (GateKind.IMAGE, "gate_images_approve", {"action": "approve"}, "approved the images"),
            (GateKind.IMAGE, "gate_images_skip", {"action": "skip"}, "skipped the images"),
            (
                GateKind.IMAGE,
                "gate_images_regenerate",
                {"action": "regenerate"},
                "asked for new image prompts",
            ),
        ],
    )
    async def test_other_gate_answers(
        self, client, registry, job, fake, resumed, kind, action_id, answer, verb
    ):
        gate = await _parked(registry, job, kind, {})
        await _post_click(client, action_id, {"j": job.id, "g": gate.id})
        resolved = await registry.find_gate(job.id, kind, GateStatus.RESOLVED)
        assert resolved.answer == answer
        assert verb in fake.response["text"]

    async def test_a_stale_button_is_refused(self, client, registry, job, fake, resumed):
        await _parked(registry, job, GateKind.QUERY, {"queries": ["a"]})
        await _post_click(client, "gate_queries_approve", {"j": job.id, "g": "an-older-gate"})
        assert fake.response["response_type"] == "ephemeral"
        assert fake.response["replace_original"] is False
        assert "already answered" in fake.response["text"]
        resumed.assert_not_awaited()

    async def test_no_pending_gate_is_refused(self, client, registry, job, fake, resumed):
        await _post_click(client, "gate_queries_approve", {"j": job.id, "g": "g"})
        assert "already answered" in fake.response["text"]

    async def test_a_validation_failure_is_relayed(self, client, registry, job, fake, resumed):
        gate = await _parked(registry, job, GateKind.QUERY, {"queries": []})
        await _post_click(client, "gate_queries_approve", {"j": job.id, "g": gate.id})
        assert (
            "Couldn't do that: A query gate needs a non-empty 'queries' list"
            in (fake.response["text"])
        )

    async def test_unknown_gate_action(self, client, registry, job, fake, resumed):
        gate = await _parked(registry, job, GateKind.QUERY, {"queries": ["a"]})
        await _post_click(client, "gate_nonsense", {"j": job.id, "g": gate.id})
        assert "Unknown action `gate_nonsense`" in fake.response["text"]


# ── Who may click ─────────────────────────────────────────────────────────────


class TestWhoMayClick:
    async def test_someone_elses_job_is_refused(self, client, registry, job, fake, resumed):
        gate = await _parked(registry, job, GateKind.QUERY, {"queries": ["a"]})
        await _post_click(client, "gate_queries_approve", {"j": job.id, "g": gate.id}, "U-OTHER")
        assert fake.response["text"] == "That isn't your job."
        resumed.assert_not_awaited()

    async def test_an_admin_may_answer_any_job(self, client, registry, job, fake, resumed):
        gate = await _parked(registry, job, GateKind.QUERY, {"queries": ["a"]})
        await _post_click(client, "gate_queries_approve", {"j": job.id, "g": gate.id}, "U-ADMIN")
        assert "<@U-ADMIN> approved the queries" in fake.response["text"]

    async def test_a_slack_user_without_an_account_is_refused(self, client, job, fake, resumed):
        await _post_click(client, "gate_queries_approve", {"j": job.id, "g": "g"}, "U-NOBODY")
        assert "isn't a Writer account" in fake.response["text"]

    async def test_a_profile_lookup_failure_is_reported(self, client, job, fake, resumed):
        fake.users_info_error = "missing_scope"
        await _post_click(client, "gate_queries_approve", {"j": job.id, "g": "g"})
        assert "Couldn't look up your Slack profile" in fake.response["text"]

    async def test_a_deleted_job_is_reported(self, client, fake, resumed):
        await _post_click(client, "gate_queries_approve", {"j": "gone", "g": "g"})
        assert fake.response["text"] == "That job no longer exists."


# ── Preview and publish ───────────────────────────────────────────────────────


async def _publication(registry, job, *, status=PublicationStatus.OPEN, preview=None):
    pub = await registry.create_publication(
        job.id,
        slug="octopuses",
        branch="publish/octopuses",
        pr_number=7,
        pr_url="https://github.com/owner/site/pull/7",
        head_sha="abc",
        created_by=None,
    )
    return await registry.update_publication(pub.id, status=status, preview_url=preview)


class TestPublishButtons:
    async def test_open_preview_posts_the_pr_with_publish_buttons(
        self, client, registry, job, fake, monkeypatch
    ):
        await registry.update_job_status(job.id, JobStatus.COMPLETED)
        pub = await _publication(registry, job)
        opened = AsyncMock(return_value=(pub, ["Tag 'x' isn't on the site yet"]))
        monkeypatch.setattr(publish_mod, "open_publication", opened)

        await _post_click(client, "publish_open", {"j": job.id}, "U-ADMIN")

        assert opened.await_args.args[3].email == "admin@test.com"
        reply = fake.response
        assert reply["replace_original"] is True
        assert "preview opened by <@U-ADMIN>" in reply["text"]
        assert "• Tag 'x' isn't on the site yet" in reply["text"]
        section, actions = reply["blocks"]
        assert "<https://github.com/owner/site/pull/7|PR #7>" in section["text"]["text"]
        assert "preview still building" in section["text"]["text"]
        assert [e["action_id"] for e in actions["elements"]] == [
            "publish_refresh",
            "publish_open",
            "publish_merge",
        ]
        merge = actions["elements"][2]
        assert merge["confirm"]["title"]["text"] == "Publish to the site?"

    async def test_only_an_admin_can_open_a_preview(self, client, registry, job, fake, monkeypatch):
        await registry.update_job_status(job.id, JobStatus.COMPLETED)
        opened = AsyncMock()
        monkeypatch.setattr(publish_mod, "open_publication", opened)
        await _post_click(client, "publish_open", {"j": job.id}, "U-OWNER")
        assert fake.response["text"] == "Only an admin can publish."
        opened.assert_not_awaited()

    async def test_unfinished_job_cant_be_previewed(self, client, registry, job, fake):
        await _post_click(client, "publish_open", {"j": job.id}, "U-ADMIN")
        assert "only finished jobs can be published" in fake.response["text"]

    async def test_publishing_not_configured(
        self, client, registry, job, fake, settings, monkeypatch
    ):
        off = dataclasses.replace(settings, publish_github_token=None)
        monkeypatch.setattr(config_mod, "get_settings", lambda: off)
        await _post_click(client, "publish_open", {"j": job.id}, "U-ADMIN")
        assert "Publishing isn't configured" in fake.response["text"]

    async def test_validation_errors_are_listed(self, client, registry, job, fake, monkeypatch):
        await registry.update_job_status(job.id, JobStatus.COMPLETED)
        monkeypatch.setattr(
            publish_mod,
            "open_publication",
            AsyncMock(side_effect=publish_mod.PublishValidationError(["slug exists", "no title"])),
        )
        await _post_click(client, "publish_open", {"j": job.id}, "U-ADMIN")
        assert fake.response["text"] == "It can't be published yet: slug exists; no title"

    async def test_github_errors_are_reported(self, client, registry, job, fake, monkeypatch):
        await registry.update_job_status(job.id, JobStatus.COMPLETED)
        monkeypatch.setattr(
            publish_mod,
            "open_publication",
            AsyncMock(side_effect=publish_mod.PublishError("bad token")),
        )
        await _post_click(client, "publish_open", {"j": job.id}, "U-ADMIN")
        assert fake.response["text"] == "Couldn't open the preview: bad token"

    async def test_show_preview_refreshes_the_links(self, client, registry, job, fake, monkeypatch):
        await _publication(registry, job)
        ready = await _publication(registry, job, preview="https://preview.example/octopuses")
        monkeypatch.setattr(publish_mod, "refresh_publication", AsyncMock(return_value=ready))
        await _post_click(client, "publish_refresh", {"j": job.id})
        section = fake.response["blocks"][0]["text"]["text"]
        assert "<https://preview.example/octopuses|View preview>" in section

    async def test_show_preview_after_a_merge_elsewhere(
        self, client, registry, job, fake, monkeypatch
    ):
        pub = await _publication(registry, job)
        merged = pub.model_copy(
            update={
                "status": PublicationStatus.MERGED,
                "live_url": "https://site.example/octopuses",
            }
        )
        monkeypatch.setattr(publish_mod, "refresh_publication", AsyncMock(return_value=merged))
        await _post_click(client, "publish_refresh", {"j": job.id})
        assert fake.response["text"] == (
            "*Why octopuses dream* :rocket: is live: <https://site.example/octopuses>"
        )
        assert "blocks" not in fake.response

    async def test_show_preview_of_a_closed_pr(self, client, registry, job, fake, monkeypatch):
        pub = await _publication(registry, job)
        closed = pub.model_copy(update={"status": PublicationStatus.CLOSED})
        monkeypatch.setattr(publish_mod, "refresh_publication", AsyncMock(return_value=closed))
        await _post_click(client, "publish_refresh", {"j": job.id})
        assert "was closed without publishing" in fake.response["text"]

    async def test_show_preview_github_error(self, client, registry, job, fake, monkeypatch):
        await _publication(registry, job)
        monkeypatch.setattr(
            publish_mod,
            "refresh_publication",
            AsyncMock(side_effect=publish_mod.PublishError("rate limited")),
        )
        await _post_click(client, "publish_refresh", {"j": job.id})
        assert fake.response["text"] == "Couldn't check on the preview: rate limited"

    async def test_no_publication_yet(self, client, registry, job, fake):
        await _post_click(client, "publish_refresh", {"j": job.id})
        assert fake.response["text"] == "This job hasn't been opened for preview yet."

    async def test_publish_merges_and_says_who(self, client, registry, job, fake, monkeypatch):
        pub = await _publication(registry, job)
        merged = pub.model_copy(update={"status": PublicationStatus.MERGED, "live_url": None})
        merge = AsyncMock(return_value=merged)
        monkeypatch.setattr(publish_mod, "merge_publication", merge)
        await _post_click(client, "publish_merge", {"j": job.id}, "U-ADMIN")
        merge.assert_awaited_once()
        assert fake.response["text"] == (
            "*Why octopuses dream* :rocket: is live: <https://github.com/owner/site/pull/7>"
            " — published by <@U-ADMIN>"
        )

    async def test_only_an_admin_can_publish(self, client, registry, job, fake, monkeypatch):
        await _publication(registry, job)
        merge = AsyncMock()
        monkeypatch.setattr(publish_mod, "merge_publication", merge)
        await _post_click(client, "publish_merge", {"j": job.id}, "U-OWNER")
        assert fake.response["text"] == "Only an admin can publish."
        merge.assert_not_awaited()

    async def test_publish_conflict_is_reported(self, client, registry, job, fake, monkeypatch):
        await _publication(registry, job)
        monkeypatch.setattr(
            publish_mod,
            "merge_publication",
            AsyncMock(side_effect=publish_mod.PublishConflictError("already live")),
        )
        await _post_click(client, "publish_merge", {"j": job.id}, "U-ADMIN")
        assert fake.response["text"] == "Couldn't publish: already live"

    async def test_unknown_publish_action(self, client, registry, job, fake):
        await _publication(registry, job)
        await _post_click(client, "publish_sideways", {"j": job.id}, "U-ADMIN")
        assert fake.response["text"] == "Unknown action `publish_sideways`."


# ── The endpoint itself ───────────────────────────────────────────────────────


class TestInteractionEndpoint:
    async def test_bad_signature_is_401_and_does_nothing(self, client, registry, job, fake):
        request = _click("gate_queries_approve", {"j": job.id, "g": "g"})
        request["headers"]["x-slack-signature"] = "v0=forged"
        resp = await client.post("/api/slack/interactions", **request)
        assert resp.status_code == 401
        assert fake.responses == []

    async def test_other_interaction_types_are_acknowledged_and_ignored(self, client, fake):
        body = urlencode({"payload": json.dumps({"type": "view_submission"})}).encode()
        ts = str(int(time.time()))
        sig = (
            "v0="
            + hmac.new(_SECRET.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
        )
        resp = await client.post(
            "/api/slack/interactions",
            content=body,
            headers={
                "content-type": "application/x-www-form-urlencoded",
                "x-slack-request-timestamp": ts,
                "x-slack-signature": sig,
            },
        )
        assert resp.status_code == 200
        assert fake.responses == []

    async def test_an_unexpected_error_is_reported_not_raised(
        self, client, registry, job, fake, monkeypatch, caplog
    ):
        async def _explode(*a, **k):
            raise RuntimeError("database fell over")

        # On the class: the app opens its own registry instance at startup.
        monkeypatch.setattr(JobRegistry, "get_job", _explode)
        await _post_click(client, "gate_queries_approve", {"j": job.id, "g": "g"})
        assert "Something went wrong" in fake.response["text"]
        assert "Slack action gate_queries_approve failed" in caplog.text

    async def test_a_failing_response_url_is_only_logged(
        self, client, registry, job, fake, monkeypatch, caplog
    ):
        async def _down(self, response_url, body):
            raise httpx.ConnectError("hooks.slack.com unreachable")

        monkeypatch.setattr(_RealSlackClient, "respond", _down)
        await _post_click(client, "gate_queries_approve", {"j": job.id, "g": "g"})
        assert "Could not report the failure to Slack either" in caplog.text


async def test_submit_answer_refuses_a_gate_that_is_no_longer_pending(
    registry, job, settings, monkeypatch
):
    """The race the Slack handler's own check can't close: the gate is
    answered (and a new one created) between the handler's lookup and
    submit_answer — so submit_answer re-checks the id itself."""
    from fastapi import HTTPException

    from backend.api.routers.gates import submit_answer
    from backend.api.schemas import GateAnswer

    monkeypatch.setattr(config_mod, "get_settings", lambda: settings)
    await _parked(registry, job, GateKind.QUERY, {"queries": ["a"]})
    with pytest.raises(HTTPException) as exc:
        await submit_answer(registry, job, GateAnswer(queries=["a"]), gate_id="an-older-gate")
    assert exc.value.status_code == 409
    assert await registry.find_gate(job.id, GateKind.QUERY, GateStatus.RESOLVED) is None
