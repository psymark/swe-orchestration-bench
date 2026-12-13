"""HTML and SVG built so that untrusted text can't become markup (DESIGN §5.0.2).

Every string is escaped unless it is `Safe`, and only `h()` makes `Safe` values: tag and
attribute names are constants checked against allowlists, and every attribute value and child
string is escaped. Text from records, transcripts and datasets therefore reaches the page only as
text. The page also carries a Content-Security-Policy that allows no script and no remote
loads, as a second line if an escape were ever missed. `audit()` checks a finished page; the
unit tests and `bench selftest` run it on reports built from hostile records.
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import quote, urlsplit

from bench.report.records import clean

CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; "
    "form-action 'none'"
)
TAGS = frozenset(
    "html head meta title style body header main nav section h1 h2 h3 p div span a "
    "table thead tbody tr th td details summary ul li code pre small strong em br caption "
    "svg g rect line path polyline circle text title".split()
)
VOID = frozenset({"meta", "br"})
ATTRS = frozenset(
    "charset name content http-equiv lang class href id colspan rowspan scope "
    "viewBox width height x y x1 y1 x2 y2 rx cx cy r d points text-anchor dominant-baseline "
    "transform role aria-label xmlns preserveAspectRatio title open".split()
)
_NAME = re.compile(r"[a-z][a-zA-Z0-9-]*")
_ANCHOR = re.compile(r"[a-z][a-z0-9-]{0,63}")
# Numeric attributes the charts build from many points: never truncated (a cut path would draw
# a broken chart). Every other attribute value is cut at 4,000 characters.
_LONG = frozenset({"points", "d"})
# The only <meta> elements a page may carry, all in <head>: (attribute names, the name's value).
_META = {
    ("charset",): None,
    ("content", "http-equiv"): ("http-equiv", "content-security-policy"),
    ("content", "name"): ("name", {"referrer", "viewport"}),
}


class Safe(str):
    """Markup this module built. Nothing else may construct one."""

    __slots__ = ()


def esc(value: object, limit: int = 2000) -> Safe:
    if isinstance(value, Safe):
        return value
    if value is None:
        return Safe("")
    return Safe(html.escape(clean(value, limit), quote=True))


def _children(items) -> list[Safe]:
    out: list[Safe] = []
    for c in items:
        if c is None or c is False:
            continue
        if isinstance(c, list | tuple):
            out.extend(_children(c))
        else:
            out.append(esc(c))
    return out


def h(tag: str, attrs: dict | None = None, *children) -> Safe:
    if tag not in TAGS:
        raise ValueError(f"tag {tag!r} is not allowed")
    parts = [f"<{tag}"]
    for name, value in (attrs or {}).items():
        if name not in ATTRS or not _NAME.fullmatch(name):
            raise ValueError(f"attribute {name!r} is not allowed")
        if value is None or value is False:
            continue
        if isinstance(value, float):
            value = f"{value:.2f}".rstrip("0").rstrip(".")
        parts.append(f' {name}="{esc(value, 1 << 24 if name in _LONG else 4000)}"')
    if tag in VOID:
        return Safe("".join(parts) + ">")
    return Safe("".join(parts) + ">" + "".join(_children(children)) + f"</{tag}>")


def join(*parts) -> Safe:
    return Safe("".join(_children(parts)))


def href(rel_path: str) -> str:
    """A link to a local file, from a path relative to the page. Every character that could
    start a scheme, a query or an escape is percent-encoded. A file name that isn't UTF-8 (Python
    holds its bytes as lone surrogates) is encoded byte for byte, so it still links."""
    return quote(rel_path, safe="/", errors="surrogateescape")


def anchor(ident: str) -> str:
    """A link to an element of the page itself. Only plain constant-like ids are accepted."""
    if not _ANCHOR.fullmatch(ident):
        raise ValueError(f"bad anchor {ident!r}")
    return "#" + ident


def document(title: str, style: str, body: Safe) -> str:
    head = h(
        "head",
        None,
        h("meta", {"charset": "utf-8"}),
        h("meta", {"http-equiv": "Content-Security-Policy", "content": CSP}),
        h("meta", {"name": "referrer", "content": "no-referrer"}),
        h("meta", {"name": "viewport", "content": "width=device-width, initial-scale=1"}),
        h("title", None, title),
        Safe(f"<style>{style}</style>"),
    )
    return "<!DOCTYPE html>\n" + h("html", {"lang": "en"}, head, body)


# ---- the auditor ------------------------------------------------------------------------------


class _Audit(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.problems: list[str] = []
        self.text: list[str] = []
        self.styles = 0
        self.csp = False
        self.in_head = False

    def _meta(self, attrs) -> None:
        if not self.in_head:
            self.problems.append("<meta> outside <head>")
            return
        d = dict(attrs)
        names = tuple(sorted(d))
        if names not in _META:
            self.problems.append(f"unexpected <meta> attributes {names!r}")
            return
        rule = _META[names]
        if rule is None:
            return
        key, allowed = rule
        value = (d.get(key) or "").lower()
        if value not in (allowed if isinstance(allowed, set) else {allowed}):
            self.problems.append(f"unexpected <meta {key}={value[:40]!r}>")

    def handle_starttag(self, tag, attrs):
        if tag not in {t.lower() for t in TAGS}:
            self.problems.append(f"unexpected element <{tag}>")
        if tag == "head":
            self.in_head = True
        if tag == "meta":
            self._meta(attrs)
        if tag == "style":
            self.styles += 1
        for name, value in attrs:
            if name.startswith("on") or name not in {a.lower() for a in ATTRS}:
                self.problems.append(f"unexpected attribute {name!r} on <{tag}>")
            if name == "href" and value is not None:
                parts = urlsplit(value)
                if parts.scheme or parts.netloc or value.startswith(("/", "\\")) or "\\" in value:
                    self.problems.append(f"non-relative link {value[:80]!r}")
            if name == "http-equiv" and (value or "").lower() == "content-security-policy":
                self.csp = dict(attrs).get("content") == CSP

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == "head":
            self.in_head = False

    def handle_data(self, data):
        self.text.append(data)

    def handle_comment(self, data):
        self.problems.append("unexpected comment")

    def handle_pi(self, data):
        self.problems.append("unexpected processing instruction")


def audit(page: str) -> tuple[list[str], str]:
    """(problems, the page's text content). A clean page has only the allowed elements and
    attributes, relative links, one style element, the CSP, the head's own <meta> elements (no
    refresh), and no script, handler or comment."""
    p = _Audit()
    p.feed(page)
    p.close()
    if p.styles != 1:
        p.problems.append(f"{p.styles} style elements")
    if not p.csp:
        p.problems.append("missing or changed Content-Security-Policy")
    return p.problems, "".join(p.text)
