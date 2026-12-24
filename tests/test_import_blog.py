"""Pure-function tests for the blog importer (no DB, no Firecrawl).

canonicalize_url guards the episodes.url UNIQUE dedup key — variants of the same
post must collapse to one key or we duplicate episodes and double-extract.
"""

from datetime import date
from types import SimpleNamespace

import pytest

from pipeline.scrapers.blog import import_blog
from pipeline.scrapers.blog.import_blog import (
    canonicalize_url,
    parse_publish_date,
    pick_title,
    upsert_post,
)


def test_canonicalize_forces_https_and_lowercases_host() -> None:
    assert canonicalize_url("http://OpenAI.com/news/post") == "https://openai.com/news/post"


def test_canonicalize_strips_trailing_slash_fragment_tracking_and_www() -> None:
    url = "https://www.anthropic.com/news/claude-fable/?utm_source=tw&utm_campaign=x&ref=feed#intro"
    assert canonicalize_url(url) == "https://anthropic.com/news/claude-fable"


def test_canonicalize_keeps_legitimate_query_params() -> None:
    assert canonicalize_url("https://example.com/post?id=42&utm_medium=email") == (
        "https://example.com/post?id=42"
    )


def test_canonicalize_variants_collapse_to_one_key() -> None:
    variants = [
        "http://openai.com/index/abc/",
        "https://openai.com/index/abc?utm_source=newsletter",
        "https://OPENAI.com/index/abc#section",
        "https://www.openai.com/index/abc",
    ]
    assert len({canonicalize_url(v) for v in variants}) == 1


def test_parse_publish_date_iso_and_z_suffix() -> None:
    assert parse_publish_date({"article:published_time": "2026-05-26T10:00:00Z"}) == date(2026, 5, 26)
    assert parse_publish_date({"publishedTime": "2026-01-02"}) == date(2026, 1, 2)


def test_parse_publish_date_none_when_absent_or_junk() -> None:
    assert parse_publish_date({}) is None
    assert parse_publish_date({"date": "yesterday"}) is None


def test_pick_title_prefers_og_and_strips_site_suffix() -> None:
    meta = {"ogTitle": "A reality check on the AI jobs hysteria | MIT Technology Review"}
    assert pick_title(meta, "https://x") == "A reality check on the AI jobs hysteria"


def test_pick_title_falls_back_to_url() -> None:
    assert pick_title({}, "https://example.com/post") == "https://example.com/post"


def test_pick_title_drops_a_site_name_that_comes_first() -> None:
    # darioamodei.com, 2026-09-28: three essays stored under the one title "Dario Amodei".
    url = "https://darioamodei.com/essay/the-adolescence-of-technology"
    meta = {"ogTitle": "Dario Amodei — The Adolescence of Technology"}
    assert pick_title(meta, url) == "The Adolescence of Technology"
    meta = {"ogTitle": "Anthropic | Claude Fable 5", "ogSiteName": "Anthropic"}
    assert pick_title(meta, "https://www.anthropic.com/news/claude-fable-5") == "Claude Fable 5"


def test_pick_title_keeps_a_first_part_that_is_not_the_site() -> None:
    # The site's name in the second half is the usual case and still stripped.
    meta = {"ogTitle": "Notes on Dario Amodei | Darioamodei"}
    assert pick_title(meta, "https://darioamodei.com/notes") == "Notes on Dario Amodei"
    meta = {"ogTitle": "Dario — a profile | Example Weekly"}
    assert pick_title(meta, "https://example.com/dario") == "Dario — a profile"


def test_pick_title_skips_a_value_that_is_only_the_site_name() -> None:
    meta = {"ogTitle": "Dario Amodei", "title": "Machines of Loving Grace"}
    assert pick_title(meta, "https://darioamodei.com/essay/machines-of-loving-grace") == "Machines of Loving Grace"
    assert pick_title({"ogTitle": "Dario Amodei"}, "https://darioamodei.com/x") == "Dario Amodei"


def test_parse_publish_date_from_url_path() -> None:
    assert parse_publish_date({}, "https://www.technologyreview.com/2026/05/26/1137855/x/") == (
        date(2026, 5, 26)
    )
    assert parse_publish_date({}, "https://example.com/2026/99/99/post/") is None


def test_metadata_date_wins_over_url_date() -> None:
    meta = {"article:published_time": "2026-01-15T08:00:00Z"}
    assert parse_publish_date(meta, "https://example.com/2026/05/26/post/") == date(2026, 1, 15)


def test_is_probable_post_url() -> None:
    from pipeline.scrapers.blog.import_blog import is_probable_post_url

    assert is_probable_post_url("https://www.anthropic.com/news/claude-fable-5")
    assert is_probable_post_url("https://openai.com/index/abc")
    assert is_probable_post_url("https://eig.org/ai-and-jobs-the-final-word")
    assert not is_probable_post_url("https://www.platformer.news")
    assert not is_probable_post_url("https://openai.com/news")


# ── a post that moved address (issue #101) ──────────────────────────────────

