"""A task that gets a link and returns the HTTP status.

The HTTP pack raises on a status of 500 or more, and the parent run gets only the
error text. This task calls the pack's code in its own run, so it can read the status.
The pack has no HEAD method, so the task sends a GET and drops the body.
"""

from __future__ import annotations

from typing import TypedDict

from render import TaskContext, Workflows
from render_lab_tasks_core.http import ApiError
from render_lab_tasks_http.client import Deps
from render_lab_tasks_http.request import request_impl
from render_lab_tasks_http.retry import HTTP_RETRY

app = Workflows()

#: Statuses that mean the URL resolved but refused an unadorned GET. X answers 403 and
#: LinkedIn answers 999 for a request with no browser fingerprint, so neither is dead.
REFUSED_STATUSES = frozenset({401, 403, 405, 429, 999})


class CheckLinkInput(TypedDict):
    url: str


async def check_link_impl(
    ctx: TaskContext, input: CheckLinkInput, *, deps: Deps | None = None
) -> int:
    """The status of a GET. Raises ApiError on a status of 500 or more that is not in
    REFUSED_STATUSES, so that the task retries it.
    """
    try:
        result = await request_impl(ctx, {"method": "GET", "url": input["url"]}, deps=deps)
    except ApiError as error:
        if error.status in REFUSED_STATUSES:
            return error.status
        raise
    return int(result["status"])


@app.task(name="grouplink.checkLink", retry=HTTP_RETRY)
async def check_link(ctx: TaskContext, input: CheckLinkInput) -> int:
    return await check_link_impl(ctx, input)
