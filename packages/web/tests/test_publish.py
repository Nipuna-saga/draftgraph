"""Tests for publishing to the site (backend/publish.py, routers/publish.py).

GitHub is faked with an in-memory repo behind httpx.MockTransport, so the
real GitHubClient code — request shapes, error handling — runs end to end;
only the network is replaced.
"""

from __future__ import annotations

import base64
import dataclasses
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from arti_core.jobs.models import JobStatus, PublicationStatus, UserRole
from arti_core.jobs.registry import JobRegistry
from arti_core.supply_chain import RenderedArticle

from backend import publish as publish_mod
from backend.api import config as config_mod
from backend.api.app import create_app
from backend.api.config import Settings
from backend.auth import hash_password
from backend.db import open_registry

_ADMIN_EMAIL = "admin@test.com"
_ADMIN_PASSWORD = "admin-password-123"
_REPO = "owner/site"
_SLUG = "the-default-title"


# ── Fake GitHub ───────────────────────────────────────────────────────────────


class FakeGitHub:
    """Just enough of the GitHub REST API for publishing, held in memory."""

    def __init__(self) -> None:
        self.articles = ["existing-article.mdx", "README.txt"]
        self.blobs: list[dict] = []
        self.trees: list[dict] = []
        self.commits: list[dict] = []
        self.refs: dict[str, str] = {}
        self.ref_patches: list[dict] = []
        self.pulls: dict[int, dict] = {}
        self.merges: list[dict] = []
        self.deployments: dict[str, list[dict]] = {}
        self.statuses: dict[int, list[dict]] = {}
        self.fail: dict[tuple[str, str], tuple[int, str]] = {}
        self.calls: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.method
        path = request.url.path.removeprefix(f"/repos/{_REPO}")
        self.calls.append((method, path))
        if (method, path) in self.fail:
            code, text = self.fail[(method, path)]
            return httpx.Response(code, text=text)
        body = json.loads(request.content) if request.content else {}

        if method == "GET" and path == "/contents/content/articles":
            return httpx.Response(
                200,
                json=[{"name": n, "type": "file"} for n in self.articles]
                + [{"name": "x", "type": "dir"}],
            )
        if method == "GET" and path == "/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "base-sha"}})
        if method == "GET" and path == "/git/commits/base-sha":
            return httpx.Response(200, json={"tree": {"sha": "base-tree"}})
        if method == "POST" and path == "/git/blobs":
            self.blobs.append(body)
            return httpx.Response(201, json={"sha": f"blob-{len(self.blobs)}"})
        if method == "POST" and path == "/git/trees":
            self.trees.append(body)
            return httpx.Response(201, json={"sha": "new-tree"})
        if method == "GET" and path.startswith("/contents/content/articles/"):
            # A file as committed on a branch: follow ref → commit → tree.
            ref = self.refs.get(f"refs/heads/{request.url.params['ref']}")
            if ref is None:
                return httpx.Response(404, json={"message": "Not Found"})
            tree = self.trees[int(ref.removeprefix("commit-")) - 1]["tree"]
            wanted = path.removeprefix("/contents/")
            for entry in tree:
                if entry["path"] == wanted and "content" in entry:
                    encoded = base64.b64encode(entry["content"].encode()).decode()
                    return httpx.Response(200, json={"content": encoded})
            return httpx.Response(404, json={"message": "Not Found"})
        if method == "POST" and path == "/git/commits":
            self.commits.append(body)
            return httpx.Response(201, json={"sha": f"commit-{len(self.commits)}"})
        if method == "POST" and path == "/git/refs":
            if body["ref"] in self.refs:
                return httpx.Response(422, json={"message": "Reference already exists"})
            self.refs[body["ref"]] = body["sha"]
            return httpx.Response(201, json={})
        if method == "PATCH" and path.startswith("/git/refs/heads/"):
            self.ref_patches.append(body)
            self.refs["refs/" + path.removeprefix("/git/refs/")] = body["sha"]
            return httpx.Response(200, json={})
        if method == "POST" and path == "/pulls":
            number = len(self.pulls) + 1
            self.pulls[number] = {"state": "open", "merged": False, **body}
            return httpx.Response(
                201,
                json={"number": number, "html_url": f"https://github.com/{_REPO}/pull/{number}"},
            )
        if method == "GET" and path.startswith("/pulls/"):
            return httpx.Response(200, json=self.pulls[int(path.split("/")[2])])
        if method == "PUT" and path.endswith("/merge"):
            number = int(path.split("/")[2])
            self.merges.append({"number": number, **body})
            self.pulls[number].update(state="closed", merged=True)
            return httpx.Response(200, json={"merged": True})
        if method == "GET" and path == "/deployments":
            return httpx.Response(200, json=self.deployments.get(request.url.params["sha"], []))
        if method == "GET" and path.startswith("/deployments/"):
            return httpx.Response(200, json=self.statuses.get(int(path.split("/")[2]), []))
        return httpx.Response(404, json={"message": f"unhandled {method} {path}"})

    def client(self) -> publish_mod.GitHubClient:
        return publish_mod.GitHubClient(_REPO, "token", transport=httpx.MockTransport(self.handler))


# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "jobs.db"),
        config_path=tmp_path / "default.yaml",
        projects_dir=tmp_path / "projects",
        pipeline_config={"agents": {}},
        publish_repo=_REPO,
        publish_github_token="token",
        publish_site_url="https://site.example/",
        public_origin="https://writer.example",
    )


@pytest.fixture
async def registry(settings) -> JobRegistry:
    reg = open_registry(settings)
    await reg.initialize()
    return reg


@pytest.fixture
def github(monkeypatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(publish_mod, "make_client", lambda settings: fake.client())

    provider = MagicMock()
    provider.complete = AsyncMock(return_value=json.dumps(["science", "space"]))

    async def _provider(settings, registry):
        return provider

    monkeypatch.setattr(publish_mod, "_tag_provider", _provider)
    return fake


@pytest.fixture
async def client(settings, registry, monkeypatch) -> httpx.AsyncClient:
    monkeypatch.setattr(config_mod, "get_settings", lambda: settings)
    await registry.create_user(
        email=_ADMIN_EMAIL, password_hash=hash_password(_ADMIN_PASSWORD), role=UserRole.ADMIN
    )
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://test") as ac,
        app.router.lifespan_context(app),
    ):
        resp = await ac.post(
            "/api/auth/login", json={"email": _ADMIN_EMAIL, "password": _ADMIN_PASSWORD}
        )
        assert resp.status_code == 200
        yield ac


def _write_job_folder(root, *, with_image: bool = True) -> None:
    (root / "plan").mkdir(parents=True)
    (root / "seo").mkdir()
    (root / "final").mkdir()
    (root / "plan" / "chosen_plan.json").write_text(
        json.dumps(
            {
                "chosen_angle": {"title": "The Default Title", "description": "An angle."},
                "headline_options": ["The Default Title"],
            }
        )
    )
    (root / "seo" / "seo_report.json").write_text(
        json.dumps(
            {
                "title_tag": {"suggested": "The Default Title"},
                "meta_description": {"suggested": "A crisp meta description."},
                "primary_keyword": {"keyword": "science"},
                "secondary_keywords": [{"keyword": "space"}],
            }
        )
    )
    (root / "state.json").write_text(json.dumps({"preferences": {"style": "informative"}}))
    (root / "final" / "article.md").write_text("![x](../images/main.png)\n\nBody text.")
    if with_image:
        (root / "images").mkdir()
        (root / "images" / "main.png").write_bytes(b"png-bytes")


async def _completed_job(registry, tmp_path, owner_id=None, status=JobStatus.COMPLETED):
    project = tmp_path / "project"
    _write_job_folder(project)
    job = await registry.create_job(
        topic="A topic", preferences={}, project_path=str(project), config={}, owner_id=owner_id
    )
    await registry.update_job_status(job.id, status)
    return await registry.get_job(job.id)


# ── GitHubClient ──────────────────────────────────────────────────────────────


