#!/usr/bin/env python3
"""Ingest a blog post / article into Neon: scrape via Firecrawl, store as an
episode of a curated show with the full markdown in episode_transcripts.

This is the storage PRIMITIVE for curated sources (openai-blog, anthropic-blog,
saved-articles). The user-facing flow — resolve show by domain, extract entities,
sync Notion — lives in save_item.py; the scheduled orchestrator never calls this
(curated shows have no feed or cadence).

    ./venv/bin/python import_blog.py --show anthropic-blog --url https://www.anthropic.com/news/...
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from pipeline.common import get_db_connection, get_logger, load_environment  # noqa: E402
from pipeline.show_config import get_show  # noqa: E402
from pipeline.web_page import read_page  # noqa: E402

# Tracking params stripped during canonicalization. Only KNOWN-tracking keys are
# removed — a whitelist-strip-all would break legitimately query-addressed pages.
TRACKING_PARAM_PREFIXES = ("utm_",)
TRACKING_PARAMS = {"ref", "source", "fbclid", "gclid", "mc_cid", "mc_eid"}

log = get_logger("pipeline.import_blog")


def canonicalize_url(url: str) -> str:
    """Normalize a post URL into the episodes.url dedup key.

    episodes.url is UNIQUE and the first dedup gate — http/https, trailing-slash,
    and utm-tagged variants of the same post would otherwise create duplicate
    episodes and double-extract. A post whose site moved it to a new address gets past
    this one; find_moved_post catches that.
    """
    url = (url or "").strip()
    scheme, netloc, path, query, _fragment = urlsplit(url)
    scheme = "https" if scheme in ("http", "https", "") else scheme
    # www. is semantically irrelevant for this corpus — keeping it would make
    # www/apex variants of the same post two different UNIQUE keys.
    netloc = netloc.lower().removeprefix("www.")
    if path != "/":
        path = path.rstrip("/")
    kept = [
        (k, v) for k, v in parse_qsl(query, keep_blank_values=True)
        if k.lower() not in TRACKING_PARAMS
        and not k.lower().startswith(TRACKING_PARAM_PREFIXES)
    ]
    return urlunsplit((scheme, netloc, path, urlencode(kept), ""))


def is_probable_post_url(url: str) -> bool:
    """Heuristic: does this URL point at a specific post (pullable) vs a domain
    root or section index (not)? Two path segments, or one long/sluggy segment,
    reads as a post: /news/claude-fable-5 yes, /news no, bare domain no."""
    segments = [s for s in urlsplit(url).path.split("/") if s]
    if len(segments) >= 2:
        return True
    if len(segments) == 1:
        return "-" in segments[0] or len(segments[0]) >= 20
    return False


def scrape_post(url: str, api_key: Optional[str]) -> dict:
    """Read a post: Firecrawl first (it renders JavaScript-built pages and drops site
    chrome), the site itself when Firecrawl can't (out of credits, down, no key).
    Returns {markdown, metadata, via}. Raises web_page.PageGone for a 404/410 and
    web_page.PageUnreadable when neither reader got the page."""
    page = read_page(url, api_key, prefer="firecrawl", timeout=60)
    return {"markdown": page.markdown, "metadata": page.metadata, "via": page.via}


def parse_publish_date(metadata: dict, url: str = "") -> Optional[date]:
    """Best-effort publish date: page metadata first, then a /YYYY/MM/DD/ URL path
    (news sites like MIT Tech Review encode it there but omit it from og tags).
    None if neither says; ingest_url then asks what the intake and the feed know.
    """
    candidates = [
        metadata.get("article:published_time"),
        metadata.get("publishedTime"),
        metadata.get("og:published_time"),
        metadata.get("date"),
    ]
    for raw in candidates:
        if not raw:
            continue
        raw = str(raw).strip()
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
        except ValueError:
            match = re.match(r"(\d{4})-(\d{2})-(\d{2})", raw)
            if match:
                return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    url_match = re.search(r"/(20\d{2})/(\d{1,2})/(\d{1,2})/", url)
    if url_match:
        try:
            return date(int(url_match.group(1)), int(url_match.group(2)), int(url_match.group(3)))
        except ValueError:
            pass  # e.g. /2026/99/99/ — a path that merely looks like a date
    return None


@lru_cache(maxsize=1)
def openai_feed_dates() -> dict[str, date]:
    """Every OpenAI post's publish date, by canonical address.

    openai.com's pages carry no date, but its feed lists the whole archive (1,492 posts
    back to 2015, read 2026-12-24), so it also dates a post that reached us another way:
    a podcast's link, "Pull anyway", a save by hand. Read once per run. A feed that can't
    be read costs dates, never the save.
    """
    from pipeline.scrapers.intake.sources import fetch_openai_rss

    try:
        posts = fetch_openai_rss()
    except Exception as exc:  # noqa: BLE001 — see above
        log.warning("OpenAI's feed could not be read, so its posts may go undated: %s", exc)
        return {}
    return {canonicalize_url(p.url): p.published_on for p in posts if p.published_on}


def known_publish_date(metadata: dict, url: str, published_on: Optional[date]) -> Optional[date]:
    """The post's real date, or None: its own page first, then what the caller knows (the
    intake's feed or index date), then OpenAI's feed for an openai.com post."""
    known = parse_publish_date(metadata, url) or published_on
    if known is None and urlsplit(url).netloc == "openai.com":
        known = openai_feed_dates().get(url)
    return known


TITLE_SEPARATOR = re.compile(r"\s*[|—]\s+(?=[^|]*$)")


def _letters(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _is_site_name(text: str, metadata: dict, url: str) -> bool:
    """True when `text` names the site rather than the post: og:site_name, or the domain's own
    name ("Dario Amodei" on darioamodei.com)."""
    key = _letters(text)
    if not key:
        return False
    site_name = _letters(str(metadata.get("ogSiteName") or metadata.get("og:site_name") or ""))
    host = _letters(urlsplit(url).netloc.lower().removeprefix("www.").rsplit(".", 1)[0])
    return key == site_name or (len(key) >= 4 and key == host)


def pick_title(metadata: dict, url: str) -> str:
    """The post's own title from the page's metadata, without the site's name.

    Most pages say "Post | Site", so the part before the last separator is kept. Some say
    "Site — Post" (darioamodei.com: "Dario Amodei — The Adolescence of Technology"), and keeping
    the first part stored three different essays saved on 2026-09-28 under the one title "Dario
    Amodei", which the duplicate-episode check then read as one post stored three times; the daily
    run was red on it from 2026-09-29 (issue #68). So a first part that names the site gives way to the rest,
    and a value that is only the site's name gives way to the next key that says more."""
    fallback = None
    for key in ("ogTitle", "og:title", "title"):
        value = (metadata.get(key) or "").strip()
        if not value:
            continue
        parts = TITLE_SEPARATOR.split(value)
        head = parts[0].strip()
        if len(parts) > 1 and _is_site_name(head, metadata, url):
            rest = TITLE_SEPARATOR.split(value, maxsplit=1)[1].strip()
            if rest:
                return rest
        if len(parts) == 1 and _is_site_name(head, metadata, url):
            fallback = fallback or value
            continue
        return head or value
    return fallback or url


# The share of words two reads of one post must have in common. Measured 2026-12-23 on the post
# below: its October copy against the live page 0.95, with all the site's menus left in 0.95;
# different Anthropic posts against each other, 0.29 at most.
SAME_TEXT_OVERLAP = 0.8


def is_same_text(a: str, b: str) -> bool:
    """True when two reads hold the same post: the words they share over all their words."""
    words_a, words_b = (set(re.findall(r"\w+", (t or "").lower())) for t in (a, b))
    if not words_a or not words_b:
        return False
    return len(words_a & words_b) / len(words_a | words_b) >= SAME_TEXT_OVERLAP


def find_moved_post(cur, show_id: int, url: str, title: str, markdown: str) -> Optional[int]:
    """The episode already holding this post under another address, or None.

    By autumn 2026 Anthropic had moved its posts to /research/<slug>, so a post saved in
    October came back on 2026-12-14 at its new address and was stored and extracted a second
    time; the daily run was red on it from 12-15 (issue #101). Same show, same title and
    nearly the same text is the same post. The title alone is not enough: three different
    essays were once stored under one title (see pick_title).
    """
    cur.execute(
        """
        SELECT e.id, t.transcript_text
        FROM episodes e
        JOIN episode_transcripts t ON t.episode_id = e.id
        WHERE e.show_id = %s
          AND LOWER(BTRIM(e.title)) = LOWER(BTRIM(%s))
          AND NOT EXISTS (SELECT 1 FROM episodes known WHERE known.url = %s)
        ORDER BY e.id
        """,
        (show_id, title, url),
    )
    for row in cur.fetchall():
        if is_same_text(row["transcript_text"], markdown):
            return row["id"]
    return None


def upsert_post(conn, show_id: int, url: str, title: str, publish_date: Optional[date],
                markdown: str, metadata: dict) -> tuple[int, bool]:
    """Insert/refresh the episode + full-text rows. Returns (episode_id, created).

    publish_date None means nobody knows it. A new row then takes today, when we saved it
    (check_episode_identity fails the daily run on an empty date), and a row already there
    keeps the date it has: until 2026-12-24 saving a post again put today's over a good one.

    Re-ingesting the same canonical URL refreshes title/text instead of duplicating
    (ON CONFLICT (url) / ON CONFLICT (episode_id)), and a post that moved keeps its
    episode, which takes the new address (find_moved_post). NOTE: a refreshed text does NOT
    re-extract mentions — find_unextracted_episodes skips episodes that already
    have mentions. Documented limitation until a content-hash re-extract gate exists.
    """
    raw_content = json.dumps({
        "provider": "firecrawl_blog",
        "source_url": metadata.get("sourceURL") or url,
        "og_description": metadata.get("ogDescription") or metadata.get("description") or "",
    })
    with conn.cursor() as cur:
        moved_id = find_moved_post(cur, show_id, url, title, markdown)
        if moved_id is not None:
            cur.execute("UPDATE episodes SET url = %s WHERE id = %s", (url, moved_id))
            episode_id, created = moved_id, False
            log.info("ep %s moved: its address is now %s", moved_id, url)
        else:
            cur.execute(
                """
                INSERT INTO episodes (show_id, title, url, publish_date, scraped_at, raw_content)
                VALUES (%s, %s, %s, %s, now(), %s)
                ON CONFLICT (url) DO UPDATE
                  SET title = EXCLUDED.title,
                      publish_date = COALESCE(%s, episodes.publish_date, EXCLUDED.publish_date)
                RETURNING id, (xmax = 0) AS created
                """,
                (show_id, title, url, publish_date or date.today(), raw_content, publish_date),
            )
            row = cur.fetchone()
            episode_id, created = row["id"], row["created"]
        cur.execute(
            """
            INSERT INTO episode_transcripts (episode_id, source_type, source_url, transcript_text)
            VALUES (%s, 'blog_post', %s, %s)
            ON CONFLICT (episode_id) DO UPDATE
              SET transcript_text = EXCLUDED.transcript_text, updated_at = now()
            """,
            (episode_id, url, markdown),
        )
    conn.commit()
    return episode_id, created


def ingest_url(conn, show_slug: str, url: str, api_key: Optional[str],
               published_on: Optional[date] = None) -> int:
    """Scrape + store one post under a curated show. Returns the episode id.

    published_on: the date the caller already has for it (the intake's feed or index date).
    """
    cfg = get_show(show_slug)
    canonical = canonicalize_url(url)
    scraped = scrape_post(canonical, api_key)
    markdown = (scraped["markdown"] or "").strip()
    if len(markdown) < 200:
        # A near-empty scrape is a paywall/JS failure, not an article — storing it
        # would create a junk episode that extraction then "succeeds" on.
        raise RuntimeError(
            f"scrape too thin ({len(markdown)} chars) for {canonical} — not storing"
        )
    metadata = scraped["metadata"]
    title = pick_title(metadata, canonical)
    publish_date = known_publish_date(metadata, canonical, published_on)
    episode_id, created = upsert_post(
        conn, cfg.show_id, canonical, title, publish_date, markdown, metadata
    )
    log.info(
        "%s ep %s (%s): %r (%s, %d chars)",
        "created" if created else "refreshed", episode_id, show_slug, title,
        publish_date or "no date known", len(markdown),
    )
    return episode_id


def main() -> None:
    p = argparse.ArgumentParser(description="Ingest blog post URLs into Neon")
    p.add_argument("--show", required=True, help="Curated show slug (e.g. anthropic-blog)")
    p.add_argument("--url", action="append", required=True, help="Post URL (repeatable)")
    args = p.parse_args()

    load_environment()
    api_key = os.getenv("FIRECRAWL_API_KEY")  # optional: without it, the site itself

    conn = get_db_connection()
    failed = 0
    try:
        for url in args.url:
            try:
                ingest_url(conn, args.show, url, api_key)
            except Exception as exc:  # noqa: BLE001 — isolate one bad URL, keep going
                conn.rollback()
                failed += 1
                log.error("FAILED %s: %s", url, exc)
    finally:
        conn.close()
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
