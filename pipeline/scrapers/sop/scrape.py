#!/usr/bin/env python3
"""
SOP (Switched On Pop) Episode Scraper - Python version.

Discovers new episodes from switchedonpop.com/episodes, scrapes each page,
parses "Songs Discussed" sections, and inserts to Neon database.

The SOP website scraper for the automated pipeline (originally ported from a TypeScript prototype, retired 2026-09-01).

Usage:
    python scrape.py --dry-run           # Preview what would be scraped
    python scrape.py --limit 10          # Scrape up to 10 new episodes
    python scrape.py --execute           # Scrape and insert to DB
    python scrape.py --execute --yes     # No confirmation prompt
"""

import argparse
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import psycopg2
from psycopg2.extras import RealDictCursor
from dotenv import load_dotenv

# =============================================================================
# Constants
# =============================================================================

SOP_BASE_URL = "https://switchedonpop.com"
SOP_EPISODES_URL = f"{SOP_BASE_URL}/episodes"
SCRAPE_DELAY = 0.5  # Seconds between requests (be nice to the server)
SHOW_ID = 1  # SOP is show_id=1 in the database


# =============================================================================
# Database
# =============================================================================

def get_db_connection():
    """Connect to Neon database (delegates to common.get_db_connection)."""
    # One implementation for the scheduled path — pipeline/common.py carries the connect
    # timeout, keepalives, and bounded retry. This module's private copy had none, and it
    # sits on pipeline.yml's Mon/Wed/Fri chain (rewired 2026-09-01 after the 08-31 41-minute
    # hang). Lazy import so this file still runs as a script from its own directory.
    pipeline_dir = str(Path(__file__).resolve().parents[2])
    if pipeline_dir not in sys.path:
        sys.path.insert(0, pipeline_dir)
    from common import get_db_connection as shared_connection

    return shared_connection()


def get_existing_episode_urls(conn) -> set:
    """Get all episode URLs already in the database for SOP."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT url FROM episodes WHERE show_id = %s AND url IS NOT NULL",
            (SHOW_ID,),
        )
        return {row["url"] for row in cur.fetchall()}


def insert_episode(conn, episode: dict) -> int:
    """Insert or update an episode. Returns episode ID."""
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO episodes (show_id, title, url, publish_date, raw_content,
                                  has_songs_discussed, description_body, scraped_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (url) DO UPDATE SET
                title = EXCLUDED.title,
                raw_content = EXCLUDED.raw_content,
                has_songs_discussed = EXCLUDED.has_songs_discussed,
                description_body = EXCLUDED.description_body,
                scraped_at = NOW()
            RETURNING id
        """, (
            SHOW_ID,
            episode["title"],
            episode["url"],
            episode.get("publish_date"),
            episode.get("raw_content"),
            episode.get("has_songs_discussed"),
            episode.get("description_body"),
        ))
        return cur.fetchone()["id"]


def insert_songs(conn, episode_id: int, songs: list[dict]) -> int:
    """Insert songs for an episode. Skips duplicates. Returns count inserted."""
    if not songs:
        return 0

    # Get existing songs for this episode to avoid duplicates
    with conn.cursor() as cur:
        cur.execute(
            "SELECT title, artist FROM songs WHERE episode_id = %s",
            (episode_id,),
        )
        existing = {(row["title"], row["artist"]) for row in cur.fetchall()}

    new_songs = [
        (episode_id, s["title"], s["artist"])
        for s in songs
        if (s["title"], s["artist"]) not in existing
    ]

    if not new_songs:
        return 0

    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO songs (episode_id, title, artist) VALUES (%s, %s, %s)",
            new_songs,
        )

    return len(new_songs)


# =============================================================================
# Reading a page
# =============================================================================

def scrape_url(url: str, api_key: Optional[str]) -> dict:
    """Read a page: switchedonpop.com itself, Firecrawl only if the site won't answer.
    Returns {markdown, metadata, via}. The parsers below read both readers' markdown
    the same (checked on the live list and five episode pages, 2026-12-09)."""
    pipeline_dir = str(Path(__file__).resolve().parents[2])
    if pipeline_dir not in sys.path:
        sys.path.insert(0, pipeline_dir)
    from web_page import read_page

    page = read_page(url, api_key, prefer="direct", timeout=30)
    return {"markdown": page.markdown, "metadata": page.metadata, "via": page.via}


