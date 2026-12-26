"""Requests from Slack: the /write slash command, its form, and button clicks.

Slack posts form-encoded bodies signed with the app's signing secret; the
signature is checked against the raw body before anything in it is trusted.
There's no session cookie here — the person is whoever Slack says sent the
request, matched to a Writer account by their Slack profile's email, and
then held to the same rules as in the web app: they can act on a job they
could open there, and only an admin can publish.

Slack wants an answer within 3 seconds. /write fits (a couple of DB writes
and a queue insert) and replies directly, as does its form's submission
(field errors go back into the form). A click may not — opening a
preview is a string of GitHub calls — so it's acknowledged at once and
handled in a background task, which reports back through the click's
response_url: replacing the clicked message (buttons gone, who did what
recorded) on success, or an ephemeral note to the clicker on a refusal.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs

from arti_core.jobs.gates import GateKind, GateStatus
from arti_core.jobs.models import JobStatus, PublicationStatus, UserRole
from arti_core.jobs.registry import JobNotFoundError
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse

from backend import publish as publish_mod
from backend import slack as slack_mod
from backend.api.deps import RegistryDep
from backend.api.schemas import GateAnswer

if TYPE_CHECKING:
    from arti_core.jobs.models import Job, Publication
    from arti_core.jobs.registry import JobRegistry

    from backend.api.config import Settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/slack", tags=["slack"])

_NOT_A_WRITER = (
    "Your Slack email isn't a Writer account, so you can't do this from Slack. "
    "Ask an admin to invite that address."
)


def _reply(text: str) -> dict[str, Any]:
    return {"response_type": "ephemeral", "text": text}


async def _verified_form(request: Request) -> dict[str, str]:
    """The request's form fields, once its Slack signature checks out — 404
    if inbound Slack isn't configured, 401 if the signature is wrong."""
    from backend.api.config import get_settings

    settings = get_settings()
    if not settings.slack_commands_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Slack commands aren't configured")
    assert settings.slack_signing_secret is not None
    body = await request.body()
    if not slack_mod.verify_signature(
        settings.slack_signing_secret,
        timestamp=request.headers.get("x-slack-request-timestamp", ""),
        body=body,
        signature=request.headers.get("x-slack-signature", ""),
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Bad Slack signature")
    return {k: v[0] for k, v in parse_qs(body.decode()).items()}


# ── /write ────────────────────────────────────────────────────────────────────


@router.post("/commands", response_model=None)
async def slash_command(request: Request, registry: RegistryDep) -> dict[str, Any] | Response:
    # Local imports, resolved at call time so tests can monkeypatch
    # get_settings — same pattern as jobs.py.
    from backend.api.config import get_settings
    from backend.api.routers.jobs import start_job

    form = await _verified_form(request)
    settings = get_settings()
    assert settings.slack_bot_token is not None
    if form.get("command") != "/write":
        return _reply(f"Unknown command `{form.get('command')}`.")
    slack_user = form.get("user_id", "")

    client = slack_mod.SlackClient(settings.slack_bot_token)
    try:
        user = await slack_mod.writer_user(registry, client, slack_user)
    except Exception:  # SlackError, or the HTTP call itself failing
        logger.warning("users.info failed for %s", slack_user, exc_info=True)
        return _reply("Couldn't look up your Slack profile — try again in a moment.")
    finally:
        await client.aclose()
    if user is None:
        return _reply(_NOT_A_WRITER)

    text = form.get("text", "").strip()
    if "|" not in text and text.lower() != "help":
        # No options given: open the form (prefilled with the topic, if any)
        # rather than guessing a length and style.
        client = slack_mod.SlackClient(settings.slack_bot_token)
        try:
            await client.open_view(form.get("trigger_id", ""), slack_mod.write_modal(text))
        except Exception:
            logger.warning("views.open failed for %s", slack_user, exc_info=True)
            return _reply(f"Couldn't open the form. {slack_mod.WRITE_HELP}")
        finally:
            await client.aclose()
        return Response(status_code=status.HTTP_200_OK)  # empty: nothing to say in-channel

    try:
        job_body = slack_mod.parse_write_command(text)
    except ValueError as exc:
        return _reply(str(exc))
    try:
        job = await start_job(registry, user, job_body)
    except HTTPException as exc:
        return _reply(f"Couldn't start it: {exc.detail}")

    await slack_mod.announce_started(settings, registry, job, slack_user)
    return _reply(
        f"Started *{slack_mod.escape(job.topic)}* ({job_body.word_count} words, "
        f"{slack_mod.escape(job_body.style)}). Updates will come in its thread."
    )


# ── Button clicks ─────────────────────────────────────────────────────────────


@router.post("/interactions")
async def interaction(
    request: Request, registry: RegistryDep, background: BackgroundTasks
) -> Response:
    form = await _verified_form(request)
    payload = json.loads(form.get("payload", "{}"))
    if (
        payload.get("type") == "view_submission"
        and payload.get("view", {}).get("callback_id") == slack_mod.WRITE_MODAL_ID
    ):
        return await _submit_write_form(registry, payload)
    if payload.get("type") == "block_actions" and payload.get("actions"):
        action = payload["actions"][0]
        background.add_task(
            handle_action,
            registry,
            slack_user=payload["user"]["id"],
            action_id=action["action_id"],
            value=action.get("value", "{}"),
            response_url=payload["response_url"],
        )
    return Response(status_code=status.HTTP_200_OK)


async def _submit_write_form(registry: JobRegistry, payload: dict[str, Any]) -> Response:
    """The /write form was submitted: start the job, or send the problems
    back into the form (Slack keeps it open and shows each by its field)."""
    from backend.api.config import get_settings
    from backend.api.routers.jobs import start_job

    settings = get_settings()
    assert settings.slack_bot_token is not None
    slack_user = payload["user"]["id"]

    def errors(by_block: dict[str, str]) -> Response:
        return JSONResponse({"response_action": "errors", "errors": by_block})

    client = slack_mod.SlackClient(settings.slack_bot_token)
    try:
        user = await slack_mod.writer_user(registry, client, slack_user)
    except Exception:
        logger.warning("users.info failed for %s", slack_user, exc_info=True)
        return errors({"topic": "Couldn't look up your Slack profile — try again in a moment."})
    finally:
        await client.aclose()
    if user is None:
        return errors({"topic": _NOT_A_WRITER})

    try:
        job_body = slack_mod.parse_write_modal(payload["view"]["state"]["values"])
    except slack_mod.ModalErrors as exc:
        return errors(exc.errors)
    try:
        job = await start_job(registry, user, job_body)
    except HTTPException as exc:
        return errors({"topic": f"Couldn't start it: {exc.detail}"})

    await slack_mod.announce_started(settings, registry, job, slack_user)
    return Response(status_code=status.HTTP_200_OK)  # empty: closes the form


class _Refusal(Exception):
    """A click that can't be carried out; the message goes to the clicker."""


async def handle_action(
    registry: JobRegistry, *, slack_user: str, action_id: str, value: str, response_url: str
) -> None:
    """Carry out one button click and report back via response_url. Never
    raises — it runs after the HTTP response, with nobody to raise to."""
    from backend.api.config import get_settings

    settings = get_settings()
    assert settings.slack_bot_token is not None
    client = slack_mod.SlackClient(settings.slack_bot_token)
    try:
        try:
            done = await _carry_out(settings, registry, client, slack_user, action_id, value)
        except _Refusal as exc:
            await client.respond(
                response_url,
                {"response_type": "ephemeral", "replace_original": False, "text": str(exc)},
            )
            return
        await client.respond(response_url, {"replace_original": True, **done})
    except Exception:
        logger.warning("Slack action %s failed", action_id, exc_info=True)
        try:
            await client.respond(
                response_url,
                {
                    "response_type": "ephemeral",
                    "replace_original": False,
                    "text": "Something went wrong handling that — check the job's page.",
                },
            )
        except Exception:
            logger.warning("Could not report the failure to Slack either", exc_info=True)
    finally:
        await client.aclose()


async def _carry_out(
    settings: Settings,
    registry: JobRegistry,
    client: slack_mod.SlackClient,
    slack_user: str,
    action_id: str,
    value: str,
) -> dict[str, Any]:
    """Do what the button asks; return the message that replaces it. Raises
    _Refusal for anything the clicker should be told no about."""
    try:
        user = await slack_mod.writer_user(registry, client, slack_user)
    except Exception as exc:
        raise _Refusal("Couldn't look up your Slack profile — try again in a moment.") from exc
    if user is None:
        raise _Refusal(_NOT_A_WRITER)

    ref = json.loads(value)
    try:
        job = await registry.get_job(ref["j"])
    except JobNotFoundError as exc:
        raise _Refusal("That job no longer exists.") from exc
    # Same visibility rule as the web app (deps.load_job): admins, the owner,
    # or anyone for an ownerless job.
    is_admin = user.role == UserRole.ADMIN
    if not is_admin and job.owner_id is not None and job.owner_id != user.id:
        raise _Refusal("That isn't your job.")

    topic = f"*{slack_mod.escape(job.topic)}*"
    who = f"<@{slack_user}>"

    if action_id.startswith("gate_"):
        verb = await _answer_gate(registry, job, action_id, ref)
        return {"text": f"{topic} — {who} {verb}."}

    if not is_admin and action_id in ("publish_open", "publish_merge"):
        raise _Refusal("Only an admin can publish.")
    if not settings.publish_enabled:
        raise _Refusal("Publishing isn't configured on this server.")

    if action_id == "publish_open":
        if job.status != JobStatus.COMPLETED:
            raise _Refusal(f"The job is {job.status.value}; only finished jobs can be published.")
        try:
            opened, warnings = await publish_mod.open_publication(settings, registry, job, user)
        except publish_mod.PublishValidationError as exc:
            raise _Refusal("It can't be published yet: " + "; ".join(exc.errors)) from exc
        except publish_mod.PublishError as exc:
            raise _Refusal(f"Couldn't open the preview: {exc}") from exc
        headline = f"{topic} :eyes: preview opened by {who}"
        if warnings:
            headline += "\n" + "\n".join(f"• {slack_mod.escape(w)}" for w in warnings)
        return {
            "text": headline,
            "blocks": slack_mod.publication_blocks(job, opened, headline),
        }

    publication = await registry.get_latest_publication(job.id)
    if publication is None:
        raise _Refusal("This job hasn't been opened for preview yet.")

    if action_id == "publish_refresh":
        try:
            publication = await publish_mod.refresh_publication(settings, registry, publication)
        except publish_mod.PublishError as exc:
            raise _Refusal(f"Couldn't check on the preview: {exc}") from exc
        if publication.status == PublicationStatus.OPEN:
            headline = f"{topic} :eyes: preview"
            return {
                "text": headline,
                "blocks": slack_mod.publication_blocks(job, publication, headline),
            }
        return {"text": _settled(topic, publication)}

    if action_id == "publish_merge":
        try:
            publication = await publish_mod.merge_publication(settings, registry, publication)
        except publish_mod.PublishError as exc:
            raise _Refusal(f"Couldn't publish: {exc}") from exc
        return {"text": f"{_settled(topic, publication)} — published by {who}"}

    raise _Refusal(f"Unknown action `{action_id}`.")


def _settled(topic: str, publication: Publication) -> str:
    if publication.status == PublicationStatus.MERGED:
        where = publication.live_url or publication.pr_url
        return f"{topic} :rocket: is live: <{where}>"
    return (
        f"{topic}: <{publication.pr_url}|PR #{publication.pr_number}> was closed without publishing"
    )


async def _answer_gate(registry: JobRegistry, job: Job, action_id: str, ref: dict[str, Any]) -> str:
    """Answer the job's pending gate from a button; return what was done, as
    a phrase ("approved the queries"). Goes through submit_answer — the
    same path as POST /jobs/{id}/gate."""
    from backend.api.routers.gates import submit_answer

    pending = None
    for kind in GateKind:
        pending = await registry.find_gate(job.id, kind, GateStatus.PENDING)
        if pending is not None:
            break
    if pending is None or pending.id != ref.get("g"):
        raise _Refusal("That question was already answered — this job has moved on.")

    if action_id == "gate_queries_approve":
        answer = GateAnswer(queries=pending.payload.get("queries") or [])
        verb = "approved the queries"
    elif action_id == "gate_angle_choose":
        angle_id = int(ref["a"])
        answer = GateAnswer(angle_id=angle_id)
        titles = {a["id"]: a["title"] for a in pending.payload.get("angles") or []}
        verb = f"chose angle {angle_id}: {slack_mod.escape(titles.get(angle_id, '?'))}"
    elif action_id == "gate_angle_regenerate":
        answer = GateAnswer(action="regenerate")
        verb = "asked for other angles"
    elif action_id == "gate_images_approve":
        answer = GateAnswer(action="approve")
        verb = "approved the images"
    elif action_id == "gate_images_skip":
        answer = GateAnswer(action="skip")
        verb = "skipped the images"
    elif action_id == "gate_images_regenerate":
        answer = GateAnswer(action="regenerate")
        verb = "asked for new image prompts"
    else:
        raise _Refusal(f"Unknown action `{action_id}`.")

    try:
        await submit_answer(registry, job, answer, gate_id=pending.id)
    except HTTPException as exc:
        raise _Refusal(f"Couldn't do that: {exc.detail}") from exc
    return verb
