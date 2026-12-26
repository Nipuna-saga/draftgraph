"""Slack notifications: what happened to a job, posted where you'll see it.

Every job gets one thread in one channel (AGENTIC_SLACK_CHANNEL). The first
message about a job starts the thread; each later one is a reply, also shown
in the channel (reply_broadcast) since every message here is one someone
should act on or know about.

Messages that need a decision carry buttons: a gate's message offers its
answers (approve the queries, choose an angle, approve/skip/regenerate the
images), and a finished job's offers Open preview, then Publish. Clicks land
in routers/slack.py, which answers them through the same code the web app
uses. Anything a button can't express (editing the query list, an angle
hint) is one click away on the job's page.

Messages go out when a pipeline session ends (backend/worker.py, and
backend/runner.py's in-process path): parked at a gate, finished, failed, or
paused. Running jobs post nothing in between. A notification that can't be
sent is logged and dropped — it never fails or delays the job.

Inbound, Slack calls routers/slack.py (the /write command and button
clicks); every such request is checked with verify_signature before anything
is read from it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import ValidationError
from arti_core.jobs.gates import GateKind, GateStatus
from arti_core.jobs.models import JobStatus

from backend.api.schemas import STYLE_PRESETS, JobCreate

if TYPE_CHECKING:
    from arti_core.jobs.gates import Gate
    from arti_core.jobs.models import Job, Publication, User
    from arti_core.jobs.registry import JobRegistry

    from backend.api.config import Settings

logger = logging.getLogger(__name__)

_SLACK_API = "https://slack.com/api"
# Where a click's response_url points. Anything else is refused rather than
# POSTed to — it comes from a signed request, but costs nothing to check.
_RESPONSE_URL_PREFIX = "https://hooks.slack.com/"
# Slack's limit on a section block's text.
_SECTION_LIMIT = 3000

_GATE_ASKS = {
    GateKind.QUERY: "is waiting for you to review the research queries",
    GateKind.ANGLE: "is waiting for you to pick an angle",
    GateKind.IMAGE: "is waiting for you to review the image prompts",
}


# Slack's own replay window: a signed request older than this is refused even
# with a valid signature, so a captured request can't be resent later.
_MAX_REQUEST_AGE_S = 300

WRITE_HELP = (
    "Start an article: `/write` (or `/write <topic>`) opens a form to pick the "
    "length and style. To skip the form, add options: "
    "`/write Why octopuses dream | words=900 | style=conversational`."
)

# The /write form (a Slack modal): its callback_id, and the block ids its
# fields' values come back under.
WRITE_MODAL_ID = "write_job"
_TOPIC, _WORDS, _STYLE, _CUSTOM_STYLE = "topic", "words", "style", "custom_style"


class SlackError(Exception):
    """Slack refused a call — its API answers 200 with ok=false and an error
    code (e.g. not_in_channel, invalid_auth) rather than an HTTP error."""


class SlackClient:
    """The Slack Web API calls notifications need, as one bot."""

    def __init__(self, token: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(
            base_url=_SLACK_API,
            headers={"Authorization": f"Bearer {token}"},
            timeout=10.0,
            transport=transport,
        )
        # response_url calls take no token — the URL itself is the credential.
        self._hooks = httpx.AsyncClient(timeout=10.0, transport=transport)

    async def aclose(self) -> None:
        await self._client.aclose()
        await self._hooks.aclose()

    async def post_message(
        self,
        channel: str,
        text: str,
        *,
        thread_ts: str | None = None,
        blocks: list[dict] | None = None,
    ) -> dict[str, Any]:
        """chat.postMessage. Returns Slack's response, whose `channel` is the
        channel's id (even if `channel` was given as a #name) and `ts` the
        message's id. `text` is the fallback shown in notifications when
        `blocks` are given."""
        body: dict[str, Any] = {"channel": channel, "text": text, "unfurl_links": False}
        if blocks is not None:
            body["blocks"] = blocks
        if thread_ts is not None:
            body.update(thread_ts=thread_ts, reply_broadcast=True)
        resp = await self._client.post("/chat.postMessage", json=body)
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
        if not data.get("ok"):
            raise SlackError(data.get("error", "unknown_error"))
        return data

    async def user_email(self, user_id: str) -> str | None:
        """The Slack user's email (users.info; needs users:read.email), or
        None if their profile has none — e.g. a bot."""
        resp = await self._client.get("/users.info", params={"user": user_id})
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
        if not data.get("ok"):
            raise SlackError(data.get("error", "unknown_error"))
        email = data["user"].get("profile", {}).get("email")
        return email or None

    async def open_view(self, trigger_id: str, view: dict[str, Any]) -> None:
        """views.open: show a modal, in reply to the command or click whose
        trigger_id this is (valid for 3 seconds)."""
        resp = await self._client.post("/views.open", json={"trigger_id": trigger_id, "view": view})
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
        if not data.get("ok"):
            raise SlackError(data.get("error", "unknown_error"))

    async def respond(self, response_url: str, body: dict[str, Any]) -> None:
        """Answer a button click through its response_url: replace the
        clicked message ({"replace_original": True, ...}) or reply to the
        clicker alone ({"response_type": "ephemeral", ...})."""
        if not response_url.startswith(_RESPONSE_URL_PREFIX):
            raise SlackError(f"refusing a response_url outside Slack: {response_url!r}")
        resp = await self._hooks.post(response_url, json=body)
        resp.raise_for_status()


async def writer_user(
    registry: JobRegistry, client: SlackClient, slack_user_id: str
) -> User | None:
    """The Writer account a Slack user acts as: the one with their Slack
    profile's email. None if there's no such account (or no email). Lets
    SlackError / HTTP errors from users.info through."""
    email = await client.user_email(slack_user_id)
    return await registry.get_user_by_email(email) if email else None


# ── Message blocks ────────────────────────────────────────────────────────────


def _section(text: str) -> dict[str, Any]:
    if len(text) > _SECTION_LIMIT:
        text = text[: _SECTION_LIMIT - 1] + "…"
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def button(
    label: str,
    action_id: str,
    value: dict[str, Any],
    *,
    style: str | None = None,
    confirm: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """A button whose value carries what the click needs (job id, gate id,
    ...) as compact JSON; `confirm` is (title, text) for a "Sure?" dialog."""
    element: dict[str, Any] = {
        "type": "button",
        "text": {"type": "plain_text", "text": label},
        "action_id": action_id,
        "value": json.dumps(value, separators=(",", ":")),
    }
    if style is not None:
        element["style"] = style
    if confirm is not None:
        title, text = confirm
        element["confirm"] = {
            "title": {"type": "plain_text", "text": title},
            "text": {"type": "mrkdwn", "text": text},
            "confirm": {"type": "plain_text", "text": "Yes"},
            "deny": {"type": "plain_text", "text": "Cancel"},
        }
    return element


def _actions(*elements: dict[str, Any]) -> dict[str, Any]:
    return {"type": "actions", "elements": list(elements)}


def _gate_blocks(job: Job, gate: Gate, headline: str) -> list[dict[str, Any]]:
    """The gate's question with its answers as buttons."""
    ref = {"j": job.id, "g": gate.id}
    blocks = [_section(headline)]
    if gate.kind == GateKind.QUERY:
        queries = gate.payload.get("queries") or []
        blocks.append(_section("\n".join(f"• {escape(str(q))}" for q in queries) or "_(none)_"))
        blocks.append(
            _actions(button("Approve queries", "gate_queries_approve", ref, style="primary"))
        )
    elif gate.kind == GateKind.ANGLE:
        for angle in gate.payload.get("angles") or []:
            section = _section(
                f"*{angle['id']}. {escape(angle['title'])}*\n{escape(angle['description'])}\n"
                f"_{escape(angle['target_audience'])} · {escape(angle['tone'])}_"
            )
            section["accessory"] = button("Choose", "gate_angle_choose", {**ref, "a": angle["id"]})
            blocks.append(section)
        blocks.append(_actions(button("Suggest other angles", "gate_angle_regenerate", ref)))
    else:
        prompts = gate.payload.get("prompts") or []
        blocks.append(
            _section(
                "\n".join(f"• *{escape(p['title'])}* — {escape(p['placement'])}" for p in prompts)
                or "_(no images)_"
            )
        )
        blocks.append(
            _actions(
                button("Approve images", "gate_images_approve", ref, style="primary"),
                button("Skip images", "gate_images_skip", ref),
                button("Regenerate", "gate_images_regenerate", ref),
            )
        )
    return blocks


