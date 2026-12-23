"""pipeline/web_page.py: reading a page straight from the site, with Firecrawl as the
other reader, and the song parsers on what a direct read gives them.

Why (2026-12-09): Kevin's Firecrawl credits ran out and every page list-maker read went
402 at once (TAL and SOP songs, the intake, its eval). The sites themselves serve plain
HTML. The parser tests here run on real pages read directly that morning
(tests/fixtures/music/*.html, trimmed; each names its source in a comment), so a
layout change shows up in CI, not as a silent zero on a Monday.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest

from pipeline import web_page
from pipeline.scrapers.sop.scrape import parse_episode_list, parse_songs_discussed
from pipeline.scrapers.tal.parse import parse_episode
from pipeline.web_page import Page, PageGone, PageUnreadable, html_to_page, read_page

MUSIC = Path(__file__).parent / "fixtures" / "music"
TAL_URL = "https://www.thisamericanlife.org/746/this-is-just-some-songs"


# ── the song parsers on a direct read ────────────────────────────────────────

def test_tal_songs_parse_the_same_from_a_direct_read(tmp_path) -> None:
    """The same two songs the Firecrawl capture of this episode gives
    (tests/fixtures/music/tal-episode-with-songs.json), in both line formats."""
    page = html_to_page((MUSIC / "tal-episode-with-songs.html").read_text(), TAL_URL)
    saved = tmp_path / "1.json"
    saved.write_text(json.dumps({"db_id": 1, "url": page.url, "markdown": page.markdown,
                                 "metadata": page.metadata}))
    parsed = parse_episode(saved)
    assert parsed["title"] == "This Is Just Some Songs"
    assert parsed["publish_date"] == "2021-08-18"
    assert parsed["songs"] == [
        {"title": "Music is Easy", "artist": "Josephine Network"},
        {"title": "I Talk in Tunes", "artist": "Chandler Travis"},
    ]


def test_a_tal_page_that_is_gone_parses_as_a_404(tmp_path) -> None:
    saved = tmp_path / "2.json"
    saved.write_text(json.dumps({"db_id": 2, "url": TAL_URL, "success": True, "gone": True,
                                 "markdown": "", "metadata": {}}))
    assert parse_episode(saved)["is_404"] is True


def test_sop_episode_list_parses_from_a_direct_read() -> None:
    page = html_to_page((MUSIC / "sop-episode-list-direct.html").read_text(),
                        "https://switchedonpop.com/episodes")
    episodes = parse_episode_list(page.markdown)
    assert len(episodes) == 20  # the list page always shows the newest twenty
    assert episodes[0] == {
        "title": "GTA VI is the biggest story in pop music",
        "url": "https://switchedonpop.com/episodes/grand-theft-auto-vi-gta-6-justice-flower-in-a-hurricane",
        "publish_date": date(2026, 12, 8),
    }


def test_sop_songs_discussed_parse_from_a_direct_read() -> None:
    page = html_to_page((MUSIC / "sop-episode-direct.html").read_text(),
                        "https://switchedonpop.com/episodes/amy-winehouse-back-to-black-20th-anniversary-rachel-chinouriri")
    parsed = parse_songs_discussed(page.markdown)
    assert parsed["has_songs_section"] is True
    assert len(parsed["songs"]) == 16
    assert parsed["songs"][:2] == [
        {"artist": "Amy Winehouse", "title": "Rehab"},
        {"artist": "Donny Hathaway", "title": "Someday We’ll All Be Free"},
    ]


# ── html_to_page ─────────────────────────────────────────────────────────────

def test_html_to_page_keeps_content_drops_chrome_and_names_meta_like_firecrawl() -> None:
    html = """<html><head><title>A Post | Site</title>
      <meta property="og:title" content="A Post">
      <meta property="article:published_time" content="2026-12-01T10:00:00Z">
      <script>var x = 1;</script></head>
      <body><nav><a href="/home">Home</a></nav>
      <header><a href="/">Site name</a></header>
      <main><article><header><h1>A Post</h1><time>Dec 1, 2026</time></header>
      <p>Body with <a href="/other">a link</a>.</p></article></main>
      <footer>Copyright</footer></body></html>"""
    page = html_to_page(html, "https://example.com/posts/a-post")
    assert page.markdown.startswith("# A Post")  # the post's own header stays
    assert "Dec 1, 2026" in page.markdown and "Site name" not in page.markdown
    assert "[a link](https://example.com/other)" in page.markdown  # absolute, as Firecrawl gives
    assert "Home" not in page.markdown and "Copyright" not in page.markdown
    assert "var x" not in page.markdown
    # Both spellings downstream code reads (pick_title, parse_publish_date, upsert_post)
    assert page.metadata["og:title"] == page.metadata["ogTitle"] == "A Post"
    assert page.metadata["publishedTime"] == "2026-12-01T10:00:00Z"
    assert page.metadata["title"] == "A Post | Site"
    assert page.metadata["sourceURL"] == "https://example.com/posts/a-post"
    assert page.via == "direct"


# ── read_page: which reader, and what a failure means ───────────────────────

def _page(via: str) -> Page:
    return Page(url="https://x/p", markdown=f"from {via}", metadata={}, via=via)


def _readers(monkeypatch, direct, firecrawl) -> list[str]:
    calls: list[str] = []

    def fake_direct(url, *, timeout):
        calls.append("direct")
        return direct()

    def fake_firecrawl(url, key, *, timeout, want_html):
        calls.append("firecrawl")
        return firecrawl()

    monkeypatch.setattr(web_page, "read_direct", fake_direct)
    monkeypatch.setattr(web_page, "read_firecrawl", fake_firecrawl)
    return calls


def _raise(exc):
    def go():
        raise exc
    return go


def test_prefer_direct_never_spends_a_credit_when_the_site_answers(monkeypatch) -> None:
    calls = _readers(monkeypatch, lambda: _page("direct"), lambda: pytest.fail("no credit"))
    assert read_page("https://x/p", "fc", prefer="direct").via == "direct"
    assert calls == ["direct"]


def test_prefer_direct_falls_back_to_firecrawl_when_the_site_refuses(monkeypatch) -> None:
    calls = _readers(monkeypatch, _raise(PageUnreadable("direct: HTTP 403")),
                     lambda: _page("firecrawl"))
    assert read_page("https://x/p", "fc", prefer="direct").via == "firecrawl"
    assert calls == ["direct", "firecrawl"]


def test_firecrawl_out_of_credits_falls_back_to_the_site(monkeypatch) -> None:
    """The 2026-12-07 failure: every Firecrawl call answered 402."""
    calls = _readers(monkeypatch, lambda: _page("direct"),
                     _raise(PageUnreadable("firecrawl: HTTP 402")))
    assert read_page("https://x/p", "fc", prefer="firecrawl").via == "direct"
    assert calls == ["firecrawl", "direct"]


def test_a_gone_page_is_final_and_never_asks_the_other_reader(monkeypatch) -> None:
    calls = _readers(monkeypatch, _raise(PageGone("HTTP 404")), lambda: pytest.fail("no credit"))
    with pytest.raises(PageGone):
        read_page("https://x/p", "fc", prefer="direct")
    assert calls == ["direct"]


def test_both_readers_failing_names_both_reasons(monkeypatch) -> None:
    _readers(monkeypatch, _raise(PageUnreadable("direct: HTTP 403")),
             _raise(PageUnreadable("firecrawl: HTTP 402")))
    with pytest.raises(PageUnreadable) as exc:
        read_page("https://x/p", "fc", prefer="firecrawl")
    assert "HTTP 402" in str(exc.value) and "HTTP 403" in str(exc.value)


def test_read_firecrawl_turns_402_into_unreadable_not_gone(monkeypatch) -> None:
    def post(*a, **k):
        return httpx.Response(402, request=httpx.Request("POST", web_page.FIRECRAWL_SCRAPE_URL))

    monkeypatch.setattr(web_page.httpx, "post", post)
    with pytest.raises(PageUnreadable, match="HTTP 402"):
        web_page.read_firecrawl("https://x/p", "fc")


def _rate_limited(monkeypatch, refusals: int) -> list[float]:
    answers = [429] * refusals + [200]
    waits: list[float] = []

    def post(*a, **k):
        return httpx.Response(answers.pop(0), json={"data": {"markdown": "the post"}},
                              request=httpx.Request("POST", web_page.FIRECRAWL_SCRAPE_URL))

    monkeypatch.setattr(web_page.httpx, "post", post)
    monkeypatch.setattr(web_page.time, "sleep", waits.append)
    return waits


def test_read_firecrawl_waits_out_a_rate_limit(monkeypatch) -> None:
    waits = _rate_limited(monkeypatch, refusals=2)
    assert web_page.read_firecrawl("https://x/p", "fc").markdown == "the post"
    assert waits == [5, 10]


def test_read_firecrawl_gives_up_when_the_rate_limit_lasts(monkeypatch) -> None:
    waits = _rate_limited(monkeypatch, refusals=3)
    with pytest.raises(PageUnreadable, match="HTTP 429"):
        web_page.read_firecrawl("https://x/p", "fc")
    assert waits == [5, 10]


def test_read_firecrawl_without_a_key_is_unreadable_not_a_crash() -> None:
    with pytest.raises(PageUnreadable, match="no FIRECRAWL_API_KEY"):
        web_page.read_firecrawl("https://x/p", None)


def test_read_firecrawl_reports_the_pages_own_404_as_gone(monkeypatch) -> None:
    def post(*a, **k):
        return httpx.Response(200, json={"data": {"markdown": "Not found",
                                                  "metadata": {"statusCode": 404}}},
                              request=httpx.Request("POST", web_page.FIRECRAWL_SCRAPE_URL))

    monkeypatch.setattr(web_page.httpx, "post", post)
    with pytest.raises(PageGone):
        web_page.read_firecrawl("https://x/p", "fc")


@pytest.mark.parametrize("status, expected", [(404, PageGone), (410, PageGone),
                                              (403, PageUnreadable), (503, PageUnreadable)])
def test_read_direct_sorts_a_status_into_gone_or_unreadable(monkeypatch, status, expected) -> None:
    def get(url, **k):
        return httpx.Response(status, headers={"content-type": "text/html"}, text="<p>x</p>",
                              request=httpx.Request("GET", url))

    monkeypatch.setattr(web_page.httpx, "get", get)
    with pytest.raises(expected):
        web_page.read_direct("https://x/p")


def test_read_direct_refuses_a_page_that_is_not_html(monkeypatch) -> None:
    def get(url, **k):
        return httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF",
                              request=httpx.Request("GET", url))

    monkeypatch.setattr(web_page.httpx, "get", get)
    with pytest.raises(PageUnreadable, match="not an HTML page"):
        web_page.read_direct("https://x/p.pdf")
