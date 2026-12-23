"""Read a web page as {markdown, metadata, html}: straight from the site, or through Firecrawl.

Why this exists (2026-12-09). Every page list-maker read went through Firecrawl, a paid
scraper whose monthly credits Kevin's other tools share. When those ran out (Dec 5-6,
8,000 credits; it refills on the 19th) every Firecrawl call answered 402, and four jobs
went red at once: TAL's songs, SOP's songs, the weekly intake and its eval. The intake
also recorded each refused post as a dead link, so a week of posts was skipped for good.
The sites themselves were fine: This American Life, Switched On Pop and Anthropic all
serve their pages as plain HTML to an ordinary request.

So there are two readers and one rule for picking:

- `prefer="direct"` for the fixed sites whose pages we parse (TAL, SOP, Anthropic's
  indexes): read the site, and ask Firecrawl only when the site won't answer. Costs no
  credits, and the parsers were checked against both readers' output on real pages.
- `prefer="firecrawl"` for arbitrary posts (the intake, save_item, the eval): Firecrawl
  first, since it renders JavaScript-built pages and strips site chrome better than a
  plain fetch; the site itself when Firecrawl can't (out of credits, rate-limited, down,
  or no key on this machine).

`PageGone` means the page itself answered 404/410: a dead link, the one verdict a reader
failing must never be mistaken for. Anything else that stops both readers raises
`PageUnreadable`, which callers treat as "try again next run".
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup
from markdownify import markdownify

FIRECRAWL_SCRAPE_URL = "https://api.firecrawl.dev/v1/scrape"
# A real browser's UA: several sites answer a bare python UA with a bot wall.
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
GONE_STATUSES = (404, 410)
# Seconds to wait before asking Firecrawl again after a 429. Its limit is shared by whatever
# runs at once (on Mondays the intake and its eval start in the same minute). Short on purpose:
# the eval reads 75 pages in a row inside a 25-minute step.
RATE_LIMIT_WAITS = (5, 10)
# Firecrawl's metadata names for the meta tags downstream code reads, so a page read
# straight from the site carries the same keys (pick_title, parse_publish_date, upsert_post).
_FIRECRAWL_ALIASES = {
    "og:title": "ogTitle",
    "og:description": "ogDescription",
    "og:site_name": "ogSiteName",
    "article:published_time": "publishedTime",
}
# Tags that are never the page's content. Firecrawl's onlyMainContent drops the same.
_CHROME_TAGS = ("script", "style", "noscript", "template", "svg", "nav", "header",
                "footer", "form", "iframe", "button")


class PageGone(Exception):
    """The page itself answered 404/410."""


class PageUnreadable(Exception):
    """Neither reader could get the page (our side or the site's, but not a dead link)."""


@dataclass
class Page:
    url: str
    markdown: str
    metadata: dict = field(default_factory=dict)
    html: str = ""
    via: str = "direct"  # direct | firecrawl


def html_to_page(html: str, url: str, *, status: int = 200) -> Page:
    """The page's main content as markdown, with absolute links, plus its meta tags."""
    soup = BeautifulSoup(html, "html.parser")
    meta: dict = {}
    for tag in soup.find_all("meta"):
        key = tag.get("property") or tag.get("name")
        if key and tag.get("content") is not None:
            meta.setdefault(key, tag["content"])
    if soup.title and soup.title.string:
        meta.setdefault("title", soup.title.get_text(strip=True))
    for raw, alias in _FIRECRAWL_ALIASES.items():
        if raw in meta:
            meta.setdefault(alias, meta[raw])
    meta["sourceURL"] = url
    meta["statusCode"] = status

    for tag_name, attr in (("a", "href"), ("img", "src")):
        for el in soup.find_all(tag_name):
            if el.get(attr):
                el[attr] = urljoin(url, el[attr])
    for el in soup(_CHROME_TAGS):
        if el.decomposed:
            continue  # inside something already dropped
        if el.name in ("header", "footer") and el.find_parent(["main", "article"]):
            continue  # a post's own header (its title and date) is content
        el.decompose()
    root = soup.find("main") or soup.find("article") or soup.body or soup
    markdown = markdownify(str(root), heading_style="ATX", bullets="-")
    markdown = re.sub(r"\n{3,}", "\n\n", markdown).strip()
    return Page(url=url, markdown=markdown, metadata=meta, html=html, via="direct")


def read_direct(url: str, *, timeout: float = 30.0) -> Page:
    try:
        resp = httpx.get(url, headers={"User-Agent": BROWSER_UA, "Accept": "text/html,*/*"},
                         follow_redirects=True, timeout=timeout)
    except httpx.HTTPError as exc:
        raise PageUnreadable(f"direct: {type(exc).__name__}: {exc}") from exc
    if resp.status_code in GONE_STATUSES:
        raise PageGone(f"HTTP {resp.status_code} from {url}")
    if resp.status_code >= 400:
        raise PageUnreadable(f"direct: HTTP {resp.status_code} from {url}")
    ctype = resp.headers.get("content-type", "")
    if "html" not in ctype:
        raise PageUnreadable(f"direct: not an HTML page ({ctype or 'no content-type'})")
    return html_to_page(resp.text, str(resp.url), status=resp.status_code)


def read_firecrawl(url: str, api_key: Optional[str], *, timeout: float = 60.0,
                   want_html: bool = False) -> Page:
    if not api_key:
        raise PageUnreadable("firecrawl: no FIRECRAWL_API_KEY")
    formats = ["markdown", "rawHtml"] if want_html else ["markdown"]
    try:
        for wait in (*RATE_LIMIT_WAITS, None):
            resp = httpx.post(
                FIRECRAWL_SCRAPE_URL,
                json={"url": url, "formats": formats, "onlyMainContent": True},
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=timeout,
            )
            if resp.status_code != 429 or wait is None:
                break
            time.sleep(wait)
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        # 402 = the account is out of credits, 429 = still rate-limited after the waits:
        # Firecrawl's state, never the page's.
        raise PageUnreadable(f"firecrawl: HTTP {exc.response.status_code}") from exc
    except httpx.HTTPError as exc:
        raise PageUnreadable(f"firecrawl: {type(exc).__name__}: {exc}") from exc
    data = resp.json().get("data") or {}
    meta = data.get("metadata") or {}
    if meta.get("statusCode") in GONE_STATUSES:
        raise PageGone(f"HTTP {meta['statusCode']} from {url} (via Firecrawl)")
    return Page(url=url, markdown=data.get("markdown") or "", metadata=meta,
                html=data.get("rawHtml") or "", via="firecrawl")


def read_page(url: str, firecrawl_key: Optional[str] = None, *, prefer: str = "direct",
              timeout: float = 60.0, want_html: bool = False) -> Page:
    """The page, by the preferred reader and then the other. See the module docstring.

    A 404/410 from the first reader is final (the page is gone; asking again elsewhere
    would only spend a credit to hear the same thing).
    """
    if prefer not in ("direct", "firecrawl"):
        raise ValueError(f"prefer must be 'direct' or 'firecrawl', not {prefer!r}")
    readers = [("direct", lambda: read_direct(url, timeout=min(timeout, 30.0))),
               ("firecrawl", lambda: read_firecrawl(url, firecrawl_key, timeout=timeout,
                                                    want_html=want_html))]
    if prefer == "firecrawl":
        readers.reverse()
    errors = []
    for _name, read in readers:
        try:
            return read()
        except PageUnreadable as exc:
            errors.append(str(exc))
    raise PageUnreadable(f"{url}: " + "; ".join(errors))