class TestGitHubClient:
    async def test_existing_slugs_only_counts_mdx_files(self):
        fake = FakeGitHub()
        gh = fake.client()
        assert await gh.existing_slugs("main") == {"existing-article"}
        await gh.aclose()

    async def test_open_pull_request_makes_one_commit_with_every_file(self, tmp_path):
        fake = FakeGitHub()
        image = tmp_path / "main.png"
        image.write_bytes(b"png-bytes")
        rendered = RenderedArticle(slug=_SLUG, title="T", mdx="---\n---\nbody", images=[image])

        pr = await fake.client().open_pull_request(
            rendered, base="main", title="Publish: T", body="b"
        )

        assert pr.number == 1
        assert pr.branch == f"publish/{_SLUG}"
        assert pr.head_sha == "commit-1"
        assert fake.blobs == [
            {"content": base64.b64encode(b"png-bytes").decode(), "encoding": "base64"}
        ]
        tree = fake.trees[0]
        assert tree["base_tree"] == "base-tree"
        assert tree["tree"][0]["path"] == f"content/articles/{_SLUG}.mdx"
        assert tree["tree"][0]["content"] == "---\n---\nbody"
        assert tree["tree"][1] == {
            "path": f"public/images/articles/{_SLUG}/main.png",
            "mode": "100644",
            "type": "blob",
            "sha": "blob-1",
        }
        assert fake.commits[0]["parents"] == ["base-sha"]
        assert fake.refs == {f"refs/heads/publish/{_SLUG}": "commit-1"}
        assert fake.pulls[1]["head"] == f"publish/{_SLUG}"
        assert fake.pulls[1]["base"] == "main"

    async def test_open_pull_request_force_updates_a_leftover_branch(self, tmp_path):
        fake = FakeGitHub()
        fake.refs[f"refs/heads/publish/{_SLUG}"] = "old-commit"
        rendered = RenderedArticle(slug=_SLUG, title="T", mdx="m")

        await fake.client().open_pull_request(rendered, base="main", title="t", body="b")

        assert fake.ref_patches == [{"sha": "commit-1", "force": True}]
        assert fake.refs[f"refs/heads/publish/{_SLUG}"] == "commit-1"

    @pytest.mark.parametrize(
        ("pr", "expected"),
        [
            ({"state": "open", "merged": False}, PublicationStatus.OPEN),
            ({"state": "closed", "merged": True}, PublicationStatus.MERGED),
            ({"state": "closed", "merged": False}, PublicationStatus.CLOSED),
        ],
    )
    async def test_pull_status(self, pr, expected):
        fake = FakeGitHub()
        fake.pulls[3] = pr
        assert await fake.client().pull_status(3) == expected

    async def test_preview_url_none_without_deployments(self):
        assert await FakeGitHub().client().preview_url("sha") is None

    async def test_preview_url_none_while_still_building(self):
        fake = FakeGitHub()
        fake.deployments["sha"] = [{"id": 1}]
        fake.statuses[1] = [{"state": "in_progress"}]
        assert await fake.client().preview_url("sha") is None

    async def test_preview_url_from_a_successful_deployment(self):
        fake = FakeGitHub()
        fake.deployments["sha"] = [{"id": 1}, {"id": 2}]
        fake.statuses[1] = []
        fake.statuses[2] = [{"state": "success", "environment_url": "https://preview.example"}]
        assert await fake.client().preview_url("sha") == "https://preview.example"

    async def test_preview_url_falls_back_to_target_url(self):
        fake = FakeGitHub()
        fake.deployments["sha"] = [{"id": 1}]
        fake.statuses[1] = [{"state": "success", "target_url": "https://target.example"}]
        assert await fake.client().preview_url("sha") == "https://target.example"

    async def test_preview_url_skips_success_without_any_url(self):
        fake = FakeGitHub()
        fake.deployments["sha"] = [{"id": 1}]
        fake.statuses[1] = [{"state": "success"}]
        assert await fake.client().preview_url("sha") is None

    async def test_merge_squashes(self):
        fake = FakeGitHub()
        fake.pulls[1] = {"state": "open", "merged": False}
        await fake.client().merge(1, "Publish: x")
        assert fake.merges == [
            {"number": 1, "merge_method": "squash", "commit_title": "Publish: x"}
        ]

    async def test_error_carries_githubs_message(self):
        fake = FakeGitHub()
        fake.fail[("GET", "/pulls/1")] = (401, json.dumps({"message": "Bad credentials"}))
        with pytest.raises(publish_mod.PublishError, match="401.*Bad credentials"):
            await fake.client().pull_status(1)

    async def test_error_with_non_json_body(self):
        fake = FakeGitHub()
        fake.fail[("GET", "/pulls/1")] = (502, "upstream down")
        with pytest.raises(publish_mod.PublishError, match="upstream down"):
            await fake.client().pull_status(1)


