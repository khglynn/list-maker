"""Intake sources: turn a publisher's feed or index page into Candidates.

Two publishers, two shapes. OpenAI has an official RSS feed (verified 2026-09-01,
~1,100 items, ~4 posts a day). Anthropic has no feed at all — `/news` and
`/engineering` are HTML indexes, read straight from the site (pipeline/web_page.py)
and parsed here from their HTML. Parsing is deliberately separate from fetching so the parsers are tested on
frozen fixtures (tests/fixtures/intake/) and a layout change on a publisher's site
fails a test, not a Monday run.

Everything here is deterministic. The model only sees what survives these parsers
and the pre-checks in judge.py — "scripts own schema-stable inputs; the LLM earns
its keep at irreducible ambiguity" (docs/principles.md).
"""

from __future__ import annotations

import email.utils
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional

from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from pipeline.web_page import read_page

OPENAI_RSS_URL = "https://openai.com/news/rss.xml"
ANTHROPIC_INDEXES = {
    # slug -> index page. Both are one scrape each per weekly run. /news lists the
    # ten newest posts plus a featured block; /engineering is the practitioner
    # blog Kevin actually saves from (the Claude Code auto-mode post lived there).
    "anthropic-news": "https://www.anthropic.com/news",
    "anthropic-engineering": "https://www.anthropic.com/engineering",
}
USER_AGENT = "list-maker/intake (+https://github.com/khglynn/list-maker)"


@dataclass
class Candidate:
    """One post a source surfaced. `discovered_via` is the provenance that travels
    with the row into intake_candidates (feed item / index page / episode ids)."""

    source: str  # openai-rss | anthropic-news | anthropic-engineering | podcast-cited
    title: str
    url: str
    published_on: Optional[date]
    category: list[str] = field(default_factory=list)
    blurb: str = ""
    discovered_via: dict = field(default_factory=dict)


# ── OpenAI: RSS ──────────────────────────────────────────────────────────────

def parse_openai_rss(xml_text: str | bytes, since: Optional[date] = None) -> list[Candidate]:
    """Items published on/after `since` (all items when None), newest first.

    A feed item with no parseable pubDate is kept with published_on=None rather than
    dropped — an honest gap the judge can see; silently losing a post is the failure
    mode this whole arc exists to remove.
    """
    root = ET.fromstring(xml_text)
    out: list[Candidate] = []
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        title = (item.findtext("title") or "").strip()
        if not link or not title:
            continue
        published = _parse_rfc2822_date(item.findtext("pubDate"))
        if since is not None and published is not None and published < since:
            continue
        out.append(Candidate(
            source="openai-rss",
            title=title,
            url=link,
            published_on=published,
            category=[c.text.strip() for c in item.findall("category") if c.text],
            blurb=_strip_tags(item.findtext("description") or "")[:500],
            discovered_via={"feed": OPENAI_RSS_URL, "guid": (item.findtext("guid") or "").strip()},
        ))
    out.sort(key=lambda c: c.published_on or date.min, reverse=True)
    return out


def fetch_openai_rss(since: Optional[date] = None, timeout: float = 30.0) -> list[Candidate]:
    resp = httpx.get(OPENAI_RSS_URL, headers={"User-Agent": USER_AGENT}, timeout=timeout, follow_redirects=True)
    resp.raise_for_status()
    return parse_openai_rss(resp.content, since)


# ── Anthropic: HTML index → Candidates ───────────────────────────────────────

# Read from the page's own HTML since 2026-12-09. The parser before this one read
# Firecrawl's markdown of the page, where a card's date, category and title shared one
# link's text. Anthropic's redesign (by 2026-10-17) moved the date out of the link, and
# from then on the parser found 0 posts every week while the run said "0 since
# 2026-10-17", a quiet week to anyone reading it. The HTML has two stable facts:
#   - a post's title is a heading tied to its link: `<a><h3>Title</h3></a>` on /news,
#     `<h3><a>Title</a></h3>` on /engineering (anything else that links, like the
#     "Announcements" category label or the team pages, isn't a heading link);
#   - its date is a `<time>` in the same row.
# A row is the smallest element around a `<time>` that holds a heading link; a block
# holding more than one post (the featured grid) dates none of them.
_NOISE_PATHS = ("/press-kit", "/news$", "/engineering$", "/research$", "/careers", "/company",
                "/legal", "/rss", "/customers$", "/research/team/", "/science$")
_ANTHROPIC_HOST = "https://www.anthropic.com"
_ROW_DEPTH = 6  # how far up from a <time> a row can be; the real rows are 2-4
_NOT_A_CATEGORY = {"read more", "learn more"}  # a row's other links that aren't its label


class IndexShapeChanged(ValueError):
    """An index page yielded no posts at all: its layout moved under the parser."""


