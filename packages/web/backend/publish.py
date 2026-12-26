"""Publishing a finished article to the site: a pull request, then a merge.

The site (a Next.js + MDX repo deployed by Vercel from git) needs no API of
its own — GitHub and Vercel already provide the whole flow:

1. **Open**: render the job with the pipeline's SupplyChainPublisher, commit
   the MDX + images to a `publish/<slug>` branch in one commit, open a PR.
2. **Preview**: Vercel builds a preview deployment for that branch and
   reports it on the commit through GitHub's deployments API — that's where
   the preview URL is read from.
3. **Go live**: a person clicks Publish, which merges the PR; Vercel deploys
   production from the base branch.

Step 3 always needs a human — nothing here merges on its own. Everything goes
through the GitHub REST API rather than a git checkout, so the server needs
a token but no clone of the site repo.
"""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
from arti_core.jobs.models import PublicationStatus
from arti_core.supply_chain import SupplyChainPublisher

from backend.orchestrator_factory import resolve_pipeline_config

if TYPE_CHECKING:
    from arti_core.jobs.models import Job, Publication, User
    from arti_core.jobs.registry import JobRegistry
    from arti_core.models.base import LLMProvider
    from arti_core.supply_chain import RenderedArticle

    from backend.api.config import Settings

logger = logging.getLogger(__name__)

_GITHUB_API = "https://api.github.com"

# Same preference order the CLI's publish command uses for the one LLM call
# publishing makes (mapping SEO keywords onto the site's tag vocabulary).
_TAG_ROLES = ("research_merger", "seo_agent", "planner", "section_writer_2")


class PublishError(Exception):
    """GitHub refused something (bad token, unmergeable PR, ...). The message
    is safe to show the user."""


class PublishConflictError(PublishError):
    """The publication isn't in a state that allows this (already live, or
    its PR was closed)."""


