"""The handler takes a request object and a dispatch function, so these run with no
server, no Render API key, and no real debounce window.

DEBOUNCE_MS is 40 here rather than the production 60_000, so the tests wait
milliseconds instead of minutes.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from grouplink import notion_webhook
from grouplink.notion_webhook import NotionWebhook, WebhookRequest
from tests.helpers import sign

SECRET = "verification-token"
TASK = "grouplink.rebuild"
DEBOUNCE_MS = 40


def event(type: str) -> dict[str, Any]:
    return {"id": "evt-1", "type": type, "data": {"parent": {"id": "ds-1"}}}


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[Any]]] = []
        self.called = asyncio.Event()

    async def __call__(self, task: str, args: list[Any]) -> dict[str, str]:
        self.calls.append((task, args))
        self.called.set()
        return {"runId": "run-1"}


class Flaky(Recorder):
    """Fails the first `failures` calls, then works."""

    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures

    async def __call__(self, task: str, args: list[Any]) -> dict[str, str]:
        result = await super().__call__(task, args)
        if len(self.calls) <= self.failures:
            raise RuntimeError("the Workflow service is down")
        return result


class Setup:
    """Signed and secret by default; pass `secret=None` for the handshake case."""

    def __init__(self, *, dispatch: Any = None, **overrides: Any) -> None:
        self.dispatch = dispatch or Recorder()
        options: dict[str, Any] = {
            "dispatch": self.dispatch,
            "task": TASK,
            "debounce_ms": DEBOUNCE_MS,
            "secret": SECRET,
        }
        options.update(overrides)
        self.webhook = NotionWebhook(**options)

    def raw_post(self, raw_body: str, headers: dict[str, str] | None = None) -> Any:
        return self.webhook.handle(WebhookRequest(headers=headers or {}, raw_body=raw_body))

    def post(self, body: Any, headers: dict[str, str] | None = None) -> Any:
        return self.raw_post(json.dumps(body), headers)

    def signed_post(self, body: Any) -> Any:
        raw_body = json.dumps(body)
        return self.raw_post(raw_body, {"x-notion-signature": sign(raw_body, SECRET)})

    async def dispatched(self) -> None:
        """Wait until the fake dispatch is called."""
        await asyncio.wait_for(self.dispatch.called.wait(), timeout=1)

    async def quiet(self) -> None:
        """Let three debounce windows pass, for a test that expects no dispatch."""
        await asyncio.sleep(DEBOUNCE_MS / 1000 * 3)


class TestNotionWebhook:
    async def test_schedules_one_dispatch_for_a_signed_event(self) -> None:
        s = Setup()

        response = s.signed_post(event("page.properties_updated"))
        assert (response.status, response.body) == (202, {"scheduled": True})
        assert s.dispatch.calls == []

        await s.dispatched()
        await s.quiet()
        assert s.dispatch.calls == [(TASK, [{}])]

    async def test_rejects_a_wrong_signature_without_scheduling_anything(self) -> None:
        s = Setup()
        body = event("page.created")

        wrong = {"x-notion-signature": sign(json.dumps(body), "wrong")}
        assert s.post(body, wrong).status == 401
        assert s.post(body).status == 401

        await s.quiet()
        assert s.dispatch.calls == []

    async def test_rejects_a_signature_that_is_not_ascii(self) -> None:
        assert Setup().raw_post("{}", {"x-notion-signature": "sha256=é"}).status == 401

    async def test_accepts_the_unsigned_handshake_only_while_the_secret_is_unset(self) -> None:
        handshake = {"verification_token": "secret-from-notion"}

        assert Setup(secret=None).post(handshake).status == 200
        assert Setup().post(handshake).status == 401

    async def test_rejects_an_event_while_the_secret_is_unset(self) -> None:
        s = Setup(secret=None)

        response = s.post(event("page.created"))
        assert (response.status, response.body) == (401, {"error": "webhook secret is not set"})

        await s.quiet()
        assert s.dispatch.calls == []

    async def test_logs_an_unsigned_token_only_while_the_secret_is_unset(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO)

        assert Setup().post({"verification_token": "ntn_test_token"}).status == 401
        assert "ntn_test_token" not in caplog.text

        # Show that the log capture works.
        assert Setup(secret=None).post({"verification_token": "ntn_test_token"}).status == 200
        assert "ntn_test_token" in caplog.text

    async def test_does_not_log_a_signed_token_when_the_secret_is_set(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO)
        assert Setup().signed_post({"verification_token": "ntn_test_token"}).status == 200
        assert "ntn_test_token" not in caplog.text

    async def test_rejects_a_body_that_is_not_json(self) -> None:
        assert Setup(secret=None).raw_post("{").status == 400

    async def test_ignores_an_event_type_outside_the_rebuild_list(self) -> None:
        s = Setup()

        response = s.signed_post(event("comment.created"))
        assert (response.status, response.body) == (204, None)

        await s.quiet()
        assert s.dispatch.calls == []

    async def test_collapses_a_burst_of_edits_into_one_run(self) -> None:
        s = Setup()

        for _ in range(3):
            s.signed_post(event("page.content_updated"))
            await asyncio.sleep(DEBOUNCE_MS / 1000 / 2)
        assert s.dispatch.calls == []

        await s.dispatched()
        await s.quiet()
        assert len(s.dispatch.calls) == 1

    async def test_a_failing_dispatch_does_not_take_the_receiver_down(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def boom(task: str, args: list[Any]) -> dict[str, str]:
            raise RuntimeError("the Workflow service is down")

        s = Setup(dispatch=boom)
        assert s.signed_post(event("page.created")).status == 202
        await s.quiet()

        assert "dispatch failed: RuntimeError('the Workflow service is down')" in caplog.text
        assert s.signed_post(event("page.created")).status == 202

    async def test_flush_starts_the_waiting_run_without_the_quiet_period(self) -> None:
        s = Setup()
        s.signed_post(event("page.created"))

        await s.webhook.flush()
        assert s.dispatch.calls == [(TASK, [{}])]

        # The cancelled timer must not start a second run.
        await s.quiet()
        assert s.dispatch.calls == [(TASK, [{}])]

    async def test_flush_does_nothing_when_no_run_is_waiting(self) -> None:
        s = Setup()
        await s.webhook.flush()
        assert s.dispatch.calls == []

        s.signed_post(event("page.created"))
        await s.dispatched()
        await s.webhook.flush()
        assert len(s.dispatch.calls) == 1

    async def test_flush_waits_for_a_dispatch_already_in_flight(self) -> None:
        release = asyncio.Event()
        calls: list[str] = []

        async def slow(task: str, args: list[Any]) -> dict[str, str]:
            calls.append(task)
            await release.wait()
            return {"runId": "run-1"}

        s = Setup(dispatch=slow)
        s.signed_post(event("page.created"))
        # Past the quiet period, so the dispatch has started and is blocked.
        await asyncio.sleep(DEBOUNCE_MS / 1000 * 2)
        assert calls == [TASK]

        flush = asyncio.create_task(s.webhook.flush())
        await asyncio.sleep(0)
        assert not flush.done()

        release.set()
        await flush
        assert calls == [TASK]

    async def test_retries_a_failed_dispatch(self) -> None:
        s = Setup(dispatch=Flaky(failures=2), retry_delays=(0.01, 0.01, 0.01))

        s.signed_post(event("page.created"))
        await asyncio.sleep(0.3)
        assert len(s.dispatch.calls) == 3

    async def test_stops_after_the_last_retry(self, caplog: pytest.LogCaptureFixture) -> None:
        s = Setup(dispatch=Flaky(failures=10), retry_delays=(0.01, 0.01))

        s.signed_post(event("page.created"))
        await asyncio.sleep(0.3)
        assert len(s.dispatch.calls) == 3
        assert "gave up on grouplink.rebuild after 3 attempts" in caplog.text

    async def test_reports_once_after_the_last_retry(self) -> None:
        reports: list[tuple[int, str]] = []

        async def on_give_up(text: str) -> None:
            reports.append((len(dispatch.calls), text))

        dispatch = Flaky(failures=10)
        s = Setup(dispatch=dispatch, retry_delays=(0.01, 0.01), on_give_up=on_give_up)

        s.signed_post(event("page.created"))
        await asyncio.sleep(0.3)
        assert [calls for calls, _ in reports] == [3]
        assert "grouplink.rebuild" in reports[0][1]

    async def test_reports_nothing_when_a_retry_works(self) -> None:
        reports: list[str] = []

        async def on_give_up(text: str) -> None:
            reports.append(text)

        s = Setup(dispatch=Flaky(failures=1), retry_delays=(0.01,), on_give_up=on_give_up)

        s.signed_post(event("page.created"))
        await asyncio.sleep(0.3)
        assert len(s.dispatch.calls) == 2
        assert reports == []

    async def test_a_new_edit_replaces_the_retry(self) -> None:
        s = Setup(dispatch=Flaky(failures=1), retry_delays=(0.2,))

        s.signed_post(event("page.created"))
        await s.dispatched()
        await asyncio.sleep(0.02)
        s.signed_post(event("page.content_updated"))
        # Longer than the retry wait, so a retry that was not replaced would show.
        await asyncio.sleep(0.4)
        assert len(s.dispatch.calls) == 2

    async def test_flush_does_not_wait_for_a_retry(self) -> None:
        s = Setup(dispatch=Flaky(failures=1), retry_delays=(60,))

        s.signed_post(event("page.created"))
        await s.dispatched()
        await asyncio.sleep(0.02)
        await asyncio.wait_for(s.webhook.flush(), timeout=1)
        assert len(s.dispatch.calls) == 2

    async def test_flush_tries_again_when_the_dispatch_in_flight_fails(self) -> None:
        release = asyncio.Event()
        calls: list[str] = []

        async def fails_once(task: str, args: list[Any]) -> dict[str, str]:
            calls.append(task)
            await release.wait()
            if len(calls) == 1:
                raise RuntimeError("the Workflow service is down")
            return {"runId": "run-1"}

        s = Setup(dispatch=fails_once, retry_delays=(60,))
        s.signed_post(event("page.created"))
        # Past the quiet period, so the dispatch has started and is blocked.
        await asyncio.sleep(DEBOUNCE_MS / 1000 * 2)
        assert calls == [TASK]

        flush = asyncio.create_task(s.webhook.flush())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(flush, timeout=1)
        assert calls == [TASK, TASK]

    async def test_retries_a_dispatch_that_never_returns(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(notion_webhook, "DISPATCH_TIMEOUT_SECONDS", 0.05)
        calls: list[str] = []

        async def hangs_once(task: str, args: list[Any]) -> dict[str, str]:
            calls.append(task)
            if len(calls) == 1:
                await asyncio.Event().wait()
            return {"runId": "run-1"}

        s = Setup(dispatch=hangs_once, retry_delays=(0.01,))
        s.signed_post(event("page.created"))
        await asyncio.sleep(0.3)
        assert calls == [TASK, TASK]

    async def test_flush_returns_when_the_dispatch_in_flight_hangs(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(notion_webhook, "DISPATCH_TIMEOUT_SECONDS", 0.2)
        calls: list[str] = []

        async def hangs(task: str, args: list[Any]) -> dict[str, str]:
            calls.append(task)
            await asyncio.Event().wait()
            return {"runId": "run-1"}

        s = Setup(dispatch=hangs, retry_delays=(60,))
        s.signed_post(event("page.created"))
        # Past the quiet period, so the dispatch has started and hangs.
        await asyncio.sleep(DEBOUNCE_MS / 1000 * 2)
        assert calls == [TASK]

        await asyncio.wait_for(s.webhook.flush(), timeout=1)
        assert calls == [TASK, TASK]
        assert "dispatch failed: TimeoutError()" in caplog.text


@pytest.mark.parametrize(
    "type",
    [
        "page.created",
        "page.deleted",
        "page.undeleted",
        "page.properties_updated",
        "page.content_updated",
        "data_source.content_updated",
        "data_source.schema_updated",
    ],
)
async def test_every_rebuild_event_schedules_a_run(type: str) -> None:
    s = Setup()
    assert s.signed_post(event(type)).status == 202
    await s.dispatched()
    await s.quiet()
    assert len(s.dispatch.calls) == 1
