"""grouplink.publishSite: write a snapshot unless a later read of Notion is published."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer

from grouplink import publish
from grouplink.page import PageModel
from grouplink.publish import PublishOutcome, publish_site_impl
from grouplink.snapshot import SITE_KEY, build_snapshot, parse_snapshot


def snapshot(minute: int, name: str = "X") -> str:
    """A snapshot of a run that started to read Notion at 10:`minute`."""
    pages = {"shifra": PageModel(name=name, tagline="", cards=[])}
    return build_snapshot(pages, "shifra", datetime(2026, 12, 1, 10, minute, tzinfo=UTC))


@pytest.fixture
def redis() -> FakeAsyncRedis:
    return FakeAsyncRedis(decode_responses=True)


async def run(redis: FakeAsyncRedis, value: str) -> PublishOutcome:
    return await publish_site_impl(None, {"value": value}, redis=redis)


async def test_publishes_when_the_key_is_missing(redis: FakeAsyncRedis) -> None:
    assert await run(redis, snapshot(0)) == "published"
    assert await redis.get(SITE_KEY) == snapshot(0)


async def test_publishes_over_an_older_snapshot(redis: FakeAsyncRedis) -> None:
    await redis.set(SITE_KEY, snapshot(0, "X"))

    assert await run(redis, snapshot(1, "Y")) == "published"
    assert await redis.get(SITE_KEY) == snapshot(1, "Y")


async def test_publishes_over_a_value_it_cannot_read(redis: FakeAsyncRedis) -> None:
    await redis.set(SITE_KEY, "not json")

    assert await run(redis, snapshot(0)) == "published"
    assert await redis.get(SITE_KEY) == snapshot(0)


async def test_refuses_to_replace_a_newer_snapshot(redis: FakeAsyncRedis) -> None:
    await redis.set(SITE_KEY, snapshot(2, "X"))

    assert await run(redis, snapshot(1, "Y")) == "stale"
    assert await redis.get(SITE_KEY) == snapshot(2, "X")


async def test_moves_the_time_forward_when_the_pages_match(redis: FakeAsyncRedis) -> None:
    await redis.set(SITE_KEY, snapshot(0))

    assert await run(redis, snapshot(2)) == "unchanged"
    assert parse_snapshot(await redis.get(SITE_KEY)).built_at == "2026-12-01T10:02:00Z"


async def test_an_undone_edit_does_not_come_back(redis: FakeAsyncRedis) -> None:
    await run(redis, snapshot(0, "X"))
    await run(redis, snapshot(2, "X"))

    assert await run(redis, snapshot(1, "Y")) == "stale"
    assert await redis.get(SITE_KEY) == snapshot(2, "X")


async def test_checks_again_when_another_run_publishes_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = FakeServer()
    redis = FakeAsyncRedis(server=server, decode_responses=True)
    other = FakeRedis(server=server, decode_responses=True)
    await redis.set(SITE_KEY, snapshot(0))

    def parse_then_lose_the_race(raw: str) -> object:
        # The task parses the old value between its read and its write.
        if raw == snapshot(0):
            other.set(SITE_KEY, snapshot(2, "Z"))
        return parse_snapshot(raw)

    monkeypatch.setattr(publish, "parse_snapshot", parse_then_lose_the_race)

    assert await run(redis, snapshot(1, "Y")) == "stale"
    assert await redis.get(SITE_KEY) == snapshot(2, "Z")


async def test_the_snapshot_has_no_ttl(redis: FakeAsyncRedis) -> None:
    await run(redis, snapshot(0))

    assert await redis.ttl(SITE_KEY) == -1


async def test_refuses_to_run_without_a_redis_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)

    with pytest.raises(ValueError, match="REDIS_URL"):
        await publish_site_impl(None, {"value": snapshot(0)})