# =============================================================================
# Parsing (ported from sop.ts)
# =============================================================================

def parse_episode_list(markdown: str) -> list[dict]:
    """Parse episode list page to extract episode URLs, titles, and dates."""
    episodes = []

    # Pattern: # [Title](URL)
    pattern = re.compile(
        r'# \[([^\]]+)\]\((https://switchedonpop\.com/episodes/[^)]+)\)'
    )

    for match in pattern.finditer(markdown):
        title = match.group(1)
        url = match.group(2)

        # Try to extract date from text before the title (format: MM/DD/YY)
        before_title = markdown[max(0, match.start() - 100):match.start()]
        date_match = re.search(r'(\d{1,2}/\d{1,2}/\d{2})', before_title)

        publish_date = None
        if date_match:
            try:
                publish_date = datetime.strptime(date_match.group(1), "%m/%d/%y").date()
            except ValueError:
                pass

        episodes.append({
            "title": title,
            "url": url,
            "publish_date": publish_date,
        })

    return episodes


def parse_songs_discussed(markdown: str) -> dict:
    """
    Parse an episode page to extract songs discussed.

    Handles multiple formats:
    - "- Artist -- Song Title" (bullet + en-dash)
    - 'Artist "Song Title"' (quotes around song)

    Returns: {songs: [{artist, title}], has_songs_section: bool}
    """
    songs = []

    # Find the "Songs Discussed" section (case-insensitive)
    songs_section_match = re.search(
        r'\*\*Songs Discussed\*\*([\s\S]*?)(?=\n\n\[|$)', markdown, re.IGNORECASE
    )
    if not songs_section_match:
        return {"songs": [], "has_songs_section": False}

    songs_text = songs_section_match.group(1)

    # Pattern 1: - Artist -- Song Title (bullet + en-dash or hyphen)
    dash_pattern = re.compile(r'- ([^\u2013\-\n]+)[\u2013-]\s*([^\n]+)')

    for match in dash_pattern.finditer(songs_text):
        artist = match.group(1).strip()
        title = match.group(2).strip()
        if artist and title and "Previous" not in title and "Next" not in title:
            songs.append({"artist": artist, "title": title})

    # If no songs found with dash pattern, try quote pattern
    if not songs:
        # Pattern 2: Artist "Song Title" (quotes around song, one per line)
        # Handle both straight quotes and curly quotes
        quote_pattern = re.compile(
            r'^([^"\u201c\u201d\n]+)\s+["\u201c]([^"\u201c\u201d]+)["\u201d]$',
            re.MULTILINE,
        )
        for match in quote_pattern.finditer(songs_text):
            artist = match.group(1).strip()
            title = match.group(2).strip()
            if artist and title and "(Album)" not in title and not artist.startswith("_"):
                songs.append({"artist": artist, "title": title})

    return {"songs": songs, "has_songs_section": True}


def parse_description_body(markdown: str) -> str:
    """Extract the description body (content before Songs Discussed section)."""
    body = markdown

    # Remove everything up to and including the episode title header
    title_match = re.search(r'^#\s+[^\n]+\n', body, re.MULTILINE)
    if title_match:
        body = body[title_match.end():]

    # Remove the "Songs Discussed" section and everything after
    songs_idx = re.search(r'\*\*Songs Discussed\*\*', body, re.IGNORECASE)
    if songs_idx:
        body = body[:songs_idx.start()]

    # Remove footer elements
    for pattern in [
        r'\[Previous[\s\S]*$',
        r'\[!\[Apple-Podcasts[\s\S]*$',
        r'Switched On Pop \\\| Substack[\s\S]*$',
    ]:
        body = re.sub(pattern, '', body)

    return body.strip()


# =============================================================================
# Main Pipeline
# =============================================================================