def _post_url(href: str) -> Optional[str]:
    url = urljoin(_ANTHROPIC_HOST + "/", href or "").split("#")[0].split("?")[0].rstrip("/")
    if not url.startswith(_ANTHROPIC_HOST + "/"):
        return None
    if any(re.search(p, url) for p in _NOISE_PATHS):
        return None
    return url


def _heading_links(node) -> list[tuple[str, object, object]]:
    """(url, anchor, heading) for every post link under `node` that is a heading link."""
    out = []
    for a in node.find_all("a", href=True):
        url = _post_url(a["href"])
        if not url:
            continue
        heading = a.find(["h1", "h2", "h3", "h4"]) or a.find_parent(["h1", "h2", "h3", "h4"])
        if heading is not None:
            out.append((url, a, heading))
    return out


def _parse_index_date(raw: str) -> Optional[date]:
    raw = " ".join(raw.split())
    for fmt in ("%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def parse_anthropic_index(html: str, source: str = "anthropic-news",
                          since: Optional[date] = None) -> list[Candidate]:
    """Posts on an Anthropic index page, newest first.

    A dated row is a post. An undated heading link is kept only when it is the page's
    first h1/h2 (the hero: /engineering's featured post has carried no date before);
    any other undated link is navigation or the featured grid, whose posts also
    appear in the dated list. Undated posts sort last and pass any `since` filter (a
    visible gap, not a silent drop; the same rule as the RSS parser).

    Raises IndexShapeChanged when the page yields no post at all: both indexes always
    list posts, so zero is the parser losing the layout, never a quiet week.
    """
    soup = BeautifulSoup(html, "html.parser")
    entries: dict[str, dict] = {}

    def entry(url: str) -> dict:
        return entries.setdefault(url, {"title": "", "date": None, "category": [], "blurb": "",
                                        "hero": False})

    for t in soup.find_all("time"):
        when = _parse_index_date(t.get_text(" ", strip=True))
        if when is None:
            continue
        row = t
        for _ in range(_ROW_DEPTH):
            row = row.parent
            if row is None:
                break
            links = _heading_links(row)
            if not links:
                continue
            if len({url for url, _a, _h in links}) == 1:
                url, anchor, heading = links[0]
                e = entry(url)
                e["title"] = e["title"] or heading.get_text(" ", strip=True)
                e["date"] = e["date"] or when
                blurb = anchor.find("p")
                if blurb and not e["blurb"]:
                    e["blurb"] = blurb.get_text(" ", strip=True)[:500]
                for a in row.find_all("a", href=True):
                    label = a.get_text(" ", strip=True)
                    if (a is not anchor and label and len(label) <= 40
                            and label.lower() not in _NOT_A_CATEGORY
                            and a.find(["h1", "h2", "h3", "h4"]) is None
                            and a.find_parent(["h1", "h2", "h3", "h4"]) is None
                            and label not in e["category"]):
                        e["category"].append(label)
            break  # the first block holding a post decides; a grid of several dates none

    for url, _a, heading in _heading_links(soup):
        if heading.name in ("h1", "h2"):
            e = entry(url)
            e["title"] = e["title"] or heading.get_text(" ", strip=True)
            e["hero"] = True
            break

    out = [
        Candidate(source=source, title=e["title"], url=url, published_on=e["date"],
                  category=e["category"], blurb=e["blurb"],
                  discovered_via={"index": ANTHROPIC_INDEXES.get(source, source),
                                  **({"hero": True} if e["hero"] else {})})
        for url, e in entries.items() if e["title"] and (e["date"] or e["hero"])
    ]
    if not out:
        raise IndexShapeChanged(f"{source}: no posts found on the index page; its layout "
                                "has likely changed under parse_anthropic_index")
    if since is not None:
        out = [c for c in out if c.published_on is None or c.published_on >= since]
    out.sort(key=lambda c: c.published_on or date.min, reverse=True)
    return out


def fetch_anthropic_index(source: str, firecrawl_api_key: Optional[str] = None,
                          since: Optional[date] = None, timeout: float = 90.0) -> list[Candidate]:
    """The index page's HTML (the site itself; Firecrawl's raw HTML only if the site
    won't answer), parsed."""
    page = read_page(ANTHROPIC_INDEXES[source], firecrawl_api_key, prefer="direct",
                     timeout=timeout, want_html=True)
    return parse_anthropic_index(page.html, source, since)


# ── helpers ──────────────────────────────────────────────────────────────────

def _parse_rfc2822_date(raw: Optional[str]) -> Optional[date]:
    if not raw:
        return None
    try:
        return email.utils.parsedate_to_datetime(raw.strip()).date()
    except (TypeError, ValueError):
        return None


def _strip_tags(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()
