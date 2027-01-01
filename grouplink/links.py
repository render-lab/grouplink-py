"""Notion rows in, page model out. Pure functions — no network, no ctx."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from render_lab_tasks_notion.types import PageDTO, PropertyValue

from grouplink.icons import DEFAULT_ICON, IconName, is_icon_name
from grouplink.page import MISC_SLUG, LinkCard, PageModel, section_slug, tab_slug
from grouplink.urls import is_http_url, is_mailto_url, normalize_url, parse_http_url


@dataclass(frozen=True)
class LinkRow:
    title: str
    url: str
    visible: bool
    #: Renders on every profile's page, whatever `profile_ids` holds.
    everyone: bool
    #: Notion page ids of the Profiles rows this link belongs to.
    profile_ids: list[str]
    #: Which file under grouplink/assets/link-icons the card draws.
    icon: IconName
    #: The `Order` cell. None when the cell is empty or holds no number.
    order: float | None
    #: The `Section` cell: the title of the tab the link shows in. May be empty.
    section: str = ""


class CardSource(Protocol):
    """The fields a card needs from a row, so the seed links fit too."""

    @property
    def title(self) -> str: ...

    @property
    def url(self) -> str: ...

    @property
    def icon(self) -> IconName: ...

    @property
    def section(self) -> str: ...


@dataclass(frozen=True)
class ProfileRow:
    """One row of the Profiles database. `id` is what a link's relation points at."""

    id: str
    name: str
    slug: str
    tagline: str


@dataclass(frozen=True)
class ProfilePage:
    """A profile and the links that relate to it, in `page_order`."""

    profile: ProfileRow
    rows: list[LinkRow]


@dataclass(frozen=True)
class SkippedRow:
    """A link row read from Notion that renders on no page, and the check it failed."""

    title: str
    url: str
    reason: str


def _read_string(value: PropertyValue | None) -> str:
    return value.strip() if isinstance(value, str) else ""


def _read_icon_option(value: PropertyValue | None) -> str:
    """Notion flattens a select property to the option name, or None when empty."""
    return _read_string(value).lower()


def to_icon_name(value: PropertyValue | None) -> IconName:
    """The icon a link row draws, whatever its Icon cell holds."""
    name = _read_icon_option(value)
    return name if is_icon_name(name) else DEFAULT_ICON