def completed_blocks(job: Job, headline: str) -> list[dict[str, Any]]:
    return [
        _section(headline),
        _actions(button("Open preview", "publish_open", {"j": job.id}, style="primary")),
    ]


def publication_blocks(job: Job, publication: Publication, headline: str) -> list[dict[str, Any]]:
    """An open PR: its links, and the buttons to fetch the preview, rebuild
    it from a fresh render, or go live."""
    links = [f"<{publication.pr_url}|PR #{publication.pr_number}>"]
    if publication.preview_url:
        links.append(f"<{publication.preview_url}|View preview>")
    else:
        links.append("preview still building")
    ref = {"j": job.id}
    return [
        _section(f"{headline}\n{' · '.join(links)}"),
        _actions(
            button("Show preview", "publish_refresh", ref),
            button("Update preview", "publish_open", ref),
            button(
                "Publish",
                "publish_merge",
                ref,
                style="primary",
                confirm=("Publish to the site?", "This merges the PR and puts the article live."),
            ),
        ),
    ]


def verify_signature(
    secret: str, *, timestamp: str, body: bytes, signature: str, now: float | None = None
) -> bool:
    """Slack's request signing: v0= HMAC-SHA256 of "v0:<timestamp>:<body>"
    with the app's signing secret, and a timestamp within five minutes."""
    try:
        age = abs((time.time() if now is None else now) - int(timestamp))
    except ValueError:
        return False
    if age > _MAX_REQUEST_AGE_S:
        return False
    base = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def parse_write_command(text: str) -> JobCreate:
    """`/write <topic> | words=N | style=...` → the same JobCreate the web
    form sends. Raises ValueError with a message to show the user."""
    topic, *options = (part.strip() for part in text.split("|"))
    if not topic or topic.lower() == "help":
        raise ValueError(WRITE_HELP)
    fields: dict[str, Any] = {"topic": topic}
    for option in options:
        key, sep, value = option.partition("=")
        key, value = key.strip().lower(), value.strip()
        if not sep or not value or key not in ("words", "style"):
            raise ValueError(f"Didn't understand `{option}`. {WRITE_HELP}")
        if key == "words":
            if not value.isdigit():
                raise ValueError(f"`words` must be a number, not `{value}`.")
            fields["word_count"] = int(value)
        else:
            fields["style"] = value
    try:
        return JobCreate(**fields)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        raise ValueError(f"That job isn't valid — {problems}.") from exc


