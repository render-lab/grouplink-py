"""A task that writes the site snapshot, unless a later read of Notion is published.

The read and the write are one Redis transaction. As two runs, they let another
rebuild publish between them.
"""

from __future__ import annotations

import os
from typing import Literal, TypedDict

from redis.asyncio import Redis
from redis.asyncio.client import Pipeline
from render import Retry, TaskContext, Workflows

from grouplink.snapshot import SITE_KEY, Snapshot, parse_snapshot

app = Workflows()

PUBLISH_RETRY = Retry(max_retries=3, wait_duration_ms=1000, backoff_scaling=2)


class PublishInput(TypedDict):
    value: str  # The JSON from build_snapshot.


type PublishOutcome = Literal["published", "unchanged", "stale"]


async def publish_site_impl(
    ctx: TaskContext, input: PublishInput, *, redis: Redis | None = None
) -> PublishOutcome:
    """Raises ValueError when there is no `redis` and REDIS_URL is unset."""
    if redis is not None:
        return await _publish(redis, input["value"])

    url = os.environ.get("REDIS_URL")
    if not url:
        raise ValueError("set REDIS_URL to the grouplink-cache Key Value connection string")
    async with Redis.from_url(
        url, decode_responses=True, socket_connect_timeout=30, socket_timeout=30
    ) as client:
        return await _publish(client, input["value"])


@app.task(name="grouplink.publishSite", retry=PUBLISH_RETRY)
async def publish_site(ctx: TaskContext, input: PublishInput) -> PublishOutcome:
    return await publish_site_impl(ctx, input)


async def _publish(redis: Redis, value: str) -> PublishOutcome:
    new = parse_snapshot(value)

    async def write(pipe: Pipeline) -> PublishOutcome:
        current = _readable(await pipe.get(SITE_KEY))
        # builtAt has one fixed format, so the string order is the time order.
        if current is not None and current.built_at > new.built_at:
            return "stale"
        # One SET with no TTL, so Key Value never evicts the site. Write it when the
        # pages match too. builtAt then moves forward, and an older run cannot
        # publish an edit that was undone.
        pipe.multi()  # type: ignore[no-untyped-call]
        pipe.set(SITE_KEY, value)
        return "unchanged" if current is not None and current.hash == new.hash else "published"

    # Runs `write` again when the key changes before the SET.
    outcome: PublishOutcome = await redis.transaction(write, SITE_KEY, value_from_callable=True)
    return outcome


def _readable(value: str | None) -> Snapshot | None:
    """The published snapshot. None when there is none this build can read."""
    if not value:
        return None
    try:
        return parse_snapshot(value)
    except ValueError:
        return None
