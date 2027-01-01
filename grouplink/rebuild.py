"""grouplink.rebuild — read the profiles and their links from Notion, health-check
the links, publish the site to Key Value for the web service to serve, and log the outcome.
Problems and failures also go to Slack.

Every `await ctx.run(...)` below is a separate durable run on its own instance, with
that task's retry policy, tracked in the dashboard. The health check fans out
in batches of BATCH_SIZE, so the run opens at most that many checks at a time.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TypedDict

from render import TaskContext
from render.client.errors import TaskRunError

from grouplink.alerts import post_alert
from grouplink.app import app
from grouplink.check_link import REFUSED_STATUSES, check_link
from grouplink.config import RebuildConfig, RebuildInput, load_config
from grouplink.icons import DEFAULT_ICON
from grouplink.links import (
    HIDDEN_REASON,
    SkippedRow,
    fetchable_urls,
    skipped_rows,
    to_page_model,
    unique_urls,
    unknown_icons,
)
from grouplink.publish import publish_site
from grouplink.read_notion import NotionSite, read_notion_site
from grouplink.snapshot import build_snapshot, parse_snapshot

log = logging.getLogger(__name__)


#: Without a cap, a 100-row database opens 100 concurrent runs and hits every
#: linked site at once.
BATCH_SIZE = 10


class SkippedRowDTO(TypedDict):
    title: str
    url: str
    reason: str


class RebuildResult(TypedDict):
    #: Profiles in the snapshot.
    pageCount: int
    #: Distinct card URLs across every page.
    linkCount: int
    #: Link rows read from Notion that render on no page, and why.
    skipped: list[SkippedRowDTO]
    deadLinks: list[str]
    #: sha256 of the snapshot's pages and default slug.
    hash: str
    #: Whether the run changed the site in Key Value.
    published: bool
    siteUrl: str
    dryRun: bool


@app.task(name="grouplink.rebuild")
async def rebuild(ctx: TaskContext, input: RebuildInput | None = None) -> RebuildResult:
    cfg: RebuildConfig | None = None
    try:
        cfg = load_config(input)
        return await _rebuild(ctx, cfg)
    except Exception as error:
        # With no config, the run cannot know if it is a dry run.
        if cfg is None or not cfg.dry_run:
            # Render tries a failed run again, and the task does not get the attempt number.
            await post_alert(
                "An attempt of grouplink.rebuild failed. Render tries a failed run up to 3 more "
                f"times.\n{type(error).__name__}: {error}"
            )
        raise


async def _rebuild(ctx: TaskContext, cfg: RebuildConfig) -> RebuildResult:
    # The snapshot keeps this time, so an older read cannot replace a newer one.
    started_at = datetime.now(UTC)

    # 1) Parallel fan-out: read both databases and the Section options.
    site = await read_notion_site(ctx, cfg)
    pages = site.pages

    skipped = _report_notion_problems(site)

    # A link on three pages is one URL to health-check. A mailto: card renders from
    # its Notion row alone, so it is a card URL but not a web URL and skips stage 2.
    rows = [row for page in pages for row in page.rows]
    card_urls = unique_urls(rows)
    web_urls = fetchable_urls(card_urls)

    # 2) Batched fan-out: health-check every link.
    statuses = await _map_in_batches(web_urls, lambda url: _check(ctx, url))
    dead_links = [
        f"{url} ({'no response or a server error' if status is None else status})"
        for url, status in zip(web_urls, statuses, strict=True)
        if _unreachable(status)
    ]

    # 3) Build the snapshot the web service serves: every profile's page model and
    #    the slug the root page shows.
    models = {page.profile.slug: to_page_model(page) for page in pages}
    snapshot = build_snapshot(models, cfg.default_slug, started_at)
    snapshot_hash = parse_snapshot(snapshot).hash

    result: RebuildResult = {
        "pageCount": len(pages),
        "linkCount": len(card_urls),
        "skipped": [_to_skipped_dto(row) for row in skipped],
        "deadLinks": dead_links,
        "hash": snapshot_hash,
        "published": False,
        "siteUrl": cfg.site_url,
        "dryRun": cfg.dry_run,
    }

    # Dry-run lives here in the caller, not in the packs.
    if cfg.dry_run:
        return result

    # 4) Chained run: publish the snapshot. The page is live when the run returns.
    outcome = await ctx.run(publish_site, {"value": snapshot})
    if outcome == "stale":
        log.info("a newer rebuild is already live, so this run published nothing")
        return result
    if outcome == "unchanged":
        if dead_links:
            _log_outcome("grouplink is unchanged, but some links are unreachable.", dead_links)
    else:
        result["published"] = True
        _log_outcome(
            f"grouplink is live with {len(card_urls)} links across {len(pages)} pages. "
            f"{cfg.site_url}",
            dead_links,
        )
    await _alert_problems(dead_links, skipped)
    return result


async def _map_in_batches[T, R](items: list[T], fn: Callable[[T], Awaitable[R]]) -> list[R]:
    """asyncio.gather in batches of BATCH_SIZE, in input order."""
    results: list[R] = []
    for start in range(0, len(items), BATCH_SIZE):
        batch = items[start : start + BATCH_SIZE]
        results.extend(await asyncio.gather(*(fn(item) for item in batch)))
    return results


async def _check(ctx: TaskContext, url: str) -> int | None:
    """The GET's status, or None when the check fails after its retries."""
    try:
        return await ctx.run(check_link, {"url": url})
    except TaskRunError as error:
        log.warning("health check failed for %s: %s", url, error)
        return None


def _report_notion_problems(site: NotionSite) -> list[SkippedRow]:
    """Logs what you can see in Notion but the site does not show: a row that
    reaches no page, and an Icon option no file matches. Both are otherwise silent.
    Returns the skipped rows, which the run reports as part of its result.
    """
    skipped = skipped_rows(site.link_pages, site.profiles) + site.unservable
    for row in skipped:
        log.info('skipped "%s": %s', row.title, row.reason)
    for name in unknown_icons(site.link_pages):
        log.info('unknown Icon "%s", using %s', name, DEFAULT_ICON)
    return skipped


def _unreachable(status: int | None) -> bool:
    if status is None:
        return True
    return not 200 <= status < 300 and status not in REFUSED_STATUSES


def _to_skipped_dto(row: SkippedRow) -> SkippedRowDTO:
    return {"title": row.title, "url": row.url, "reason": row.reason}


async def _alert_problems(dead_links: list[str], skipped: list[SkippedRow]) -> None:
    """Post one message with the dead links and the skipped rows, if there are any."""
    lines = [f"Dead link: {link}" for link in dead_links]
    lines += [
        f"Skipped row: {row.title}: {row.reason}" for row in skipped if row.reason != HIDDEN_REASON
    ]
    if lines:
        await post_alert("\n".join(["grouplink.rebuild found problems.", *lines]))


def _log_outcome(text: str, dead_links: list[str]) -> None:
    body = f"{text}\nUnreachable: {', '.join(dead_links)}" if dead_links else text
    log.info(body)