class _Conn:
    """Answers upsert_post's three questions: posts with this title, the insert, the rest."""

    def __init__(self, same_title: list[dict]) -> None:
        self.same_title, self.sql, self._rows = same_title, [], []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        pass

    def commit(self) -> None:
        pass

    def execute(self, sql, params=()) -> None:
        self.sql.append((" ".join(sql.split()), params))
        if "FROM episodes e JOIN episode_transcripts" in self.sql[-1][0]:
            self._rows = self.same_title
        elif "INSERT INTO episodes" in sql:
            self._rows = [{"id": 99, "created": True}]

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0]


POST = " ".join(f"word{i}" for i in range(400))
NEW_URL = "https://anthropic.com/research/redesigning-source-control"


def _upsert(conn) -> tuple[int, bool]:
    return upsert_post(conn, 7, NEW_URL, "Redesigning source control at Anthropic",
                       date(2026, 10, 13), POST + " a new footer", {})


def test_a_post_that_moved_keeps_its_episode_and_takes_the_new_address() -> None:
    conn = _Conn([{"id": 12, "transcript_text": POST}])
    assert _upsert(conn) == (12, False)
    assert ("UPDATE episodes SET url = %s WHERE id = %s", (NEW_URL, 12)) in conn.sql
    assert not any("INSERT INTO episodes" in sql for sql, _ in conn.sql)


def test_a_different_post_with_the_same_title_gets_its_own_episode() -> None:
    other = " ".join(f"word{i}" for i in range(250, 700))
    conn = _Conn([{"id": 12, "transcript_text": other}, {"id": 13, "transcript_text": None}])
    assert _upsert(conn) == (99, True)
    assert not any(sql.startswith("UPDATE episodes") for sql, _ in conn.sql)


# ── the post's real date ────────────────────────────────────────────────────

OPENAI_URL = "https://openai.com/index/introducing-openai-o1"


@pytest.fixture()
def ingest(monkeypatch):
    """ingest_url against a page of our choosing and a canned OpenAI feed; returns the
    parameters of the INSERT."""
    feed_reads: list = []

    def fake_feed():
        feed_reads.append(1)
        return [SimpleNamespace(url="https://openai.com/index/introducing-openai-o1/",
                                published_on=date(2024, 9, 12)),
                SimpleNamespace(url="https://openai.com/index/undated", published_on=None)]

    monkeypatch.setattr("pipeline.scrapers.intake.sources.fetch_openai_rss", fake_feed)
    import_blog.openai_feed_dates.cache_clear()

    def run(url=OPENAI_URL, metadata=None, published_on=None):
        monkeypatch.setattr(import_blog, "scrape_post",
                            lambda u, key: {"markdown": POST, "metadata": metadata or {}})
        conn = _Conn([])
        assert import_blog.ingest_url(conn, "openai-blog", url, None, published_on) == 99
        return next(params for sql, params in conn.sql if sql.startswith("INSERT INTO episodes"))

    run.feed_reads = feed_reads
    yield run
    import_blog.openai_feed_dates.cache_clear()


def _dates(params) -> tuple:
    """(the date a new row gets, the known date a row already there takes, or None)."""
    return params[3], params[5]


def test_the_date_the_intake_has_is_kept(ingest) -> None:
    feed_date = date(2026, 12, 5)
    assert _dates(ingest(published_on=feed_date)) == (feed_date, feed_date)
    assert ingest.feed_reads == []  # nothing left to ask


def test_the_page_s_own_date_comes_first(ingest) -> None:
    page = {"article:published_time": "2026-12-04T10:00:00Z"}
    assert _dates(ingest(metadata=page, published_on=date(2026, 12, 5)))[0] == date(2026, 12, 4)


def test_an_openai_post_from_a_podcast_s_link_takes_the_feed_s_date(ingest) -> None:
    # Half the OpenAI posts saved on 2026-12-21 came this way, with no date of their own.
    assert _dates(ingest()) == (date(2024, 9, 12), date(2024, 9, 12))
    ingest()
    assert ingest.feed_reads == [1]  # one read for the run, not one per post


def test_a_post_nobody_can_date_gets_today_and_says_the_date_is_unknown(ingest) -> None:
    """Never an empty date (check_episode_identity fails the daily run on one), and never a
    made-up one handed to a row that already has its own."""
    assert _dates(ingest("https://openai.com/policies/terms")) == (date.today(), None)
    assert _dates(ingest("https://openai.com/index/undated")) == (date.today(), None)
    ingest.feed_reads.clear()
    import_blog.openai_feed_dates.cache_clear()
    assert _dates(ingest("https://example.com/a-post")) == (date.today(), None)
    assert ingest.feed_reads == []  # only openai.com posts are in OpenAI's feed


def test_a_feed_that_cannot_be_read_never_costs_the_save(ingest, monkeypatch) -> None:
    def down():
        ingest.feed_reads.append("down")
        raise RuntimeError("feed is down")

    monkeypatch.setattr("pipeline.scrapers.intake.sources.fetch_openai_rss", down)
    assert _dates(ingest()) == (date.today(), None)
    ingest()
    assert ingest.feed_reads == ["down"]  # asked once, not once per post


def test_saving_again_keeps_the_stored_date_unless_a_real_one_is_known() -> None:
    conn = _Conn([])
    _upsert(conn)
    sql = next(s for s, _ in conn.sql if s.startswith("INSERT INTO episodes"))
    assert "publish_date = COALESCE(%s, episodes.publish_date, EXCLUDED.publish_date)" in sql
