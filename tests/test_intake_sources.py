"""Intake sources parse frozen copies of the real feed / index pages.

The fixtures are the actual OpenAI RSS (first six items, 2026-09-02) and the actual
HTML of anthropic.com/news and /engineering (2026-12-09, trimmed; each names its
source). If a publisher changes layout, the parser breaks HERE, in CI, and on a live
run an index with no posts at all raises instead of reading as a quiet week.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from pipeline.scrapers.intake.sources import (
    Candidate,
    IndexShapeChanged,
    parse_anthropic_index,
    parse_openai_rss,
)

FIX = Path(__file__).parent / "fixtures" / "intake"


def test_openai_rss_items_carry_title_url_date_category_blurb() -> None:
    items = parse_openai_rss((FIX / "openai-rss-sample.xml").read_text())
    assert len(items) == 6
    first = items[0]
    assert isinstance(first, Candidate) and first.source == "openai-rss"
    assert first.url.startswith("https://openai.com/index/")
    assert first.published_on == date(2026, 9, 1)
    assert first.category and first.blurb and first.discovered_via["guid"]
    assert items == sorted(items, key=lambda c: c.published_on, reverse=True)


def test_openai_rss_since_filters_older_posts_and_keeps_undated_ones() -> None:
    xml = (FIX / "openai-rss-sample.xml").read_text()
    recent = parse_openai_rss(xml, since=date(2026, 9, 1))
    assert {c.published_on for c in recent} == {date(2026, 9, 1)}
    undated = xml.replace("<pubDate>", "<pubDate>garbage ", 1)
    kept = parse_openai_rss(undated, since=date(2030, 1, 1))
    assert len(kept) == 1 and kept[0].published_on is None  # visible gap, not a silent drop



def test_anthropic_news_rows_carry_title_date_category_blurb() -> None:
    """/news since the redesign: the title is a heading inside the link, the date a
    <time> beside it in the row, the category the row's other (short) link."""
    posts = parse_anthropic_index((FIX / "anthropic-news-index-sample.html").read_text())
    by_url = {c.url: c for c in posts}
    row = by_url["https://www.anthropic.com/news/joint-statement-cryptography"]
    assert row.title == "Joint statement from Anthropic and OpenAI on recent advances in cryptography"
    assert row.published_on == date(2026, 12, 5) and row.category == ["Announcements"]
    assert row.blurb.startswith("We're publishing a joint statement")
    # a post living outside /news/ is still a post
    research = by_url["https://www.anthropic.com/research/measuring-capabilities-pacing-frontier"]
    assert research.published_on == date(2026, 12, 4) and research.category == ["Scaling laws"]
    # the hero: the page's first h2 link, dated by its list row
    hero = by_url["https://www.anthropic.com/claude-fable-and-mythos-5-2"]
    assert hero.discovered_via["hero"] is True and hero.published_on == date(2026, 11, 9)
    # navigation and "Read more" never become posts or categories
    assert not any(u.endswith(("/news", "/research")) or "/team/" in u for u in by_url)
    assert not any("Read more" in c.category for c in posts)
    assert posts == sorted(posts, key=lambda c: c.published_on, reverse=True)
    assert len(posts) == 15


def test_anthropic_index_since_and_source_slug() -> None:
    html = (FIX / "anthropic-news-index-sample.html").read_text()
    recent = parse_anthropic_index(html, source="anthropic-engineering", since=date(2026, 11, 18))
    assert [c.published_on for c in recent] == [date(2026, 12, 5), date(2026, 12, 4),
                                                date(2026, 12, 2), date(2026, 11, 20),
                                                date(2026, 11, 18)]
    assert {c.source for c in recent} == {"anthropic-engineering"}
    assert all(c.discovered_via["index"].endswith("/engineering") for c in recent)


def test_anthropic_engineering_rows_put_the_link_inside_the_heading() -> None:
    """/engineering writes `<h3><a>Title</a></h3>` where /news writes `<a><h3>…`;
    every row is dated, and the posts now live under /research/."""
    posts = parse_anthropic_index((FIX / "anthropic-engineering-index-sample.html").read_text(),
                                  source="anthropic-engineering")
    by_url = {c.url: c for c in posts}
    assert len(posts) == 24
    card = by_url["https://www.anthropic.com/research/claude-code-auto-mode"]
    assert card.title == "How we built Claude Code auto mode: a safer way to skip permissions"
    assert card.published_on == date(2026, 3, 25)
    newest = posts[0]
    assert newest.title == "Migrating our Messages API to Rust"
    assert newest.published_on == date(2026, 11, 25) and newest.discovered_via["hero"] is True
    assert all(c.published_on for c in posts)


def test_an_undated_hero_is_kept_and_sorts_last() -> None:
    html = """<main><a href="/engineering/featured-post"><h2>A featured post</h2></a>
      <ul><li><time>Nov 6, 2026</time><h3><a href="/research/a-row">A dated row</a></h3></li></ul></main>"""
    posts = parse_anthropic_index(html, source="anthropic-engineering", since=date(2030, 1, 1))
    assert [c.title for c in posts] == ["A featured post"]  # undated passes `since`
    hero = posts[0]
    assert hero.published_on is None and hero.discovered_via["hero"] is True


def test_a_block_holding_several_posts_dates_none_of_them() -> None:
    """The featured grid: one <time> beside two posts can't say whose date it is."""
    html = """<main><div><time>Dec 1, 2026</time>
      <a href="/news/one"><h3>Post one</h3></a><a href="/news/two"><h3>Post two</h3></a></div>
      <ul><li><time>Nov 2, 2026</time><a href="/news/three"><h3>Post three</h3></a></li></ul></main>"""
    posts = parse_anthropic_index(html)
    assert [(c.title, c.published_on) for c in posts] == [("Post three", date(2026, 11, 2))]


def test_a_page_with_no_posts_is_a_changed_layout_not_a_quiet_week() -> None:
    """Oct-Dec 2026: the redesign left the old parser finding 0 posts, and seven weeks of
    runs reported "0 since 2026-10-17" as if Anthropic had published nothing."""
    with pytest.raises(IndexShapeChanged):
        parse_anthropic_index("<main><a href='/news'>News</a><p>Nothing here</p></main>")
