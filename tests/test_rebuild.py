"""Composition test. Drives the real grouplink.rebuild task, routing every chained
ctx.run to the owning pack's *_impl with a fake injected at the vendor port. No
network and no secrets, but the pack code, the DTO mapping, and the composition in
grouplink/rebuild.py are all real.

The vendor port for both packs is an httpx.AsyncClient, so the fake goes
in as an httpx.MockTransport and the pack's own request building, pagination, and DTO
mapping all run. grouplink.publishSite talks to redis instead, so it gets a fake
redis.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
import pytest
from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer
from render.client.errors import TaskRunError
from render_lab_tasks_http.client import Client as HttpPackClient
from render_lab_tasks_http.client import Deps as HttpDeps
from render_lab_tasks_notion.client import Client as NotionPackClient
from render_lab_tasks_notion.client import Deps as NotionDeps
from render_lab_tasks_notion.query_database import query_database_impl

from grouplink.check_link import check_link_impl
from grouplink.links import HIDDEN_REASON, LINK_SORTS
from grouplink.notion_schema import read_select_options_impl
from grouplink.page import PageModel, render_page
from grouplink.publish import publish_site_impl
from grouplink.rebuild import rebuild
from grouplink.snapshot import SITE_KEY, Snapshot, build_snapshot, parse_snapshot

ENV = {
    "NOTION_LINKS_DATABASE_ID": "db_links",
    "NOTION_PROFILES_DATABASE_ID": "db_profiles",
    "SITE_DEFAULT_SLUG": "shifra",
    "SITE_URL": "https://grouplink.onrender.com",
    "NOTION_TOKEN": "notion-token",
    "DRY_RUN": "false",
}

SHIFRA = "profile-shifra"
ALEX = "profile-alex"


def title_prop(text: str) -> dict[str, Any]:
    return {"type": "title", "title": [{"plain_text": text}]}


def raw_page(
    title: str,
    url: str,
    n: int,
    visible: bool = True,
    profiles: list[str] | None = None,
    everyone: bool = False,
    order: float | None = None,
    section: str | None = None,
) -> dict[str, Any]:
    """`n` only makes the Notion page id unique. An `order` or `section` of None is an
    empty cell.
    """
    return {
        "id": f"p-{n}",
        "url": f"https://www.notion.so/p-{n}",
        "created_time": "2026-01-01T00:00:00.000Z",
        "last_edited_time": "2026-01-01T00:00:00.000Z",
        "properties": {
            "Title": title_prop(title),
            "URL": {"type": "url", "url": url},
            "Visible": {"type": "checkbox", "checkbox": visible},
            "Everyone": {"type": "checkbox", "checkbox": everyone},
            "Profiles": {
                "type": "relation",
                "relation": [{"id": id} for id in ([SHIFRA] if profiles is None else profiles)],
            },
            "Order": {"type": "number", "number": order},
            "Section": {"type": "select", "select": section and {"name": section}},
        },
    }


def raw_profile(id: str, name: str, slug: str, tagline: str) -> dict[str, Any]:
    return {
        "id": id,
        "url": f"https://www.notion.so/{id}",
        "created_time": "2026-01-01T00:00:00.000Z",
        "last_edited_time": "2026-01-01T00:00:00.000Z",
        "properties": {
            "Name": title_prop(name),
            "Slug": {"type": "rich_text", "rich_text": [{"plain_text": slug}]},
            "Tagline": {"type": "rich_text", "rich_text": [{"plain_text": tagline}]},
        },
    }


LINK_PAGES = [
    # Shared by both profiles, so it must be checked exactly once.
    raw_page("Discord", "https://discord.com/invite/x", 1, profiles=[SHIFRA, ALEX]),
    raw_page("Startups", "https://render.com/startups", 2),
    raw_page("Hidden", "https://render.com/secret", 3, visible=False),
    raw_page("Alex only", "https://example.com/alex", 4, profiles=[ALEX]),
]

PROFILE_PAGES = [
    raw_profile(SHIFRA, "Shifra Williams", "shifra", "Developer relations at Render."),
    raw_profile(ALEX, "Alex Rivera", "alex", "Engineer at Render."),
]


@dataclass
class Fakes:
    #: URL -> status, for grouplink.checkLink. Defaults to 200.
    statuses: dict[str, int] = field(default_factory=dict)
    #: Raw link rows, when a case needs more or fewer than LINK_PAGES.
    links: list[dict[str, Any]] | None = None
    #: Raw profile rows, when a case needs more or fewer than PROFILE_PAGES.
    profiles: list[dict[str, Any]] | None = None
    #: The snapshot Key Value already holds.
    site: str | None = None
    #: The `Section` options in the links database schema, in Notion order.
    section_options: list[str] = field(default_factory=list)


class Harness:
    def __init__(self, fakes: Fakes) -> None:
        self.fakes = fakes
        self.checked: list[str] = []
        #: Data source id -> the body of its Notion query.
        self.notion_queries: dict[str, dict[str, Any]] = {}
        #: Name of every task the run dispatched, in order.
        self.tasks: list[str] = []
        server = FakeServer()
        self.redis = FakeAsyncRedis(server=server, decode_responses=True)
        #: A sync client of the same server, so a test can read with no await.
        self.stored = FakeRedis(server=server, decode_responses=True)
        if fakes.site is not None:
            self.stored.set(SITE_KEY, fakes.site)
        self._in_flight = 0
        self.peak_in_flight = 0
        self._http = httpx.AsyncClient(transport=httpx.MockTransport(self._route))

    # --- the transport every httpx-backed pack is wired to ---

    def _route(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        handler = self._notion if url.host == "api.notion.com" else self._link_site
        return handler(request)

    def _notion(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/v1/databases/"):
            database_id = path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={"data_sources": [{"id": f"ds-{database_id}"}]})
        if path.startswith("/v1/data_sources/") and path.endswith("/query"):
            source = path.split("/")[3]
            self.notion_queries[source] = json.loads(request.content) if request.content else {}
            if source == "ds-db_profiles":
                rows = self.fakes.profiles if self.fakes.profiles is not None else PROFILE_PAGES
            else:
                rows = self.fakes.links if self.fakes.links is not None else LINK_PAGES
            return httpx.Response(
                200, json={"results": rows, "has_more": False, "next_cursor": None}
            )
        if path == "/v1/data_sources/ds-db_links" and request.method == "GET":
            options = [{"name": name} for name in self.fakes.section_options]
            return httpx.Response(
                200,
                json={
                    "properties": {"Section": {"type": "select", "select": {"options": options}}}
                },
            )
        raise AssertionError(f"no fake for Notion {request.method} {path}")

    def _link_site(self, request: httpx.Request) -> httpx.Response:
        """The health check lands here."""
        return httpx.Response(self.fakes.statuses.get(str(request.url), 200))

    # --- the context ---

    async def _check(self, input: dict[str, Any]) -> Any:
        self.checked.append(input["url"])
        self._in_flight += 1
        self.peak_in_flight = max(self.peak_in_flight, self._in_flight)
        try:
            await asyncio.sleep(0)
            return await check_link_impl(
                self.ctx, input, deps=HttpDeps(http=HttpPackClient(self._http, env=ENV))
            )
        finally:
            self._in_flight -= 1

    @property
    def ctx(self) -> Any:
        return self

    async def run(self, task: Any, *args: Any) -> Any:
        routes: dict[str, Callable[[dict[str, Any]], Any]] = {
            "notion.queryDatabase": lambda a: query_database_impl(
                self.ctx, a, deps=NotionDeps(notion=NotionPackClient(self._http, env=ENV))
            ),
            "grouplink.readSelectOptions": lambda a: read_select_options_impl(
                self.ctx, a, deps=NotionDeps(notion=NotionPackClient(self._http, env=ENV))
            ),
            "grouplink.publishSite": lambda a: publish_site_impl(self.ctx, a, redis=self.redis),
            "grouplink.checkLink": self._check,
        }
        self.tasks.append(task.name)
        route = routes.get(task.name)
        if route is None:
            raise AssertionError(f'no fake for ctx.run("{task.name}")')
        try:
            return await route(args[0] if args else {})
        except Exception as error:
            # On Render, ctx.run raises TaskRunError for any subtask failure.
            raise TaskRunError(f"Subtask failed: {error}") from error

    # --- what the run wrote ---

    def site(self) -> str | None:
        return cast("str | None", self.stored.get(SITE_KEY))

    def snapshot(self) -> Snapshot:
        """The snapshot Key Value holds."""
        value = self.site()
        assert value is not None
        return parse_snapshot(value)

    def html(self, slug: str = "shifra") -> str:
        """One profile's page, rendered from the snapshot Key Value holds."""
        snapshot = self.snapshot()
        return render_page(
            snapshot.pages[slug],
            2026,
            profile_slug=slug,
            is_default=slug == snapshot.default_slug,
        )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    def apply(**extra: str) -> None:
        for key, value in {**ENV, **extra}.items():
            monkeypatch.setenv(key, value)

    apply()
    yield apply


