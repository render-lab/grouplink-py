"""grouplink.checkLink, with an httpx.MockTransport in place of the linked site."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from render_lab_tasks_core.http import ApiError
from render_lab_tasks_http.client import Client, Deps

from grouplink.check_link import check_link_impl


async def check(status: int) -> int:
    transport = httpx.MockTransport(lambda request: httpx.Response(status))
    async with httpx.AsyncClient(transport=transport) as http:
        ctx: Any = None
        return await check_link_impl(
            ctx, {"url": "https://example.com"}, deps=Deps(http=Client(http, env={}))
        )


@pytest.mark.parametrize("status", [200, 404, 999])
async def test_returns_the_status(status: int) -> None:
    assert await check(status) == status


async def test_raises_on_a_server_error_so_the_task_retries() -> None:
    with pytest.raises(ApiError):
        await check(503)
