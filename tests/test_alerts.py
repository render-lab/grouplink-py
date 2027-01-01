"""post_alert, with an httpx.MockTransport in place of Slack."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable

import httpx
import pytest

from grouplink.alerts import post_alert

URL = "https://hooks.slack.com/services/T000/B000/secret-part"


@pytest.fixture(autouse=True)
def webhook_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLACK_WEBHOOK_URL", URL)


async def post(text: str, route: Callable[[httpx.Request], httpx.Response]) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as http:
        await post_alert(text, http=http)


def recorder(requests: list[httpx.Request]) -> Callable[[httpx.Request], httpx.Response]:
    def route(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    return route


async def test_posts_the_text() -> None:
    requests: list[httpx.Request] = []
    await post("a link is dead", recorder(requests))

    assert [(r.method, str(r.url)) for r in requests] == [("POST", URL)]
    assert json.loads(requests[0].content) == {"text": "a link is dead"}


async def test_escapes_the_characters_slack_reads_as_control_characters() -> None:
    requests: list[httpx.Request] = []
    await post("<!channel> Q&A &lt;", recorder(requests))

    assert json.loads(requests[0].content) == {"text": "&lt;!channel&gt; Q&amp;A &amp;lt;"}


async def test_gives_up_on_a_server_that_never_answers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def hang(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        return httpx.Response(200)

    monkeypatch.setattr("grouplink.alerts.TIMEOUT_SECONDS", 0.05)
    async with asyncio.timeout(1):
        await post("hello", hang)

    assert "Slack alert failed: TimeoutError" in caplog.text


@pytest.mark.parametrize("url", [None, ""])
async def test_does_nothing_with_no_url(monkeypatch: pytest.MonkeyPatch, url: str | None) -> None:
    if url is None:
        monkeypatch.delenv("SLACK_WEBHOOK_URL")
    else:
        monkeypatch.setenv("SLACK_WEBHOOK_URL", url)
    requests: list[httpx.Request] = []
    await post("hello", recorder(requests))

    assert requests == []


async def test_does_not_log_the_url_after_a_good_post(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    await post("hello", recorder([]))

    assert "secret-part" not in caplog.text


async def test_logs_the_status_of_a_failed_post_without_the_url(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    await post("hello", lambda request: httpx.Response(500))

    assert "Slack alert failed with status 500" in caplog.text
    assert "secret-part" not in caplog.text


async def test_logs_the_type_of_an_error_without_its_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"no route to {request.url}")

    caplog.set_level(logging.INFO)
    await post("hello", refuse)

    assert "Slack alert failed: ConnectError" in caplog.text
    assert "secret-part" not in caplog.text


async def test_does_not_raise_on_a_url_httpx_cannot_read(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com:secret-part")
    await post("hello", recorder([]))

    assert "Slack alert failed: InvalidURL" in caplog.text
    assert "secret-part" not in caplog.text