def _read_order(value: PropertyValue | None) -> float | None:
    """A Notion number arrives as int or float. bool is a subclass of int, so skip it."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value


def _profile_ids(value: PropertyValue | None) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def read_link_row(page: PageDTO) -> LinkRow:
    """The link columns of one Notion page.

    Both the row builder and the skip report read rows through here, so the two cannot
    disagree about what a column means.

    Notion's queryDatabase hoists the title column to `page["title"]` and leaves every
    column in `page["properties"]`. `page["url"]` is the Notion page itself, not the
    link — the link lives in the `URL` property.
    """
    props = page["properties"]
    return LinkRow(
        title=_read_string(page["title"]) or _read_string(props.get("Title")),
        url=normalize_url(_read_string(props.get("URL"))),
        visible=props.get("Visible") is True,
        everyone=props.get("Everyone") is True,
        profile_ids=_profile_ids(props.get("Profiles")),
        icon=to_icon_name(props.get("Icon")),
        order=_read_order(props.get("Order")),
        section=_read_string(props.get("Section")),
    )


#: The links query sort. Rows with the same `Order` go oldest first.
LINK_SORTS: list[dict[str, str]] = [
    {"property": "Order", "direction": "ascending"},
    {"timestamp": "created_time", "direction": "ascending"},
]


def section_ranks(options: list[str]) -> dict[str, int]:
    """The position of each section slug, from the `Section` options in Notion order.

    Options with the same slug share the rank of the first one.
    """
    slugs = (section_slug(option) for option in options)
    return {slug: rank for rank, slug in enumerate(dict.fromkeys(s for s in slugs if s))}


def page_order(rows: list[LinkRow], ranks: Mapping[str, int]) -> list[LinkRow]:
    """One page's rows, tab by tab, and in `Order` in each tab.

    A section that `ranks` does not have goes after the others. This happens when an
    option is added between the schema read and the query. A row with no section
    goes in the Misc tab, as `sections` puts it, and Misc goes last unless `ranks`
    has it. A row with no `Order` goes last in its tab, because the Notion API does
    not say where a sort puts empty numbers. Rows that tie keep their input order.
    """

    def key(row: LinkRow) -> tuple[int, bool, float]:
        slug = tab_slug(row.section)
        if slug in ranks:
            rank = ranks[slug]
        elif slug == MISC_SLUG:
            rank = len(ranks) + 1
        else:
            rank = len(ranks)
        return (rank, row.order is None, row.order or 0)

    return sorted(rows, key=key)


def is_renderable_url(url: str) -> bool:
    """Whether a card may point at this URL.

    An http(s) link is health-checked; a mailto: link is not, and
    still renders. A row with any other URL is skipped.

    The http branch also parses the URL, so a host with a space in it fails here.
    httpx refuses some hosts that pass the parse, such as `☃.net`. Those links fail
    the health check and still render.
    """
    return (is_http_url(url) and parse_http_url(url) is not None) or is_mailto_url(url)


def to_link_rows(pages: list[PageDTO]) -> list[LinkRow]:
    """Every row with a title and a URL the site can link to, in Notion's order."""
    rows = [read_link_row(page) for page in pages]
    return [row for row in rows if is_renderable_url(row.url) and row.title]


#: The skip reason for a row that someone hid on purpose.
HIDDEN_REASON = "Visible is unchecked"


def _skip_reason(row: LinkRow, known_ids: frozenset[str]) -> str:
    """Why this row renders nowhere, or "" when it renders. A hidden row gets only
    HIDDEN_REASON, whatever its other cells hold.
    """
    if not row.visible:
        return HIDDEN_REASON
    if not row.url:
        return "no URL"
    if not is_renderable_url(row.url):
        return "URL is not a valid http, https, or mailto: link"
    if not row.title:
        return "no Title"
    if row.everyone or any(profile_id in known_ids for profile_id in row.profile_ids):
        return ""
    if not row.profile_ids:
        return "no Profiles relation and Everyone is unchecked"
    return "its Profiles relation points at no row in the Profiles database"


def skipped_rows(pages: list[PageDTO], profiles: list[ProfileRow]) -> list[SkippedRow]:
    """Why a row you can see in Notion is missing from the site.

    Reads every page, so it can name the rows `to_link_rows` drops as well as the ones
    no page claims.
    """
    known_ids = frozenset(profile.id for profile in profiles)
    skipped: list[SkippedRow] = []

    for page in pages:
        row = read_link_row(page)
        reason = _skip_reason(row, known_ids)
        if reason:
            skipped.append(SkippedRow(row.title or row.url or page["id"], row.url, reason))

    return skipped


def unknown_icons(pages: list[PageDTO]) -> list[str]:
    """Icon options Notion holds that no file matches.

    Those rows render the default, so the value is otherwise invisible. Reads every
    row, including hidden ones, because an option with no file is a Notion mistake
    either way. Distinct, first-seen order.
    """
    raw = (_read_icon_option(page["properties"].get("Icon")) for page in pages)
    return list(dict.fromkeys(name for name in raw if name and not is_icon_name(name)))


def to_profile_rows(pages: list[PageDTO]) -> list[ProfileRow]:
    """Profile rows.

    A row without a name or a slug is skipped, because neither the page heading nor
    its path can be built without both.
    """
    rows: list[ProfileRow] = []

    for page in pages:
        props = page["properties"]
        name = _read_string(page["title"]) or _read_string(props.get("Name"))
        slug = _read_string(props.get("Slug")).lower()
        if not name or not slug:
            continue

        rows.append(
            ProfileRow(
                id=page["id"], name=name, slug=slug, tagline=_read_string(props.get("Tagline"))
            )
        )

    return rows