def harness(**kwargs: Any) -> Harness:
    return Harness(Fakes(**kwargs))


class TestRebuild:
    async def test_renders_every_visible_link_in_notion_order(self, env: Any) -> None:
        h = harness()
        result = await rebuild.func(h.ctx, {})

        assert result["pageCount"] == 2
        assert result["linkCount"] == 3

        html = h.html()
        assert html.index("Discord") < html.index("Startups")
        assert "Hidden" not in html
        assert "render.com/secret" not in html

    async def test_stops_when_the_visible_column_is_renamed(self, env: Any) -> None:
        row = raw_page("Hidden", "https://render.com/secret", 1, visible=False)
        row["properties"]["Shown"] = row["properties"].pop("Visible")
        h = harness(links=[row])

        with pytest.raises(ValueError, match="no Visible checkbox"):
            await rebuild.func(h.ctx, {})

        # Only the Notion reads ran, so the run checked no link and published nothing.
        assert sorted(h.tasks) == [
            "grouplink.readSelectOptions",
            "notion.queryDatabase",
            "notion.queryDatabase",
        ]

    async def test_sorts_the_links_query_and_leaves_the_profiles_query_unsorted(
        self, env: Any
    ) -> None:
        env(DRY_RUN="true")
        h = harness()
        await rebuild.func(h.ctx, {})

        assert h.notion_queries["ds-db_links"]["sorts"] == LINK_SORTS
        assert "sorts" not in h.notion_queries["ds-db_profiles"]

    async def test_puts_the_tabs_in_the_order_of_the_section_options(self, env: Any) -> None:
        h = harness(
            links=[
                raw_page("Agents link", "https://example.com/a", 1, order=1, section="AI Agents"),
                raw_page("Startups link", "https://example.com/s", 2, order=2, section="Startups"),
            ],
            section_options=["Startups", "AI Agents"],
        )
        await rebuild.func(h.ctx, {})

        html = h.html()
        assert html.index('data-section="startups"') < html.index('data-section="ai-agents"')

    async def test_keeps_a_personal_row_in_its_place_among_the_everyone_rows(
        self, env: Any
    ) -> None:
        h = harness(
            links=[
                raw_page(
                    "Docs", "https://render.com/docs", 1, profiles=[], everyone=True, order=10
                ),
                raw_page("Mine", "https://example.com/mine", 2, order=15),
                raw_page(
                    "Blog", "https://render.com/blog", 3, profiles=[], everyone=True, order=20
                ),
            ]
        )
        await rebuild.func(h.ctx, {})

        shifra = h.html("shifra")
        assert shifra.index("Docs") < shifra.index("Mine") < shifra.index("Blog")

        alex = h.html("alex")
        assert "Mine" not in alex
        assert alex.index("Docs") < alex.index("Blog")

    async def test_puts_a_profiles_links_in_its_own_file_and_nobody_elses(self, env: Any) -> None:
        h = harness()
        await rebuild.func(h.ctx, {})

        assert "Startups" in h.html("shifra")
        assert "Alex only" not in h.html("shifra")
        assert "Alex only" in h.html("alex")
        assert "Startups" not in h.html("alex")
        # The shared link is on both.
        assert "Discord" in h.html("shifra")
        assert "Discord" in h.html("alex")

    async def test_puts_an_everyone_link_on_every_page(self, env: Any) -> None:
        h = harness(
            links=[
                *LINK_PAGES,
                raw_page("Careers", "https://render.com/careers", 5, profiles=[], everyone=True),
            ]
        )
        await rebuild.func(h.ctx, {})

        assert "Careers" in h.html("shifra")
        assert "Careers" in h.html("alex")

    async def test_checks_an_everyone_link_once_not_once_per_page(self, env: Any) -> None:
        h = harness(
            links=[
                *LINK_PAGES,
                raw_page("Careers", "https://render.com/careers", 5, profiles=[], everyone=True),
            ]
        )
        await rebuild.func(h.ctx, {})

        assert h.checked.count("https://render.com/careers") == 1

    async def test_gives_each_page_its_own_name_and_tagline(self, env: Any) -> None:
        h = harness()
        await rebuild.func(h.ctx, {})

        assert "Developer relations at Render." in h.html("shifra")
        assert "Alex Rivera" in h.html("alex")
        assert "Shifra Williams" not in h.html("alex")

    async def test_reports_why_a_row_renders_on_no_page(self, env: Any) -> None:
        h = harness(
            links=[
                *LINK_PAGES,
                raw_page("Orphan", "https://example.com/orphan", 20, profiles=[]),
                raw_page("No URL", "", 21),
                raw_page("FTP", "ftp://example.com", 23),
                raw_page("Script", "javascript:alert(1)", 22),
            ]
        )
        result = await rebuild.func(h.ctx, {})

        reasons = {row["title"]: row["reason"] for row in result["skipped"]}
        assert reasons["Hidden"] == "Visible is unchecked"
        assert reasons["Orphan"] == "no Profiles relation and Everyone is unchecked"
        assert reasons["No URL"] == "no URL"
        assert reasons["FTP"] == "URL is not a valid http, https, or mailto: link"
        assert reasons["Script"] == "URL is not a valid http, https, or mailto: link"

    async def test_reads_a_url_with_no_scheme_as_https(self, env: Any) -> None:
        """A Notion cell that holds a bare host renders. The run checks the https URL,
        because httpx refuses the cell as typed.
        """
        h = harness(links=[*LINK_PAGES, raw_page("Bare host", "render.com/careers", 22)])
        await rebuild.func(h.ctx, {})

        assert "render.com/careers" not in h.checked
        assert "https://render.com/careers" in h.checked
        assert "Bare host" in h.html()

    async def test_never_fetches_a_url_httpx_refuses(self, env: Any) -> None:
        """httpx refuses a URL with no usable scheme, so before this check one bad Notion
        row failed the whole run and the site kept serving the previous commit.
        """
        h = harness(links=[*LINK_PAGES, raw_page("Script", "javascript:alert(1)", 22)])
        await rebuild.func(h.ctx, {})

        assert "javascript:alert(1)" not in h.checked
        assert "Script" not in h.html()

    async def test_renders_a_mailto_row_without_checking_it(self, env: Any) -> None:
        address = "mailto:shifra@render.com"
        h = harness(links=[*LINK_PAGES, raw_page("Email me", address, 24)])
        result = await rebuild.func(h.ctx, {})

        assert address not in h.checked
        assert [row["title"] for row in result["skipped"]] == ["Hidden"]

        html = h.html("shifra")
        gmail = "https://mail.google.com/mail/?view=cm&amp;fs=1&amp;to=shifra@render.com"
        assert f'href="{address}" data-gmail="{gmail}"' in html
        assert '<span class="card__hint">Opens your email app</span>' in html

    async def test_refuses_to_run_when_the_default_slug_matches_nobody(self, env: Any) -> None:
        env(SITE_DEFAULT_SLUG="nobody")
        h = harness()
        with pytest.raises(ValueError, match="matches no Slug"):
            await rebuild.func(h.ctx, {})

    async def test_checks_a_shared_link_once(self, env: Any) -> None:
        h = harness()
        await rebuild.func(h.ctx, {})

        assert h.checked.count("https://discord.com/invite/x") == 1
        assert len(h.checked) == 3

    async def test_writes_only_the_site_to_key_value(self, env: Any) -> None:
        h = harness()
        await rebuild.func(h.ctx, {})

        assert h.stored.keys() == [SITE_KEY]
        assert not [task for task in h.tasks if task.startswith("scrape.")]

    async def test_references_assets_under_links(self, env: Any) -> None:
        h = harness()
        await rebuild.func(h.ctx, {})

        html = h.html("alex")
        assert 'href="/links/assets/render-logomark-black.svg"' in html
        assert "url('/links/assets/render-logo.svg')" in html
        assert "url('/links/assets/icons/github.svg')" in html
        assert "url('/links/assets/fonts/PPNeueMontreal-Variable.woff2')" in html
        assert not [m for m in ('"assets/', "'assets/", "(assets/", "'/assets/") if m in html]

    async def test_links_to_the_notion_url_untouched(self, env: Any) -> None:
        h = harness()
        await rebuild.func(h.ctx, {})
        html = h.html()
        assert 'href="https://render.com/startups"' in html
        assert 'href="https://discord.com/invite/x"' in html
        assert "utm_" not in html

    async def test_publishes_when_a_health_check_fails(self, env: Any) -> None:
        h = harness(statuses={"https://render.com/startups": 503})
        result = await rebuild.func(h.ctx, {})

        assert result["published"] is True
        assert 'href="https://render.com/startups"' in h.html()
        assert result["deadLinks"] == [
            "https://render.com/startups (no response or a server error)"
        ]

    async def test_reports_unreachable_links(self, env: Any) -> None:
        h = harness(statuses={"https://render.com/startups": 404})
        result = await rebuild.func(h.ctx, {})
        assert result["deadLinks"] == ["https://render.com/startups (404)"]

    async def test_does_not_call_a_link_dead_when_the_site_refuses_a_bot_get(
        self, env: Any
    ) -> None:
        h = harness(statuses={"https://example.com/alex": 403, "https://render.com/startups": 999})
        result = await rebuild.func(h.ctx, {})
        assert result["deadLinks"] == []

    async def test_publishes_and_logs_that_the_site_is_live(
        self, env: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        h = harness()
        with caplog.at_level(logging.INFO, logger="grouplink.rebuild"):
            result = await rebuild.func(h.ctx, {})

        assert result["published"] is True
        assert "grouplink is live with 3 links across 2 pages." in caplog.text

    async def test_never_calls_github_or_the_render_api(self, env: Any) -> None:
        h = harness()
        result = await rebuild.func(h.ctx, {})

        assert not [task for task in h.tasks if task.startswith(("github.", "render."))]
        assert not {"committed", "commitSha", "deployId", "changedPaths"} & result.keys()

    async def test_logs_dead_links_even_when_the_site_is_unchanged(
        self, env: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        first = harness(statuses={"https://render.com/startups": 404})
        await rebuild.func(first.ctx, {})

        second = harness(site=first.site(), statuses={"https://render.com/startups": 404})
        with caplog.at_level(logging.INFO, logger="grouplink.rebuild"):
            await rebuild.func(second.ctx, {})

        assert "unchanged" in caplog.text
        assert "https://render.com/startups (404)" in caplog.text

    async def test_checks_in_batches_instead_of_one_run_per_link(self, env: Any) -> None:
        links = [raw_page(f"Link {i}", f"https://example.com/{i}", i) for i in range(25)]
        h = harness(links=links)
        result = await rebuild.func(h.ctx, {})

        assert result["linkCount"] == 25
        assert len(h.checked) == 25
        assert h.peak_in_flight <= 10

    async def test_raises_when_the_default_slug_matches_no_profile(self, env: Any) -> None:
        env(SITE_DEFAULT_SLUG="nobody")
        h = harness()
        with pytest.raises(ValueError, match="matches no Slug"):
            await rebuild.func(h.ctx, {})

    async def test_writes_the_site_to_key_value_once_with_no_ttl(self, env: Any) -> None:
        h = harness()
        result = await rebuild.func(h.ctx, {})

        assert h.tasks.count("grouplink.publishSite") == 1
        assert h.stored.ttl(SITE_KEY) == -1
        snapshot = h.snapshot()
        assert snapshot.default_slug == "shifra"
        assert list(snapshot.pages) == ["shifra", "alex"]
        assert snapshot.pages["alex"].name == "Alex Rivera"
        assert [card.title for card in snapshot.pages["shifra"].cards] == ["Discord", "Startups"]
        assert result["published"] is True
        assert result["hash"] == snapshot.hash

    async def test_reports_nothing_published_when_the_pages_match(self, env: Any) -> None:
        first = harness()
        await rebuild.func(first.ctx, {})

        second = harness(site=first.site())
        result = await rebuild.func(second.ctx, {})

        assert result["published"] is False
        assert result["hash"] == first.snapshot().hash

    async def test_does_not_replace_a_newer_site(
        self, env: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        page = PageModel(name="Newer", tagline="", cards=[])
        later = datetime.now(UTC) + timedelta(hours=1)
        newer = build_snapshot({"shifra": page}, "shifra", later)
        h = harness(site=newer)
        with caplog.at_level(logging.INFO, logger="grouplink.rebuild"):
            result = await rebuild.func(h.ctx, {})

        assert result["published"] is False
        assert h.site() == newer
        assert "a newer rebuild is already live, so this run published nothing" in caplog.text

    async def test_dates_the_snapshot_from_the_start_of_the_notion_read(
        self, env: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Clock:
            time = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)

            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return cls.time

        h = harness()
        notion = h._notion

        def slow_notion(request: httpx.Request) -> httpx.Response:
            Clock.time += timedelta(minutes=1)
            return notion(request)

        monkeypatch.setattr("grouplink.rebuild.datetime", Clock)
        monkeypatch.setattr(h, "_notion", slow_notion)
        await rebuild.func(h.ctx, {})

        assert h.snapshot().built_at == "2026-12-01T10:00:00Z"

    async def test_overwrites_a_site_value_it_cannot_read(self, env: Any) -> None:
        h = harness(site="not json")
        result = await rebuild.func(h.ctx, {})

        assert h.snapshot().default_slug == "shifra"
        assert result["published"] is True

    async def test_skips_and_reports_a_profile_with_a_reserved_slug(self, env: Any) -> None:
        h = harness(
            profiles=[
                *PROFILE_PAGES,
                raw_profile("profile-assets", "Assets", "assets", "Not a person."),
            ]
        )
        result = await rebuild.func(h.ctx, {})

        assert "assets" not in h.snapshot().pages
        assert {
            "title": "Assets",
            "url": "",
            "reason": 'Slug "assets" is reserved for the web service',
        } in result["skipped"]

    async def test_warns_and_drops_the_links_over_the_limit(
        self, env: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        env(LINKS_LIMIT="2")
        h = harness(links=[raw_page(f"Link {i}", f"https://example.com/{i}", i) for i in range(3)])
        result = await rebuild.func(h.ctx, {})

        assert result["linkCount"] == 2
        assert [card.title for card in h.snapshot().pages["shifra"].cards] == ["Link 0", "Link 1"]
        assert (
            "the links database has more than 2 rows, so the rest are not on the site"
            in caplog.text
        )

    async def test_warns_and_drops_the_profiles_over_the_limit(
        self, env: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        env(LINKS_LIMIT="2")
        h = harness(
            links=LINK_PAGES[:2],
            profiles=[*PROFILE_PAGES, raw_profile("profile-sam", "Sam", "sam", "Third.")],
        )
        await rebuild.func(h.ctx, {})

        assert list(h.snapshot().pages) == ["shifra", "alex"]
        assert (
            "the profiles database has more than 2 rows, so the rest are not on the site"
            in caplog.text
        )

    async def test_does_not_warn_when_the_rows_equal_the_limit(
        self, env: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        env(LINKS_LIMIT="2")
        h = harness(links=LINK_PAGES[:2])
        result = await rebuild.func(h.ctx, {})

        assert result["linkCount"] == 2
        assert "has more than" not in caplog.text

    async def test_writes_nothing_on_a_dry_run(self, env: Any) -> None:
        env(DRY_RUN="true")
        h = harness()
        result = await rebuild.func(h.ctx, {})

        assert result["dryRun"] is True
        assert result["linkCount"] == 3
        assert h.site() is None
        assert result["published"] is False


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The text of each alert the run posts."""
    posted: list[str] = []

    async def record(text: str) -> None:
        posted.append(text)

    monkeypatch.setattr("grouplink.rebuild.post_alert", record)
    return posted


#: One dead link, one row with a problem, and one row hidden on purpose.
PROBLEM_LINKS = [*LINK_PAGES, raw_page("Orphan", "https://example.com/orphan", 20, profiles=[])]
PROBLEM_STATUSES = {"https://render.com/startups": 404}


class TestRebuildAlerts:
    async def test_posts_one_message_with_the_dead_links_and_skipped_rows(
        self, env: Any, alerts: list[str]
    ) -> None:
        h = harness(links=PROBLEM_LINKS, statuses=PROBLEM_STATUSES)
        await rebuild.func(h.ctx, {})

        assert alerts == [
            "grouplink.rebuild found problems.\n"
            "Dead link: https://render.com/startups (404)\n"
            "Skipped row: Orphan: no Profiles relation and Everyone is unchecked"
        ]

    async def test_posts_the_problems_again_when_the_site_is_unchanged(
        self, env: Any, alerts: list[str]
    ) -> None:
        first = harness(statuses=PROBLEM_STATUSES)
        await rebuild.func(first.ctx, {})
        second = harness(site=first.site(), statuses=PROBLEM_STATUSES)
        await rebuild.func(second.ctx, {})

        assert len(alerts) == 2
        assert alerts[0] == alerts[1]

    async def test_posts_nothing_when_there_are_no_problems(
        self, env: Any, alerts: list[str]
    ) -> None:
        # LINK_PAGES has one hidden row, which is not a problem.
        h = harness()
        result = await rebuild.func(h.ctx, {})

        assert [row["title"] for row in result["skipped"]] == ["Hidden"]
        assert alerts == []

    @pytest.mark.parametrize(
        ("title", "url"),
        [("Draft", ""), ("Draft", "ftp://example.com"), ("", "https://example.com/draft")],
    )
    async def test_posts_nothing_for_a_hidden_row_that_is_not_complete(
        self, env: Any, alerts: list[str], title: str, url: str
    ) -> None:
        h = harness(links=[raw_page(title, url, 1, visible=False)])
        result = await rebuild.func(h.ctx, {})

        assert [row["reason"] for row in result["skipped"]] == [HIDDEN_REASON]
        assert alerts == []

    async def test_posts_nothing_on_a_dry_run(self, env: Any, alerts: list[str]) -> None:
        h = harness(links=PROBLEM_LINKS, statuses=PROBLEM_STATUSES)
        await rebuild.func(h.ctx, {"dryRun": True})

        assert alerts == []

    async def test_posts_nothing_when_a_newer_site_is_live(
        self, env: Any, alerts: list[str]
    ) -> None:
        page = PageModel(name="Newer", tagline="", cards=[])
        later = datetime.now(UTC) + timedelta(hours=1)
        newer = build_snapshot({"shifra": page}, "shifra", later)
        h = harness(site=newer, links=PROBLEM_LINKS, statuses=PROBLEM_STATUSES)
        await rebuild.func(h.ctx, {})

        assert alerts == []

    async def test_posts_the_error_and_raises_it_again(self, env: Any, alerts: list[str]) -> None:
        env(SITE_DEFAULT_SLUG="nobody")
        with pytest.raises(ValueError, match="matches no Slug"):
            await rebuild.func(harness().ctx, {})

        assert len(alerts) == 1
        assert alerts[0].startswith(
            "An attempt of grouplink.rebuild failed. Render tries a failed run up to 3 more times."
            "\nValueError: SITE_DEFAULT_SLUG"
        )

    async def test_posts_nothing_when_a_dry_run_raises(self, env: Any, alerts: list[str]) -> None:
        env(SITE_DEFAULT_SLUG="nobody", DRY_RUN="true")
        with pytest.raises(ValueError, match="matches no Slug"):
            await rebuild.func(harness().ctx, {})

        assert alerts == []

    async def test_posts_the_error_when_the_config_does_not_load(
        self, env: Any, alerts: list[str]
    ) -> None:
        env(SITE_DEFAULT_SLUG="", DRY_RUN="true")
        with pytest.raises(ValueError, match="set SITE_DEFAULT_SLUG"):
            await rebuild.func(harness().ctx, {})

        assert len(alerts) == 1
        assert "set SITE_DEFAULT_SLUG" in alerts[0]
