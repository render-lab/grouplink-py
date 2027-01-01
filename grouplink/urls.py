"""URL parsing and the checks on which URLs the site accepts.

`ada-url` parses http(s) URLs by the WHATWG URL standard, which browsers follow. The
result has a trailing slash on a bare origin, a lowercase host, no default port, and
percent-encoded characters.

`parse_http_url` returns None for `mailto:`. The callers that allow it test it with
`is_mailto_url` first.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, quote, unquote

from ada_url import URL

# Stripped from both ends of a value; removed everywhere inside.
_C0_AND_SPACE = "".join(chr(c) for c in range(0x21))
_TAB_AND_NEWLINE = str.maketrans("", "", "\t\n\r")

_MAILTO = "mailto:"


def _clean(value: str) -> str:
    """The characters the JS URL constructor drops before it parses anything."""
    return value.strip(_C0_AND_SPACE).translate(_TAB_AND_NEWLINE)


def is_http_url(value: str) -> bool:
    """True only for an http:// or https:// URL."""
    return _clean(value).lower().startswith(("http://", "https://"))


def is_mailto_url(value: str) -> bool:
    """True for a mailto: URL with at least one recipient."""
    cleaned = _clean(value)
    return cleaned.lower().startswith(_MAILTO) and len(cleaned) > len(_MAILTO)


# A scheme and the two slashes that follow it. The test is `://`, not the scheme
# grammar of RFC 3986, because `render.com` in `render.com:8080/x` also matches that
# grammar. The `normalize-url` package and a browser address bar make the same test.
_SCHEME_PREFIX = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.\-]*)://")


def normalize_url(value: str) -> str:
    """The URL a card points at, from whatever the Notion cell holds.

    A cell with no scheme gets `https://`. An `http://` cell becomes `https://`. A
    `mailto:` cell keeps its scheme. Any other scheme stays as it is, so
    `links.is_renderable_url` still rejects it.

    A cell that is not a host gets no scheme. `javascript:alert(1)` would become
    `https://javascript:alert(1)`, which `is_http_url` accepts and httpx cannot use.
    The cell is returned unchanged instead, and the row is skipped.
    """
    cleaned = _clean(value)
    if not cleaned:
        return ""

    if cleaned.lower().startswith(_MAILTO):
        return normalize_mailto(cleaned)

    match = _SCHEME_PREFIX.match(cleaned)
    if match is not None:
        scheme = match.group(1).lower()
        rest = cleaned[match.end() :]
        return f"https://{rest}" if scheme == "http" else f"{scheme}://{rest}"

    candidate = f"https://{cleaned}"
    return candidate if parse_http_url(candidate) is not None else cleaned


def normalize_mailto(value: str) -> str:
    """A mailto: URL with its scheme lowercased, the way the JS constructor writes it."""
    cleaned = _clean(value)
    return _MAILTO + cleaned[len(_MAILTO) :]


_GMAIL_COMPOSE = "https://mail.google.com/mail/?view=cm&fs=1"

# The mailto: headers that Gmail's compose page accepts, and the parameter for each.
_GMAIL_PARAMS = {"subject": "su", "body": "body", "cc": "cc", "bcc": "bcc"}


def gmail_compose_url(mailto: str) -> str:
    """The Gmail web compose URL for a mailto: URL.

    The recipients and any `to` headers go in `to`. The subject, body, cc, and bcc
    headers go in their Gmail parameters, and other headers are dropped. Each value
    is decoded and encoded again, so a raw space, `#`, `&`, or `+` from the Notion
    cell cannot change how Gmail reads the query string.
    """
    recipients, _, query = normalize_mailto(mailto)[len(_MAILTO) :].partition("?")
    # `parse_qsl` reads `+` as a space, but in a mailto: URL it is a plus sign.
    headers = [(name.lower(), value) for name, value in parse_qsl(query.replace("+", "%2B"))]

    to = [unquote(recipients), *(value for name, value in headers if name == "to")]
    params = [("to", ",".join(filter(None, to)))]
    params += [(_GMAIL_PARAMS[name], value) for name, value in headers if name in _GMAIL_PARAMS]

    return _GMAIL_COMPOSE + "".join(
        f"&{name}={quote(value, safe='@,')}" for name, value in params if value
    )


def parse_http_url(value: str) -> str | None:
    """The normalized href of an http or https URL, or None for any other value."""
    try:
        url = URL(value)
    except ValueError:
        return None
    return url.href if url.protocol in ("http:", "https:") else None
