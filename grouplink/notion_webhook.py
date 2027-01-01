"""The Notion webhook receiver, minus the HTTP.

Handling a request is verify, filter, debounce, dispatch, and none of those steps
needs a server or the Render SDK, so the tests need neither.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

#: Starts a workflow run. `RenderDispatcher.start` satisfies this.
Dispatch = Callable[[str, list[Any]], Awaitable[Mapping[str, Any]]]


@dataclass(frozen=True)
class WebhookRequest:
    """A request as the handler sees it: lowercased headers and the unparsed body."""

    headers: Mapping[str, str]
    raw_body: str


@dataclass(frozen=True)
class WebhookResponse:
    """What the caller should answer. `body` is None for a 204."""

    status: int
    body: Any = None


# Event types that mean a page the site renders may have changed. Notion sends many
# more, including comment and workspace events.
REBUILD_EVENTS = frozenset(
    {
        "page.created",
        "page.deleted",
        "page.undeleted",
        "page.properties_updated",
        "page.content_updated",
        "data_source.content_updated",
        "data_source.schema_updated",
    }
)

DEFAULT_DEBOUNCE_MS = 60_000

# The Render client has no timeout. `flush` can make two calls in the 30 s stop window.
DISPATCH_TIMEOUT_SECONDS = 10


def verify_signature(raw_body: str, header: str | None, secret: str) -> bool:
    """Notion signs the raw body with HMAC-SHA256 keyed by the subscription's
    verification token.
    """
    if not header:
        return False
    digest = hmac.new(secret.encode("utf-8"), raw_body.encode("utf-8"), hashlib.sha256)
    expected = f"sha256={digest.hexdigest()}"
    return hmac.compare_digest(expected.encode("utf-8"), header.encode("utf-8"))


def _string_field(body: Any, key: str) -> str:
    """A top-level string field of the parsed body, or "" if it is absent."""
    if not isinstance(body, dict):
        return ""
    value = body.get(key)
    return value if isinstance(value, str) else ""


class NotionWebhook:
    """One pending dispatch lives on the instance, so eight edits in one sitting
    collapse into one run and one health-check pass over every link. If the run cannot
    start, the instance tries again after each wait in `retry_delays`, in seconds. After
    the last retry fails, it calls `on_give_up` with a message.

    There is no filter on database ID. Under Notion API version 2025-09-03 an event's
    `data.parent.id` is a data source ID rather than the database ID in
    NOTION_LINKS_DATABASE_ID, so an ID filter would drop every event. The integration
    is shared with only the two databases, and the debounce absorbs whatever else
    arrives.
    """

    def __init__(
        self,
        *,
        dispatch: Dispatch,
        task: str,
        secret: str | None = None,
        debounce_ms: int = DEFAULT_DEBOUNCE_MS,
        retry_delays: tuple[float, ...] = (5, 30, 120, 600),
        on_give_up: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._dispatch = dispatch
        self._task = task
        self._secret = secret
        self._debounce_ms = debounce_ms
        self._retry_delays = retry_delays
        self._on_give_up = on_give_up
        #: The task that sleeps through the quiet period or a retry wait.
        self._pending: asyncio.Task[None] | None = None
        #: The dispatch call that has not returned yet. It does not include retry waits.
        self._dispatching: asyncio.Task[bool] | None = None

    @property
    def task(self) -> str:
        """The Workflow task that each run starts."""
        return self._task

    def _schedule(self) -> None:
        if self._pending is not None:
            self._pending.cancel()
        self._pending = asyncio.create_task(self._dispatch_after_quiet())

    async def _dispatch_after_quiet(self) -> None:
        for delay in (self._debounce_ms / 1000, *self._retry_delays):
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
            self._pending = None
            self._dispatching = asyncio.create_task(self._dispatch_now())
            try:
                started = await self._dispatching
            finally:
                self._dispatching = None
            # An edit that arrived during the dispatch has its own timer.
            if started or self._pending is not None:
                return
            # Wait in _pending, so a new edit or a shutdown can replace the retry.
            self._pending = asyncio.current_task()
        self._pending = None
        attempts = 1 + len(self._retry_delays)
        log.error("gave up on %s after %d attempts", self._task, attempts)
        if self._on_give_up is not None:
            await self._on_give_up(
                f"The web service could not start {self._task} after {attempts} attempts.\n"
                "The latest Notion edits are not on the site.\n"
                "See the web service log."
            )

    async def _dispatch_now(self) -> bool:
        """Return True if the run started."""
        try:
            async with asyncio.timeout(DISPATCH_TIMEOUT_SECONDS):
                started = await self._dispatch(self._task, [{}])
            log.info("dispatched %s (%s)", self._task, started.get("runId"))
        except Exception as error:
            log.error("dispatch failed: %r", error)
            return False
        return True

    async def flush(self) -> None:
        """Start the waiting run now, and wait for a dispatch already in flight.
        For shutdown, so a deploy during the quiet period or a retry wait does not
        drop the edit. This last attempt has no retry.
        """
        dispatching = self._dispatching
        if dispatching is not None:
            await dispatching
        pending, self._pending = self._pending, None
        if pending is not None:
            pending.cancel()
            await self._dispatch_now()

    def handle(self, request: WebhookRequest) -> WebhookResponse:
        # Creating a subscription makes Notion POST the verification token once, with
        # no signature and before there is a secret to check it against. So an
        # unsigned handshake is accepted while the secret is unset, and never after.
        if self._secret and not verify_signature(
            request.raw_body, request.headers.get("x-notion-signature"), self._secret
        ):
            return WebhookResponse(401, {"error": "bad signature"})

        try:
            body = json.loads(request.raw_body)
        except ValueError:
            return WebhookResponse(400, {"error": "bad JSON"})

        token = _string_field(body, "verification_token")
        if token:
            if not self._secret:
                log.info("notion verification_token: %s", token)
            return WebhookResponse(200, {"ok": True})

        # Before the secret is set, there is no way to know that an event is from
        # Notion. Accept only the handshake.
        if not self._secret:
            return WebhookResponse(401, {"error": "webhook secret is not set"})

        if _string_field(body, "type") not in REBUILD_EVENTS:
            return WebhookResponse(204)

        self._schedule()
        # Not a run ID: the run does not exist yet, and will not for debounce_ms. A
        # deploy before the run starts makes one attempt at shutdown. A crash or a
        # failure of every attempt drops the edit. Notion does not send the event
        # again, because this answer was a success.
        return WebhookResponse(202, {"scheduled": True})
