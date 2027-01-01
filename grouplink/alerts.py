"""Post a message to Slack through an incoming webhook."""

from __future__ import annotations

import asyncio
import logging
import os

import httpx

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 5

# httpx logs each request URL at INFO. The Slack webhook URL is a secret.
logging.getLogger("httpx").setLevel(logging.WARNING)


async def post_alert(text: str, *, http: httpx.AsyncClient | None = None) -> None:
    """Post `text` to the webhook in SLACK_WEBHOOK_URL. Do nothing if it is unset.

    This never raises. The log does not get the error text, because it can contain the URL.
    """
    url = os.environ.get("SLACK_WEBHOOK_URL", "")
    if not url:
        return
    try:
        if http is None:
            async with httpx.AsyncClient() as client:
                await _post(client, url, text)
        else:
            await _post(http, url, text)
    except Exception as error:
        log.error("Slack alert failed: %s", type(error).__name__)


async def _post(http: httpx.AsyncClient, url: str, text: str) -> None:
    # An httpx timeout limits each read and write. This one limits the whole request.
    async with asyncio.timeout(TIMEOUT_SECONDS):
        response = await http.post(url, json={"text": _escape(text)})
    if not response.is_success:
        log.error("Slack alert failed with status %d", response.status_code)


def _escape(text: str) -> str:
    """Slack reads these three characters as control characters, as in `<!channel>`."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