# ── Helpers ───────────────────────────────────────────────────────────────────


class TestHelpers:
    def test_make_client_uses_configured_repo(self, settings):
        gh = publish_mod.make_client(settings)
        assert isinstance(gh, publish_mod.GitHubClient)

    async def test_tag_provider_none_without_any_tag_role(self, settings, registry):
        assert await publish_mod._tag_provider(settings, registry) is None

    async def test_tag_provider_prefers_the_first_available_role(
        self, settings, registry, monkeypatch
    ):
        import arti_core.models.router as router_mod

        router = MagicMock()
        router.has_role.side_effect = lambda role: role == "seo_agent"
        router.get_provider.return_value = "provider"
        monkeypatch.setattr(router_mod, "ModelRouter", lambda config: router)

        assert await publish_mod._tag_provider(settings, registry) == "provider"
        router.get_provider.assert_called_once_with("seo_agent")

    def test_pr_body_links_job_and_lists_warnings(self, tmp_path):
        job = MagicMock(id="job-1", topic="Bees")
        rendered = RenderedArticle(slug="s", title="T", mdx="", warnings=["Article is short"])
        body = publish_mod._pr_body(job, rendered, "https://writer.example/")
        assert "**Bees**" in body
        assert "https://writer.example/jobs/job-1" in body
        assert "- Article is short" in body

    def test_pr_body_without_origin_or_warnings(self):
        job = MagicMock(id="job-1", topic="Bees")
        body = publish_mod._pr_body(job, RenderedArticle(slug="s", title="T", mdx=""), None)
        assert "/jobs/" not in body
        assert "Warnings" not in body

    def test_live_url_none_without_site_url(self, settings):
        assert (
            publish_mod._live_url(dataclasses.replace(settings, publish_site_url=None), "s") is None
        )


# ── API ───────────────────────────────────────────────────────────────────────