class PublishValidationError(PublishError):
    """The rendered article failed the site's validation rules — publishing it
    would break the build or overwrite an existing article."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass
class OpenedPullRequest:
    number: int
    url: str
    branch: str
    head_sha: str


class GitHubClient:
    """The handful of GitHub REST calls publishing needs, against one repo."""

    def __init__(
        self, repo: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._repo = repo
        self._client = httpx.AsyncClient(
            base_url=_GITHUB_API,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=30.0,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        resp = await self._client.request(method, f"/repos/{self._repo}{path}", **kwargs)
        if resp.is_error:
            try:
                message = resp.json().get("message", resp.text)
            except ValueError:
                message = resp.text
            raise PublishError(f"GitHub {method} {path} failed ({resp.status_code}): {message}")
        return resp

    async def existing_slugs(self, base: str) -> set[str]:
        """Slugs of every article already on the base branch."""
        resp = await self._request("GET", "/contents/content/articles", params={"ref": base})
        return {
            entry["name"].removesuffix(".mdx")
            for entry in resp.json()
            if entry.get("type") == "file" and entry["name"].endswith(".mdx")
        }

    async def file_content(self, path: str, ref: str) -> str | None:
        """A text file's content on `ref`, or None if it isn't there."""
        resp = await self._client.get(f"/repos/{self._repo}/contents/{path}", params={"ref": ref})
        if resp.status_code == 404:
            return None
        if resp.is_error:
            raise PublishError(f"GitHub GET /contents/{path} failed ({resp.status_code})")
        return base64.b64decode(resp.json()["content"]).decode()

    async def commit_article(self, rendered: RenderedArticle, *, base: str, title: str) -> str:
        """One commit with the MDX and every image on top of `base`, with
        `publish/<slug>` pointing at it. Returns the commit's sha.

        Git data API rather than the contents API: the contents API makes one
        commit per file, which for an article with images is a noisy history
        and a separate Vercel build per commit.
        """
        base_sha = (await self._request("GET", f"/git/ref/heads/{base}")).json()["object"]["sha"]
        base_tree = (await self._request("GET", f"/git/commits/{base_sha}")).json()["tree"]["sha"]

        tree: list[dict[str, str]] = [
            {
                "path": rendered.mdx_relpath,
                "mode": "100644",
                "type": "blob",
                "content": rendered.mdx,
            }
        ]
        for image in rendered.images:
            blob = await self._request(
                "POST",
                "/git/blobs",
                json={
                    "content": base64.b64encode(image.read_bytes()).decode(),
                    "encoding": "base64",
                },
            )
            tree.append(
                {
                    "path": rendered.image_relpath(image),
                    "mode": "100644",
                    "type": "blob",
                    "sha": blob.json()["sha"],
                }
            )

        tree_sha = (
            await self._request("POST", "/git/trees", json={"base_tree": base_tree, "tree": tree})
        ).json()["sha"]
        commit_sha = (
            await self._request(
                "POST",
                "/git/commits",
                json={"message": title, "tree": tree_sha, "parents": [base_sha]},
            )
        ).json()["sha"]

        branch = f"publish/{rendered.slug}"
        try:
            await self._request(
                "POST", "/git/refs", json={"ref": f"refs/heads/{branch}", "sha": commit_sha}
            )
        except PublishError:
            # Already there: either it survived a closed-without-merging PR,
            # or it's an open PR's branch being updated with a re-render.
            # Point it at the fresh commit — it only ever holds this article,
            # and an open PR follows its branch.
            await self._request(
                "PATCH", f"/git/refs/heads/{branch}", json={"sha": commit_sha, "force": True}
            )
        return commit_sha

    async def open_pull_request(
        self, rendered: RenderedArticle, *, base: str, title: str, body: str
    ) -> OpenedPullRequest:
        """commit_article, then a PR from `publish/<slug>` into `base`."""
        commit_sha = await self.commit_article(rendered, base=base, title=title)
        branch = f"publish/{rendered.slug}"
        pr = (
            await self._request(
                "POST", "/pulls", json={"title": title, "head": branch, "base": base, "body": body}
            )
        ).json()
        return OpenedPullRequest(
            number=pr["number"], url=pr["html_url"], branch=branch, head_sha=commit_sha
        )

    async def pull_status(self, number: int) -> PublicationStatus:
        pr = (await self._request("GET", f"/pulls/{number}")).json()
        if pr.get("merged"):
            return PublicationStatus.MERGED
        if pr.get("state") == "closed":
            return PublicationStatus.CLOSED
        return PublicationStatus.OPEN

    async def preview_url(self, sha: str) -> str | None:
        """The URL of a successful deployment of `sha`, if one exists yet.

        Vercel's GitHub integration creates a deployment per pushed commit
        and marks it success with an environment_url once the build is up.
        None while it's still building (or if Vercel hasn't picked it up).
        """
        deployments = (await self._request("GET", "/deployments", params={"sha": sha})).json()
        for deployment in deployments:
            statuses = (
                await self._request("GET", f"/deployments/{deployment['id']}/statuses")
            ).json()
            # Newest first; only the latest status says what the deployment is now.
            if statuses and statuses[0].get("state") == "success":
                url = statuses[0].get("environment_url") or statuses[0].get("target_url")
                if url:
                    return str(url)
        return None

    async def merge(self, number: int, title: str) -> None:
        await self._request(
            "PUT",
            f"/pulls/{number}/merge",
            json={"merge_method": "squash", "commit_title": title},
        )


def make_client(settings: Settings) -> GitHubClient:
    """Module-level so tests can swap in a client on a mock transport."""
    assert settings.publish_repo and settings.publish_github_token  # checked by callers
    return GitHubClient(settings.publish_repo, settings.publish_github_token)


async def _tag_provider(settings: Settings, registry: JobRegistry) -> LLMProvider | None:
    from arti_core.models.router import ModelRouter

    config = resolve_pipeline_config(settings.pipeline_config, await registry.list_model_settings())
    router = ModelRouter(config)
    for role in _TAG_ROLES:
        if router.has_role(role):
            return router.get_provider(role)
    return None


def _pr_body(job: Job, rendered: RenderedArticle, public_origin: str | None) -> str:
    lines = [f"Article generated by the draftgraph for: **{job.topic}**", ""]
    if public_origin:
        lines.append(f"Job: {public_origin.rstrip('/')}/jobs/{job.id}")
        lines.append("")
    if rendered.warnings:
        lines.append("Warnings from publish validation:")
        lines.extend(f"- {w}" for w in rendered.warnings)
        lines.append("")
    lines.append("Merging this PR publishes the article to the live site.")
    return "\n".join(lines)


def _live_url(settings: Settings, slug: str) -> str | None:
    if not settings.publish_site_url:
        return None
    return f"{settings.publish_site_url.rstrip('/')}/{slug}"


async def open_publication(
    settings: Settings, registry: JobRegistry, job: Job, user: User
) -> tuple[Publication, list[str]]:
    """Open the PR for a completed job. Returns (publication, warnings).

    With a PR already open, re-renders the article and, if it came out
    different from what's on the PR's branch (the publisher was fixed, or the
    date moved on), pushes it there — the PR and its Vercel preview follow.
    An unchanged render is a no-op, so a double-clicked button (or a Slack
    retry) still gets the existing publication back rather than a second PR
    or a pointless rebuild.
    """
    latest = await registry.get_latest_publication(job.id)
    if latest is not None and latest.status == PublicationStatus.MERGED:
        raise PublishConflictError(f"Already published at {latest.live_url or latest.pr_url}")
    reopen = latest if latest is not None and latest.status == PublicationStatus.OPEN else None

    client = make_client(settings)
    try:
        existing = await client.existing_slugs(settings.publish_base_branch)
        rendered = await SupplyChainPublisher().render(
            job.project_path,
            existing_slugs=existing,
            provider=await _tag_provider(settings, registry),
        )
        if rendered.validation_errors:
            raise PublishValidationError(rendered.validation_errors)

        if reopen is not None:
            if rendered.slug != reopen.slug:
                raise PublishConflictError(
                    f"The article's slug is now {rendered.slug!r}, not {reopen.slug!r} as on "
                    f"PR #{reopen.pr_number} — close that PR, then open a new preview"
                )
            on_branch = await client.file_content(rendered.mdx_relpath, reopen.branch)
            if on_branch == rendered.mdx:
                return reopen, rendered.warnings
            head_sha = await client.commit_article(
                rendered, base=settings.publish_base_branch, title=f"Publish: {rendered.title}"
            )
            logger.info("Updated publish PR #%d for job %s", reopen.pr_number, job.short_id)
            return await registry.repoint_publication(reopen.id, head_sha), rendered.warnings

        pr = await client.open_pull_request(
            rendered,
            base=settings.publish_base_branch,
            title=f"Publish: {rendered.title}",
            body=_pr_body(job, rendered, settings.public_origin),
        )
    finally:
        await client.aclose()

    publication = await registry.create_publication(
        job.id,
        slug=rendered.slug,
        branch=pr.branch,
        pr_number=pr.number,
        pr_url=pr.url,
        head_sha=pr.head_sha,
        created_by=user.id,
    )
    logger.info("Opened publish PR #%d for job %s (%s)", pr.number, job.short_id, rendered.slug)
    return publication, rendered.warnings


async def refresh_publication(
    settings: Settings, registry: JobRegistry, publication: Publication
) -> Publication:
    """Catch the row up with GitHub: the PR may have been merged or closed on
    github.com directly, and the preview URL only appears once Vercel's build
    finishes. A no-op for a publication that's already merged or closed."""
    if publication.status != PublicationStatus.OPEN:
        return publication

    client = make_client(settings)
    try:
        status = await client.pull_status(publication.pr_number)
        preview = None
        if status == PublicationStatus.OPEN and publication.preview_url is None:
            preview = await client.preview_url(publication.head_sha)
    finally:
        await client.aclose()

    if status == PublicationStatus.MERGED:
        return await registry.update_publication(
            publication.id, status=status, live_url=_live_url(settings, publication.slug)
        )
    if status == PublicationStatus.CLOSED:
        return await registry.update_publication(publication.id, status=status)
    if preview is not None:
        # Vercel reports the deployment's root; link straight to the article.
        return await registry.update_publication(
            publication.id, preview_url=f"{preview.rstrip('/')}/{publication.slug}"
        )
    return publication


async def merge_publication(
    settings: Settings, registry: JobRegistry, publication: Publication
) -> Publication:
    """Merge the PR — the go-live. Only ever called from an explicit human
    action (the Publish button now, a Slack approval later)."""
    publication = await refresh_publication(settings, registry, publication)
    if publication.status == PublicationStatus.MERGED:
        return publication
    if publication.status == PublicationStatus.CLOSED:
        raise PublishConflictError(
            f"PR #{publication.pr_number} was closed without merging — publish again"
        )

    client = make_client(settings)
    try:
        await client.merge(publication.pr_number, f"Publish: {publication.slug}")
    finally:
        await client.aclose()

    logger.info("Merged publish PR #%d (%s)", publication.pr_number, publication.slug)
    return await registry.update_publication(
        publication.id,
        status=PublicationStatus.MERGED,
        live_url=_live_url(settings, publication.slug),
    )