def scrape_new_episodes(
    dry_run: bool = True,
    limit: Optional[int] = None,
    yes: bool = False,
) -> dict:
    """
    Discover and scrape new SOP episodes.

    Returns summary dict: {discovered, skipped, scraped, songs_found, errors}
    """
    # Optional: Firecrawl is only the fallback for a page the site won't serve.
    api_key = os.getenv("FIRECRAWL_API_KEY")

    conn = get_db_connection()

    try:
        # Step 1: Scrape the episode list page
        print("Scraping SOP episode list...")
        list_result = scrape_url(SOP_EPISODES_URL, api_key)
        all_episodes = parse_episode_list(list_result["markdown"])
        print(f"  Found {len(all_episodes)} episodes on list page")
        if not all_episodes:
            # The list always shows the newest twenty. None at all means the page's
            # shape changed under the parser, not that SOP stopped publishing; said
            # out loud so it can't pass as a quiet week (Anthropic's index read zero
            # for seven weeks that way, Oct-Dec 2026).
            raise RuntimeError(f"no episodes parsed from {SOP_EPISODES_URL} "
                               f"(read via {list_result.get('via')})")

        # Step 2: Filter to only new episodes
        existing_urls = get_existing_episode_urls(conn)
        new_episodes = [ep for ep in all_episodes if ep["url"] not in existing_urls]
        print(f"  {len(new_episodes)} new episodes (not in database)")

        if limit:
            new_episodes = new_episodes[:limit]
            print(f"  Limited to {len(new_episodes)} episodes")

        summary = {
            "discovered": len(all_episodes),
            "skipped": len(all_episodes) - len(new_episodes),
            "scraped": 0,
            "songs_found": 0,
            "errors": [],
        }

        if not new_episodes:
            print("No new episodes to scrape.")
            return summary

        if dry_run:
            print(f"\n--- DRY RUN: would scrape {len(new_episodes)} episodes ---")
            for ep in new_episodes[:10]:
                print(f"  {ep['title']}")
            if len(new_episodes) > 10:
                print(f"  ... and {len(new_episodes) - 10} more")
            return summary

        # Confirmation prompt
        if not yes:
            print(f"\nAbout to scrape {len(new_episodes)} new episodes.")
            print("Press Enter to continue or Ctrl+C to abort...")
            try:
                input()
            except KeyboardInterrupt:
                print("\nAborted.")
                return summary

        # Step 3: Scrape each new episode
        for i, ep in enumerate(new_episodes):
            try:
                print(f"  [{i+1}/{len(new_episodes)}] {ep['title'][:60]}...", end="")

                page = scrape_url(ep["url"], api_key)
                parsed = parse_songs_discussed(page["markdown"])
                desc_body = parse_description_body(page["markdown"])

                # Insert episode
                episode_id = insert_episode(conn, {
                    "title": ep["title"],
                    "url": ep["url"],
                    "publish_date": ep.get("publish_date"),
                    "raw_content": page["markdown"],
                    "has_songs_discussed": parsed["has_songs_section"],
                    "description_body": desc_body,
                })

                # Insert songs
                song_count = insert_songs(conn, episode_id, parsed["songs"])
                summary["songs_found"] += song_count
                summary["scraped"] += 1

                print(f" {len(parsed['songs'])} songs")

                conn.commit()
                time.sleep(SCRAPE_DELAY)

            except Exception as e:
                error_msg = f"{ep['title']}: {e}"
                print(f" ERROR: {e}")
                summary["errors"].append(error_msg)
                conn.rollback()

        print(f"\nDone! Scraped {summary['scraped']} episodes, "
              f"found {summary['songs_found']} songs, "
              f"{len(summary['errors'])} errors")

        return summary

    finally:
        conn.close()


# =============================================================================
# CLI
# =============================================================================

def main():
    """CLI entry point."""
    script_dir = Path(__file__).parent
    project_root = script_dir.parent.parent.parent  # pipeline/scrapers/sop -> project root

    # Load env vars
    load_dotenv(os.path.expanduser("~/DevKev/personal/spotify-bulk-actions-mcp/.env"))
    load_dotenv(project_root / ".env.local")

    parser = argparse.ArgumentParser(description="Scrape new SOP episodes")
    parser.add_argument("--dry-run", action="store_true", help="Preview only")
    parser.add_argument("--execute", action="store_true", help="Actually scrape and insert")
    parser.add_argument("--limit", type=int, help="Max episodes to scrape")
    parser.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    args = parser.parse_args()

    if not args.execute:
        args.dry_run = True

    scrape_new_episodes(dry_run=args.dry_run, limit=args.limit, yes=args.yes)


if __name__ == "__main__":
    main()