def _plain(text: str) -> dict[str, str]:
    return {"type": "plain_text", "text": text}


def _style_option(label: str, value: str) -> dict[str, Any]:
    return {"text": _plain(label), "value": value}


def write_modal(topic: str = "") -> dict[str, Any]:
    """The /write form: topic (prefilled from the command's text), length,
    a style from the same suggestions as the web form, or a custom one."""
    topic_input: dict[str, Any] = {
        "type": "plain_text_input",
        "action_id": _TOPIC,
        "min_length": 3,
        "max_length": 500,
        "placeholder": _plain("What should the article be about?"),
    }
    if topic:
        topic_input["initial_value"] = topic[:500]
    options = [_style_option(label, value) for label, value in STYLE_PRESETS]
    return {
        "type": "modal",
        "callback_id": WRITE_MODAL_ID,
        "title": _plain("New article"),
        "submit": _plain("Start"),
        "close": _plain("Cancel"),
        "blocks": [
            {"type": "input", "block_id": _TOPIC, "label": _plain("Topic"), "element": topic_input},
            {
                "type": "input",
                "block_id": _WORDS,
                "label": _plain("Words"),
                "element": {
                    "type": "number_input",
                    "action_id": _WORDS,
                    "is_decimal_allowed": False,
                    "initial_value": "1200",
                    "min_value": "100",
                    "max_value": "10000",
                },
            },
            {
                "type": "input",
                "block_id": _STYLE,
                "label": _plain("Style"),
                "element": {
                    "type": "static_select",
                    "action_id": _STYLE,
                    "options": options,
                    "initial_option": options[0],
                },
            },
            {
                "type": "input",
                "block_id": _CUSTOM_STYLE,
                "optional": True,
                "label": _plain("…or describe your own style"),
                "hint": _plain("Used instead of the style above when filled in."),
                "element": {
                    "type": "plain_text_input",
                    "action_id": _CUSTOM_STYLE,
                    "max_length": 100,
                    "placeholder": _plain("e.g. a pirate captain's log"),
                },
            },
        ],
    }


class ModalErrors(Exception):
    """A /write form that can't be submitted: {block_id: message}, shown by
    Slack next to each field."""

    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("; ".join(errors.values()))
        self.errors = errors


def parse_write_modal(values: dict[str, Any]) -> JobCreate:
    """A submitted /write form's state.values → JobCreate. Raises ModalErrors."""

    def field(block: str) -> dict[str, Any]:
        return values.get(block, {}).get(block, {})

    custom = (field(_CUSTOM_STYLE).get("value") or "").strip()
    selected = (field(_STYLE).get("selected_option") or {}).get("value", "informative")
    words = field(_WORDS).get("value") or "1200"
    try:
        return JobCreate(
            topic=(field(_TOPIC).get("value") or "").strip(),
            word_count=int(words),
            style=custom or selected,
        )
    except ValueError as exc:  # ValidationError is one; so is int("lots")
        block_for = {"topic": _TOPIC, "word_count": _WORDS, "style": _CUSTOM_STYLE}
        if not isinstance(exc, ValidationError):
            raise ModalErrors({_WORDS: "Must be a whole number."}) from exc
        raise ModalErrors(
            {block_for.get(str(err["loc"][0]), _TOPIC): err["msg"] for err in exc.errors()}
        ) from exc