#: First path segments the web service routes itself, so no profile can use them.
RESERVED_SLUGS = frozenset({"assets", "healthz", "links", "tasks", "webhooks"})


def _slug_problem(slug: str) -> str:
    """Why the web service cannot serve this slug, or "" when it can."""
    if slug in RESERVED_SLUGS:
        return "is reserved for the web service"
    if "/" in slug:
        return 'contains "/"'
    return ""


def split_profiles(profiles: list[ProfileRow]) -> tuple[list[ProfileRow], list[SkippedRow]]:
    """The profiles that get a page, and a skipped row for each other profile. The
    first profile with a slug gets it.
    """
    servable: list[ProfileRow] = []
    skipped: list[SkippedRow] = []
    taken: set[str] = set()
    for profile in profiles:
        problem = _slug_problem(profile.slug)
        if not problem and profile.slug in taken:
            problem = "is already used by another profile"
        if problem:
            skipped.append(SkippedRow(profile.name, "", f'Slug "{profile.slug}" {problem}'))
        else:
            taken.add(profile.slug)
            servable.append(profile)
    return servable, skipped


def group_by_profile(
    rows: list[LinkRow], profiles: list[ProfileRow], ranks: Mapping[str, int]
) -> list[ProfilePage]:
    """One bundle per profile.

    A link related to two profiles appears in both, and one with `everyone` set appears
    on every page. The two are a union, so a row with both set is redundant rather
    than contradictory. Each page's rows are in `page_order`.
    """
    return [
        ProfilePage(
            profile=profile,
            rows=page_order(
                [row for row in rows if row.everyone or profile.id in row.profile_ids], ranks
            ),
        )
        for profile in profiles
    ]


def unique_urls(rows: list[LinkRow]) -> list[str]:
    """Distinct URLs, first-seen order. A link on three pages is fetched once."""
    return list(dict.fromkeys(row.url for row in rows))


def fetchable_urls(urls: list[str]) -> list[str]:
    """The URLs worth health-checking. A mailto: link has no page."""
    return [url for url in urls if is_http_url(url)]


def assert_visible_column(pages: list[PageDTO]) -> None:
    """Raise unless each row has a `Visible` checkbox.

    A renamed or removed column must stop the run, so the last good page stays live.
    """
    if not all(isinstance(page["properties"].get("Visible"), bool) for page in pages):
        raise ValueError("The links database has a row with no Visible checkbox")


def assert_default_slug(profiles: list[ProfileRow], default_slug: str) -> None:
    """Raise unless one of the profiles carries the default slug.

    A slug that matches no profile would publish a site with no root page, so every
    caller that renders pages checks it before it renders anything.
    """
    problem = _slug_problem(default_slug)
    if problem:
        raise ValueError(f'SITE_DEFAULT_SLUG "{default_slug}" {problem}')
    if not any(profile.slug == default_slug for profile in profiles):
        raise ValueError(
            f'SITE_DEFAULT_SLUG is "{default_slug}", which matches no Slug in the Profiles database'
        )


def visible_rows(rows: list[LinkRow]) -> list[LinkRow]:
    """The visible rows, in input order. Cards render in this order."""
    return [row for row in rows if row.visible]


def to_card(row: CardSource) -> LinkCard:
    """One card, from the Notion row.

    Takes the row's fields rather than a LinkRow, so the seed links in scripts/ fit
    too.
    """
    return LinkCard(title=row.title, url=row.url, icon=row.icon, section=row.section)


def to_page_model(page: ProfilePage) -> PageModel:
    """The page model the web service renders for one profile."""
    return PageModel(
        name=page.profile.name,
        tagline=page.profile.tagline,
        cards=[to_card(row) for row in page.rows],
    )