class TestPublishApi:
    async def test_get_is_null_before_publishing(self, client, registry, tmp_path, github):
        job = await _completed_job(registry, tmp_path)
        resp = await client.get(f"/api/jobs/{job.id}/publication")
        assert resp.status_code == 200
        assert resp.json() is None

    async def test_unconfigured_returns_503(
        self, client, registry, tmp_path, settings, monkeypatch
    ):
        monkeypatch.setattr(
            config_mod, "get_settings", lambda: dataclasses.replace(settings, publish_repo=None)
        )
        job = await _completed_job(registry, tmp_path)
        resp = await client.post(f"/api/jobs/{job.id}/publication")
        assert resp.status_code == 503

    async def test_only_completed_jobs_can_be_published(self, client, registry, tmp_path, github):
        job = await _completed_job(registry, tmp_path, status=JobStatus.PAUSED)
        resp = await client.post(f"/api/jobs/{job.id}/publication")
        assert resp.status_code == 409
        assert github.calls == []

    async def test_non_admin_cannot_publish_their_own_job(self, client, registry, tmp_path, github):
        user = await registry.create_user(
            email="u@test.com", password_hash=hash_password("password123"), role=UserRole.USER
        )
        await client.post(
            "/api/auth/login", json={"email": "u@test.com", "password": "password123"}
        )
        job = await _completed_job(registry, tmp_path, owner_id=user.id)

        assert (await client.post(f"/api/jobs/{job.id}/publication")).status_code == 403
        assert (await client.post(f"/api/jobs/{job.id}/publication/merge")).status_code == 403

    async def test_open_creates_pr_and_is_idempotent(self, client, registry, tmp_path, github):
        job = await _completed_job(registry, tmp_path)

        resp = await client.post(f"/api/jobs/{job.id}/publication")
        assert resp.status_code == 201
        data = resp.json()
        assert data["status"] == "open"
        assert data["slug"] == _SLUG
        assert data["pr_url"] == f"https://github.com/{_REPO}/pull/1"
        assert data["preview_url"] is None
        assert any("short" in w for w in data["warnings"])
        assert "https://writer.example/jobs/" in github.pulls[1]["body"]

        again = await client.post(f"/api/jobs/{job.id}/publication")
        assert again.status_code == 201
        assert again.json()["pr_number"] == 1
        assert len(github.pulls) == 1
        # Nothing changed, so nothing was pushed: no second commit, no rebuild.
        assert len(github.commits) == 1

    async def test_reopening_pushes_a_changed_render_to_the_same_pr(
        self, client, registry, tmp_path, github
    ):
        job = await _completed_job(registry, tmp_path)
        first = (await client.post(f"/api/jobs/{job.id}/publication")).json()
        pub = await registry.get_latest_publication(job.id)
        await registry.update_publication(pub.id, preview_url="https://old-preview.example/x")

        # The publisher now renders something different (e.g. it was fixed).
        (tmp_path / "project" / "final" / "article.md").write_text("Body text, revised.")
        again = await client.post(f"/api/jobs/{job.id}/publication")

        assert again.status_code == 201
        assert again.json()["pr_number"] == first["pr_number"]
        assert len(github.pulls) == 1
        assert len(github.commits) == 2
        assert github.refs[f"refs/heads/publish/{_SLUG}"] == "commit-2"
        updated = await registry.get_latest_publication(job.id)
        assert updated.head_sha == "commit-2"
        assert updated.preview_url is None  # the old preview showed the old commit

    async def test_reopening_after_the_slug_changed_is_409(
        self, client, registry, tmp_path, github
    ):
        job = await _completed_job(registry, tmp_path)
        await client.post(f"/api/jobs/{job.id}/publication")
        seo_path = tmp_path / "project" / "seo" / "seo_report.json"
        seo = json.loads(seo_path.read_text())
        seo["title_tag"] = {"suggested": "A Different Title"}
        seo_path.write_text(json.dumps(seo))

        resp = await client.post(f"/api/jobs/{job.id}/publication")
        assert resp.status_code == 409
        assert "close that PR" in resp.json()["detail"]
        assert len(github.commits) == 1

    async def test_validation_errors_block_the_pr(self, client, registry, tmp_path, github):
        github.articles.append(f"{_SLUG}.mdx")
        job = await _completed_job(registry, tmp_path)

        resp = await client.post(f"/api/jobs/{job.id}/publication")
        assert resp.status_code == 422
        assert any("conflicts with existing article" in e for e in resp.json()["detail"])
        assert github.pulls == {}

    async def test_github_failure_on_open_is_502(self, client, registry, tmp_path, github):
        github.fail[("GET", "/git/ref/heads/main")] = (
            401,
            json.dumps({"message": "Bad credentials"}),
        )
        job = await _completed_job(registry, tmp_path)
        resp = await client.post(f"/api/jobs/{job.id}/publication")
        assert resp.status_code == 502
        assert "Bad credentials" in resp.json()["detail"]
        assert await registry.get_latest_publication(job.id) is None

    async def test_get_picks_up_the_preview_once_vercel_is_done(
        self, client, registry, tmp_path, github
    ):
        job = await _completed_job(registry, tmp_path)
        await client.post(f"/api/jobs/{job.id}/publication")

        assert (await client.get(f"/api/jobs/{job.id}/publication")).json()["preview_url"] is None

        github.deployments["commit-1"] = [{"id": 9}]
        github.statuses[9] = [{"state": "success", "environment_url": "https://preview.example"}]
        data = (await client.get(f"/api/jobs/{job.id}/publication")).json()
        assert data["preview_url"] == f"https://preview.example/{_SLUG}"

        # Known now — no further deployment lookups on later polls.
        github.calls.clear()
        await client.get(f"/api/jobs/{job.id}/publication")
        assert ("GET", "/deployments") not in github.calls

    async def test_get_notices_a_merge_done_on_github(self, client, registry, tmp_path, github):
        job = await _completed_job(registry, tmp_path)
        await client.post(f"/api/jobs/{job.id}/publication")
        github.pulls[1].update(state="closed", merged=True)

        data = (await client.get(f"/api/jobs/{job.id}/publication")).json()
        assert data["status"] == "merged"
        assert data["live_url"] == f"https://site.example/{_SLUG}"
        assert data["merged_at"] is not None

        # Merged is final — no more GitHub calls for it.
        github.calls.clear()
        await client.get(f"/api/jobs/{job.id}/publication")
        assert github.calls == []

    async def test_get_returns_stale_data_when_github_is_down(
        self, client, registry, tmp_path, github
    ):
        job = await _completed_job(registry, tmp_path)
        await client.post(f"/api/jobs/{job.id}/publication")
        github.fail[("GET", "/pulls/1")] = (500, "boom")

        resp = await client.get(f"/api/jobs/{job.id}/publication")
        assert resp.status_code == 200
        assert resp.json()["status"] == "open"

    async def test_merge_puts_it_live(self, client, registry, tmp_path, github):
        job = await _completed_job(registry, tmp_path)
        await client.post(f"/api/jobs/{job.id}/publication")

        resp = await client.post(f"/api/jobs/{job.id}/publication/merge")
        assert resp.status_code == 200
        assert resp.json()["status"] == "merged"
        assert resp.json()["live_url"] == f"https://site.example/{_SLUG}"
        assert github.merges[0]["number"] == 1

        # Merging again is a no-op, and publishing again is refused.
        again = await client.post(f"/api/jobs/{job.id}/publication/merge")
        assert again.status_code == 200
        assert len(github.merges) == 1
        reopen = await client.post(f"/api/jobs/{job.id}/publication")
        assert reopen.status_code == 409
        assert "Already published" in reopen.json()["detail"]

    async def test_merge_without_publication_is_409(self, client, registry, tmp_path, github):
        job = await _completed_job(registry, tmp_path)
        resp = await client.post(f"/api/jobs/{job.id}/publication/merge")
        assert resp.status_code == 409

    async def test_merge_closed_pr_is_409_and_publish_again_opens_a_new_one(
        self, client, registry, tmp_path, github
    ):
        job = await _completed_job(registry, tmp_path)
        await client.post(f"/api/jobs/{job.id}/publication")
        github.pulls[1].update(state="closed", merged=False)

        resp = await client.post(f"/api/jobs/{job.id}/publication/merge")
        assert resp.status_code == 409
        assert "closed without merging" in resp.json()["detail"]

        reopened = await client.post(f"/api/jobs/{job.id}/publication")
        assert reopened.status_code == 201
        assert reopened.json()["pr_number"] == 2
        assert github.ref_patches  # reused the leftover branch

    async def test_github_failure_on_merge_is_502(self, client, registry, tmp_path, github):
        job = await _completed_job(registry, tmp_path)
        await client.post(f"/api/jobs/{job.id}/publication")
        github.fail[("PUT", "/pulls/1/merge")] = (
            405,
            json.dumps({"message": "Pull Request is not mergeable"}),
        )

        resp = await client.post(f"/api/jobs/{job.id}/publication/merge")
        assert resp.status_code == 502
        assert "not mergeable" in resp.json()["detail"]
        pub = await registry.get_latest_publication(job.id)
        assert pub is not None
        assert pub.status == PublicationStatus.OPEN


async def test_file_content_reports_a_github_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    gh = publish_mod.GitHubClient(_REPO, "token", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(publish_mod.PublishError, match="contents/a.mdx failed \\(500\\)"):
            await gh.file_content("a.mdx", "main")
    finally:
        await gh.aclose()