def _job_link(settings: Settings, job_id: str) -> str:
    if not settings.public_origin:
        return ""
    return f" · <{settings.public_origin.rstrip('/')}/jobs/{job_id}|Open job>"


async def announce_started(
    settings: Settings,
    registry: JobRegistry,
    job: Job,
    slack_user_id: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Start the job's thread with who kicked it off from Slack, so every
    later notification replies under it. Like notify_session_end, never
    raises — the job is already running either way."""
    assert settings.slack_bot_token is not None and settings.slack_channel is not None
    try:
        client = SlackClient(settings.slack_bot_token, transport=transport)
        try:
            sent = await client.post_message(
                settings.slack_channel,
                f"*{escape(job.topic)}* :pencil2: started by <@{slack_user_id}>"
                f"{_job_link(settings, job.id)}",
            )
        finally:
            await client.aclose()
        await registry.save_slack_thread(job.id, channel=sent["channel"], thread_ts=sent["ts"])
    except Exception:
        logger.warning("Could not start the Slack thread for job %s", job.id, exc_info=True)


def escape(text: str) -> str:
    """Slack mrkdwn's three control characters, so a topic like "A <b> & c"
    shows as typed instead of being read as a link or entity."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def _describe(
    registry: JobRegistry, job: Job, reason: str | None
) -> tuple[str, Gate | None] | None:
    """One line on what just happened to the job, plus the pending gate if
    it's waiting on one — or None when it's nothing worth a message (still
    running, or never started)."""
    if job.status == JobStatus.AWAITING_INPUT:
        for kind, ask in _GATE_ASKS.items():
            gate = await registry.find_gate(job.id, kind, GateStatus.PENDING)
            if gate is not None:
                return f":raised_hand: {ask}.", gate
        return ":raised_hand: is waiting for your input.", None
    if job.status == JobStatus.COMPLETED:
        return ":white_check_mark: is finished — ready to preview and publish.", None
    if job.status == JobStatus.FAILED:
        return f":x: failed: {escape(job.error or 'unknown error')}", None
    if job.status == JobStatus.PAUSED:
        return f":double_vertical_bar: paused: {escape(reason or 'stopped')}", None
    return None


async def post_to_thread(
    settings: Settings,
    registry: JobRegistry,
    job: Job,
    text: str,
    *,
    blocks: list[dict[str, Any]] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Post to the job's thread, starting it if this is the job's first
    message. Raises on failure — callers decide whether that matters."""
    assert settings.slack_bot_token is not None and settings.slack_channel is not None
    client = SlackClient(settings.slack_bot_token, transport=transport)
    try:
        thread = await registry.get_slack_thread(job.id)
        if thread is None:
            sent = await client.post_message(settings.slack_channel, text, blocks=blocks)
            await registry.save_slack_thread(job.id, channel=sent["channel"], thread_ts=sent["ts"])
        else:
            await client.post_message(
                thread.channel, text, thread_ts=thread.thread_ts, blocks=blocks
            )
    finally:
        await client.aclose()


async def notify_session_end(
    settings: Settings,
    registry: JobRegistry,
    job_id: str,
    *,
    reason: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Tell the job's Slack thread how its session just ended. `reason` is
    why it paused, if it did (the orchestrator's cancel_reason — a pause
    isn't recorded on the job row). No-op unless Slack is configured. Never
    raises: a lost notification mustn't take the job down with it."""
    if not settings.slack_enabled:
        return
    assert settings.slack_bot_token is not None and settings.slack_channel is not None
    try:
        job = await registry.get_job(job_id)
        described = await _describe(registry, job, reason)
        if described is None:
            return
        event, gate = described
        text = f"*{escape(job.topic)}* {event}{_job_link(settings, job.id)}"
        blocks = None
        if gate is not None:
            blocks = _gate_blocks(job, gate, text)
        elif job.status == JobStatus.COMPLETED and settings.publish_enabled:
            blocks = completed_blocks(job, text)
        await post_to_thread(settings, registry, job, text, blocks=blocks, transport=transport)
    except Exception:
        logger.warning("Could not send the Slack notification for job %s", job_id, exc_info=True)
