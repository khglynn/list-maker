#!/usr/bin/env python3
"""Read-only data quality checks for the podcast Neon database.

This is deliberately separate from unit tests:
- tests protect the code from drifting
- health checks tell us whether the live data is already clean
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

import requests

# Allow running as `python pipeline/data_health.py` from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (
    get_db_connection,
    load_environment,
    recorded_spotify_signin,
    renewal_status,
    spotify_signin_status,
)
from feed_check import FeedEpisode, feed_recent_dates, feed_recent_episodes
from show_config import (
    BLOG_NOTION_SHOWS,
    SHOWS,
    TRANSCRIPT_NOTION_SHOWS,
    curated_show_slugs,
    ended_show_slugs,
    not_collected_show_slugs,
    shows_with_spotify,
)


@dataclass
class CheckResult:
    name: str
    status: str  # pass, warn, fail
    summary: str
    details: list[str]
    # The failing lines alone, for the checks that fail per show ("sop: BEHIND 1 …").
    # pipeline/announce.py reads their leading slug so a second show failing the same
    # check is announced as news, not folded silently into the first show's alert.
    failures: list[str] = field(default_factory=list)


TRANSCRIPT_POLICIES: dict[str, dict[str, Any]] = {
    # These shows are transcript-first. Missing transcripts are real gaps.
    "ai-daily-brief": {"mode": "complete", "max_latest_lag_days": 0},
    "pchh": {"mode": "complete", "max_latest_lag_days": 0},
    "machine-gods": {"mode": "complete", "max_latest_lag_days": 0},
    # Curated sources: save_item inserts episode + full text atomically, so a
    # missing transcript means a broken ingest, not a transcription lag.
    "openai-blog": {"mode": "complete", "max_latest_lag_days": 0},
    "anthropic-blog": {"mode": "complete", "max_latest_lag_days": 0},
    "saved-articles": {"mode": "complete", "max_latest_lag_days": 0},
    "agentic-research": {"mode": "complete", "max_latest_lag_days": 0},
    # Show-notes-based: extracts from the Megaphone RSS description, NOT transcripts —
    # 0 transcripts is correct, not a gap. (Without this, "cannot compare dates" fails daily.)
    "culture-gabfest": {"mode": "none"},
    # The music shows match songs from their websites, so a transcript gap is a WARN,
    # never a FAIL. Kevin wants them kept complete all the same (2026-11-24).
    # TAL: its own site has every episode's transcript; the importer fetches new ones and
    # scrapers/rss/backfill_transcripts.py the archive. It imports weekly, so a page that
    # is late on Monday is retried the next Monday: 14 days of lag is normal.
    # Backfilled 2026-11-24: 909 of 917. The 8 without are the site's own: 454 (the
    # retracted Mike Daisey episode, 403), 460 and 497 (no page), 511 (redirects to 510,
    # refused), and 4 pages that answer HTTP 500 (57, 79, 86, 375).
    "tal": {"mode": "latest", "max_latest_lag_days": 14, "min_coverage": 0.95},
    # SOP: Taddy's one-off backfill stopped at 2026-08-04 and SOP publishes no transcript
    # of its own, so the gap since then stays visible here until speech-to-text fills it.
    "sop": {"mode": "latest", "max_latest_lag_days": 14, "min_coverage": 0.50},
    # No longer collected (show_config.collected_until): its transcripts stay complete.
    "hard-fork": {"mode": "none"},
}

# A transcript-first episode past its grace window without a transcript FAILS only this
# long. The importer stops asking a publisher after TRANSCRIPT_RETRY_DAYS (14) and
# extraction falls back to show notes after 7, so past here nothing will ever fill the
# gap: it becomes a warning that names the count, instead of a red run nobody can clear.
TRANSCRIPT_FAIL_WINDOW_DAYS = 21
# How long a publisher (a show with a ShowConfig.transcript_source: AI Daily's site,
# NPR's transcript pages) may take to post an episode's transcript before the check calls
# it late. Until 2026-11-30 this borrowed the feed's 2-day import window, which was sized
# for Taddy (p90 = 1 day, measured 2026-09-01). The publishers, seen over the first week
# after the cut-over: PCHH 1 day twice and one Thanksgiving episode still missing at 4;
# AI Daily 2 days, and a Friday episode still missing on Monday. A Friday episode whose
# transcript is posted Monday is a normal week, so 3, not 2. One week of data, a holiday
# week at that: review by 2026-12-31 against a month of the import step's "not yet" lines.
PUBLISHER_TRANSCRIPT_WAIT_DAYS = 3
# A publisher-sourced episode past the wait is the PUBLISHER's gap, not a broken import,
# when a later episode of the same show did get its transcript through the same reader:
# the reader demonstrably works (NPR never posted 2026-11-26's "The Hunting Wives" while
# 11-25's and 11-27's arrived a day late; that one episode kept the daily run red, issue
# #91). Such a gap is a warning. A real break (markup or URL change, a block) stops every
# new episode, so nothing newer arrives and the episodes past the wait still FAIL. This
# many gaps in one show inside TRANSCRIPT_FAIL_WINDOW_DAYS fail too: a reader that misses
# one kind of page would look like a run of "skips".
PUBLISHER_GAP_FAIL_COUNT = 3
# Shorter than this, an episode is not expected to have a transcript: AI Daily's
# five-minute weekend recaps and its promo for another show have none on its site.
MIN_TRANSCRIPT_EXPECTED_SECONDS = 600

# Max days a show may go without a NEW episode before it's flagged stale. Catches
# a feed/import that silently stopped — e.g. AI Daily's 17-day drift in May 2026.
STALENESS_MAX_DAYS: dict[str, int] = {
    "ai-daily-brief": 3,    # daily
    "pchh": 7,              # ~daily weekdays
    "hard-fork": 10,        # ~weekly; skipped since it stopped being collected
    "machine-gods": 10,     # twice weekly, with NPR's breaks
    "culture-gabfest": 10,  # ~weekly (once onboarded)
    "sop": 14,
    "tal": 21,
}
DEFAULT_STALENESS_MAX_DAYS = 14

# Notion syncs run daily; anything unsynced for longer than this means the sync
# itself silently stopped (the failure class behind the June 2026 Transcripts-DB
# freeze: pipeline green every day, Notion frozen at June 6).
NOTION_SYNC_MAX_LAG_DAYS = 2

# How long an episode may wait for its self-heal re-extraction before the queue counts
# as stuck rather than merely pending. The pipeline runs daily and heals up to 3 episodes
# a run, so anything older than this is the heal failing, not the heal working through a
# backlog. Kept above the daily cadence so one skipped run is not an alert.
SELF_HEAL_MAX_PENDING_DAYS = 3

OPTIONAL_NULL_NOTES = {
    "episodes.raw_content": "Stored for the entity/media shows' feed imports; null for SOP/TAL is expected.",
    "episodes.has_songs_discussed": "Legacy music-triage field; null means not evaluated or not applicable.",
    "episodes.episode_number": "Provider-specific; AI Daily does not provide it, older rows may not have it.",
    "episodes.audio_url": "Expected on feed imports; old website-scraped rows may not have it.",
    "episodes.image_url": "Helpful but not source-of-truth; missing art is not a data integrity failure.",
}


DEFAULT_FEED_GRACE_DAYS = 2  # mirrors ShowConfig.feed_grace_days for callers holding no cfg

# How much longer than its own import window a show gets when the run checking it is NOT
# the run that imports it (check_import_caught_up's `owned`). The daily entities run
# imports the entity/media shows; the music shows (SOP, TAL) are imported by pipeline.yml,
# which runs this same check --strict right after each import. Judging music shows at
# their own window from the daily entities run is what turned SOP's normal Friday-to-
# Wednesday wait into "entity pipeline FAILED" on 2026-09-22.
#
# Not dropped outright, because the owner's check only runs when the owner runs. In
# June–July 2026 the Worker's day-of-week bug meant pipeline.yml never ran on a Monday for
# six weeks and TAL was never imported (DEVLOG 2026-07-24) — no post-import check can see
# that. So the non-owning run still backstops: a week past the show's own window, every
# show's importer (TAL's is weekly) has had at least one more full turn, and a gap that
# old means that workflow is not running or not catching up.
FEED_BACKSTOP_EXTRA_DAYS = 7


def entities_owned_slugs() -> list[str]:
    """The shows the daily entities run is responsible for at their own feed window:
    every show except the music ones (a Spotify playlist = imported by pipeline.yml)."""
    return sorted(slug for slug, cfg in SHOWS.items() if not cfg.spotify_playlist_id)


def _today() -> date:
    return datetime.now(timezone.utc).date()


def split_missing_feed_dates(
    feed: Iterable[date], db_latest: date | None, grace_days: int, today: date | None = None
) -> tuple[list[date], list[date]]:
    """Split the feed dates we don't hold yet into (overdue, pending).

    A feed date is MISSING when it is newer than the newest episode we have. It is only
    OVERDUE — a real gap, worth waking someone — once it is older than the show's grace
    window (ShowConfig.feed_grace_days). Inside the window it is merely PENDING: the
    episode is out, but the scheduled import that normally fetches it hasn't had its
    turn.

    Still live, still used, and NOT the whole story since 2026-09-03: this is the
    comparison for shows with no comparable episode identity (SOP), and for any show
    row with no config at all. split_missing_feed_episodes is the identity-based twin
    used everywhere else. Both callers — the daily check here and pulse_report's digest
    — take the same fork on the same two functions, so they cannot reach different
    verdicts about the same show. (Between 2026-09-03's two PRs they briefly could: the
    check compared identities while the pulse still compared dates, which left the TAL
    false BEHIND alive in the biweekly digest. Do not reintroduce that split.)
    """
    today = today or _today()
    cutoff = today - timedelta(days=grace_days)
    missing = [d for d in feed if db_latest is None or d > db_latest]
    return [d for d in missing if d <= cutoff], [d for d in missing if d > cutoff]


@dataclass
class HeldEpisodes:
    """What we hold for one show, in the forms the importer itself matches on.

    `urls` is `episodes.url` — the identity. `rows` carries each row's url, the guid Taddy
    saved in raw_content, its title and date: exactly what the feed importer's matcher
    reads (scrapers/rss/import_feed.HeldIndex), so "do we hold this feed episode?" is the
    importer's own question. If the importer would consider an episode present, no future
    import can ever create it, so calling it missing would be an alarm nothing can clear.
    `title_dates` is the plain (lower(title), date) set, kept for callers that build a
    HeldEpisodes by hand without rows.
    """

    urls: set[str]
    title_dates: set[tuple[str, date]]
    latest: date | None = None
    rows: list = field(default_factory=list)
    _index: Any = field(default=None, repr=False, compare=False)

    def index(self):
        if self._index is None:
            from scrapers.rss.import_feed import HeldIndex

            self._index = HeldIndex(self.rows)
        return self._index


def _feed_episode_is_held(episode: FeedEpisode, held: HeldEpisodes) -> bool:
    """Do we already hold this feed episode?

    Identity first: `episodes.url` is UNIQUE and stable across a re-date (the importers
    never rewrite a held row's url or date), so a feed re-dating an episode cannot make a
    held episode look missing.

    Then the feed importer's own matcher (scrapers/rss/import_feed.HeldIndex.match_keys),
    for rows holding the same episode under an older url: the guid Taddy saved in
    raw_content, then the same title on the same UTC day, then a day either side. Since
    sql/014 every AI Daily, PCHH and Hard Fork row is on its guid, so this matters mostly
    for TAL's older rows, held under thisamericanlife.org page urls (3 of its recent feed
    items were exactly this on 2026-09-03). Using the importer's rule rather than a copy
    is the point: if the importer calls an episode held it will never insert it, and a
    check that called it missing would raise an alarm nothing could clear.

    A title match is still a date match, so a legacy row whose title or date the
    publisher later edits by more than a day reads as missing, and the importer would
    insert it again (a duplicate the show/title/date check would not see, since the new
    row carries the new date). That is rare, and the defensible side of the trade below.

    Do NOT "fix" that by dropping the date from the match. TAL reruns archival episodes
    under their original titles with new dates (2 of its recent 15 are archival numbers),
    so a title-only match would report those as held while we do not have them: a false
    PASS on a real gap, which is the worse direction and the one this check exists to
    prevent. A self-clearing false FAIL is the defensible side of that trade. If it
    fires, the repair is the row's url — not this rule.
    """
    if episode.identity in held.urls:
        return True
    if held.rows:
        # The importer's matcher: the saved guid, then title + UTC day (normalised the
        # same way), then the same title a day either side. A title match onto a row
        # tied to a different guid is not "held": the importer reports it as a conflict
        # and writes nothing, so it really is missing until a person settles it.
        row, how = held.index().match_keys(
            episode.identity, getattr(episode, "guid", None), episode.title, episode.publish_date
        )
        return row is not None and how != "guid_conflict"
    # An untitled feed row is stored by the importer as "Untitled Episode"
    # (import_transcripts.upsert_episode), so normalize to the same default rather than
    # refusing to match: refusing would report an episode we hold, under a title the
    # importer itself chose, as missing forever.
    title = episode.title.strip().lower() or "untitled episode"
    return (title, episode.publish_date) in held.title_dates


def split_missing_feed_episodes(
    feed: Iterable[FeedEpisode], held: HeldEpisodes, grace_days: int, today: date | None = None
) -> tuple[list[FeedEpisode], list[FeedEpisode]]:
    """Identity-based twin of split_missing_feed_dates: (overdue, pending).

    A feed episode is MISSING when we do not hold it — a set question, not a date one.
    That is the whole fix: split_missing_feed_dates asks "is this newer than our newest?",
    so an episode we never imported sitting BEHIND our newest was structurally invisible
    no matter how missing it was, and a re-dated episode we do hold read as brand new.
    Here a hole in the middle of a series is just another set-difference entry.

    Grading is unchanged — each missing episode's OWN date against the show's
    feed_grace_days cutoff, so "published but not imported yet" is still pending, not an
    alarm. The grace-window contract is identical; only membership changed.
    """
    today = today or _today()
    cutoff = today - timedelta(days=grace_days)
    missing = [ep for ep in feed if not _feed_episode_is_held(ep, held)]
    return (
        [ep for ep in missing if ep.publish_date <= cutoff],
        [ep for ep in missing if ep.publish_date > cutoff],
    )


def _rows(conn, sql: str, params: Iterable[Any] | None = None) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(sql, tuple(params or ()))
        return [dict(row) for row in cur.fetchall()]


def _one(conn, sql: str, params: Iterable[Any] | None = None) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(sql, tuple(params or ()))
        row = cur.fetchone()
        return dict(row) if row else {}


def _name_some(labels: list[str], *, limit: int = 10) -> str:
    """A ' — a, b, c, +N more' suffix naming the rows behind a count, or '' for none.

    A bare count says something is wrong; it does not say where to look — and these
    details land in a Slack message, where nobody can run a follow-up query against a
    number. Phase 4's acceptance line is that every FAIL in the health run is
    actionable, and naming rows is what makes it one.

    Capped, because the counts that matter here are small when the pipeline is merely
    broken and enormous when it is systemically broken (a url-scheme change, a schema
    edit). The first ten ids identify either case; a thousand ids in Slack identify
    neither.
    """
    if not labels:
        return ""
    shown = labels[:limit]
    more = len(labels) - len(shown)
    return " — " + ", ".join(shown) + (f", +{more} more" if more else "")


def _status_from_count(count: int, *, warn_only: bool = False) -> str:
    if count == 0:
        return "pass"
    return "warn" if warn_only else "fail"


def check_expected_shows(conn) -> CheckResult:
    db_rows = _rows(conn, "SELECT id, slug, name FROM shows ORDER BY id;")
    db_by_slug = {row["slug"]: row for row in db_rows}

    details: list[str] = []
    for slug, cfg in SHOWS.items():
        row = db_by_slug.get(slug)
        if not row:
            details.append(f"missing show row for configured slug `{slug}`")
            continue
        if int(row["id"]) != int(cfg.show_id):
            details.append(
                f"`{slug}` show_id mismatch: code={cfg.show_id}, neon={row['id']}"
            )

    extra = sorted(set(db_by_slug) - set(SHOWS))
    for slug in extra:
        details.append(f"Neon has unconfigured show slug `{slug}`")

    status = _status_from_count(len(details))
    summary = "Configured shows match Neon by slug and id." if status == "pass" else (
        f"{len(details)} show config mismatch(es) found."
    )
    return CheckResult("show_config_matches_neon", status, summary, details)


def check_episode_identity(conn) -> CheckResult:
    rows = _rows(
        conn,
        """
        SELECT
          COALESCE(s.slug, 'unknown') AS slug,
          COUNT(*) AS episodes,
          COUNT(*) FILTER (WHERE e.show_id IS NULL) AS missing_show_id,
          COUNT(*) FILTER (WHERE e.title IS NULL OR BTRIM(e.title) = '') AS missing_title,
          COUNT(*) FILTER (WHERE e.url IS NULL OR BTRIM(e.url) = '') AS missing_url,
          COUNT(*) FILTER (WHERE e.publish_date IS NULL) AS missing_publish_date
        FROM episodes e
        LEFT JOIN shows s ON s.id = e.show_id
        GROUP BY COALESCE(s.slug, 'unknown')
        ORDER BY COALESCE(s.slug, 'unknown');
        """,
    )
    details: list[str] = []
    issue_count = 0
    for row in rows:
        problems = []
        for key in ("missing_show_id", "missing_title", "missing_url", "missing_publish_date"):
            value = int(row[key] or 0)
            issue_count += value
            if value:
                problems.append(f"{key}={value}")
        if problems:
            details.append(f"{row['slug']}: " + ", ".join(problems))

    if issue_count:
        samples = _rows(
            conn,
            """
            SELECT e.id, COALESCE(s.slug, 'unknown') AS slug, e.title, e.url, e.publish_date
            FROM episodes e
            LEFT JOIN shows s ON s.id = e.show_id
            WHERE e.show_id IS NULL
               OR e.title IS NULL OR BTRIM(e.title) = ''
               OR e.url IS NULL OR BTRIM(e.url) = ''
               OR e.publish_date IS NULL
            ORDER BY COALESCE(s.slug, 'unknown'), e.id
            LIMIT 10;
            """,
        )
        details.append("sample bad rows: " + json.dumps(samples, default=str))

    status = _status_from_count(issue_count)
    summary = "Every episode has show, title, URL, and publish date." if status == "pass" else (
        f"{issue_count} required episode identity value(s) are missing."
    )
    return CheckResult("episode_identity_required_fields", status, summary, details,
                       [d for d in details if not d.startswith("sample bad rows")])


def check_duplicate_episodes(conn) -> CheckResult:
    rows = _rows(
        conn,
        """
        SELECT
          s.slug,
          LOWER(BTRIM(e.title)) AS title_key,
          e.publish_date,
          COUNT(*) AS duplicate_count,
          ARRAY_AGG(e.id ORDER BY e.id) AS episode_ids
        FROM episodes e
        JOIN shows s ON s.id = e.show_id
        WHERE e.title IS NOT NULL
          AND BTRIM(e.title) <> ''
          AND e.publish_date IS NOT NULL
        GROUP BY s.slug, LOWER(BTRIM(e.title)), e.publish_date
        HAVING COUNT(*) > 1
        ORDER BY duplicate_count DESC, s.slug, publish_date DESC
        LIMIT 25;
        """,
    )
    details = [
        f"{row['slug']} {row['publish_date']} `{row['title_key']}` ids={row['episode_ids']}"
        for row in rows
    ]
    status = _status_from_count(len(rows))
    summary = "No duplicate show/title/date episode rows found." if status == "pass" else (
        f"{len(rows)} duplicate episode key(s) found."
    )
    return CheckResult("duplicate_episodes_by_show_title_date", status, summary, details)


def _date_lag_days(latest_episode: Any, latest_transcript: Any) -> int | None:
    if not latest_episode or not latest_transcript:
        return None
    return (latest_episode - latest_transcript).days


def check_transcript_coverage(conn) -> CheckResult:
    rows = _rows(
        conn,
        """
        SELECT
          s.slug,
          COUNT(e.id) AS episodes,
          COUNT(et.id) AS transcripts,
          COUNT(e.id) FILTER (WHERE et.id IS NULL) AS missing_transcripts,
          MAX(e.publish_date)::date AS latest_episode,
          MAX(CASE WHEN et.id IS NOT NULL THEN e.publish_date END)::date AS latest_transcript
        FROM shows s
        LEFT JOIN episodes e ON e.show_id = s.id
        LEFT JOIN episode_transcripts et ON et.episode_id = e.id
        GROUP BY s.slug
        ORDER BY s.slug;
        """,
    )
    # Transcript-first shows get their missing episodes by date, so a transcript that is
    # simply not out yet (PUBLISHER_TRANSCRIPT_WAIT_DAYS) isn't a failure, and one the
    # publisher skipped is told apart from an import that stopped working
    # (PUBLISHER_GAP_FAIL_COUNT). Before the first of these, every daily run that saw
    # yesterday's AI Daily episode before its transcript reported "1 episode(s) missing
    # transcripts" and "lags by 1 days" as a FAIL (08-07, 08-24, ...).
    complete_slugs = [s for s, p in TRANSCRIPT_POLICIES.items() if p.get("mode") == "complete"]
    missing_dates: dict[str, list[date]] = {}
    short_skipped: dict[str, int] = {}
    for r in _rows(
        conn,
        """
        SELECT s.slug, e.publish_date::date AS publish_date,
               CASE WHEN e.raw_content LIKE '{%%'
                    THEN NULLIF(e.raw_content::jsonb ->> 'duration_seconds', '')::numeric END AS duration_seconds
        FROM episodes e
        JOIN shows s ON s.id = e.show_id
        LEFT JOIN episode_transcripts et ON et.episode_id = e.id
        WHERE et.id IS NULL AND s.slug = ANY(%s)
        """,
        [complete_slugs],
    ):
        seconds = r.get("duration_seconds")
        if seconds is not None and float(seconds) < MIN_TRANSCRIPT_EXPECTED_SECONDS:
            short_skipped[r["slug"]] = short_skipped.get(r["slug"], 0) + 1
            continue
        missing_dates.setdefault(r["slug"], []).append(r["publish_date"])
    today = _today()

    failures: list[str] = []
    warnings: list[str] = []
    details: list[str] = []

    for row in rows:
        slug = row["slug"]
        episodes = int(row["episodes"] or 0)
        transcripts = int(row["transcripts"] or 0)
        missing = int(row["missing_transcripts"] or 0)
        coverage = (transcripts / episodes) if episodes else 1.0
        lag_days = _date_lag_days(row["latest_episode"], row["latest_transcript"])
        policy = TRANSCRIPT_POLICIES.get(slug, {"mode": "latest", "max_latest_lag_days": 30})
        cfg = SHOWS.get(slug)
        from_publisher = bool(getattr(cfg, "transcript_source", None))
        grace = (
            PUBLISHER_TRANSCRIPT_WAIT_DAYS if from_publisher
            else getattr(cfg, "feed_grace_days", DEFAULT_FEED_GRACE_DAYS)
        )

        if policy["mode"] == "none":
            details.append(f"{slug}: show-notes based — no transcripts expected (skipped)")
            continue

        if episodes == 0:
            # New/curated show before its first ingest: nothing to measure yet.
            # Without this, complete-mode shows fail "cannot compare dates" daily.
            details.append(f"{slug}: no episodes yet (skipped)")
            continue

        detail = (
            f"{slug}: {transcripts}/{episodes} transcripts "
            f"({coverage:.1%}), latest_episode={row['latest_episode']}, "
            f"latest_transcript={row['latest_transcript']}"
        )
        details.append(detail)

        # Transcript-first shows ('complete'): a missing/lagging transcript is a real
        # failure. Music shows ('latest'): transcripts aren't load-bearing (matched from
        # website song data), so the same gap is only a warning — never page on it.
        is_strict = policy["mode"] == "complete"
        bucket = failures if is_strict else warnings

        if short_skipped.get(slug):
            details.append(f"{slug}: {short_skipped[slug]} short episode(s) under "
                           f"{MIN_TRANSCRIPT_EXPECTED_SECONDS // 60} minutes have no transcript (none expected)")
        missing_expected = missing_dates.get(slug, [])
        if is_strict and missing_expected:
            cutoff = today - timedelta(days=grace)
            given_up = today - timedelta(days=TRANSCRIPT_FAIL_WINDOW_DAYS)
            overdue = [d for d in missing_expected if d and given_up <= d < cutoff]
            stale = [d for d in missing_expected if d and d < given_up]
            pending = len(missing_expected) - len(overdue) - len(stale)
            # The publisher's gaps: past the wait, but a later episode's transcript came
            # through the same reader (PUBLISHER_GAP_FAIL_COUNT says why that's a warning).
            latest_transcript = row["latest_transcript"]
            skipped = sorted(
                d for d in overdue
                if from_publisher and latest_transcript and d < latest_transcript
            )
            overdue = [d for d in overdue if d not in skipped]
            if skipped and len(skipped) < PUBLISHER_GAP_FAIL_COUNT:
                warnings.append(
                    f"{slug}: {len(skipped)} episode(s) past the {grace}-day wait have no transcript "
                    f"though later episodes' arrived (oldest {skipped[0]}): the publisher hasn't "
                    f"posted them; the import is working, and extraction uses the show notes after "
                    f"a week"
                )
            elif skipped:
                failures.append(
                    f"{slug}: {len(skipped)} episodes in {TRANSCRIPT_FAIL_WINDOW_DAYS} days have no "
                    f"transcript while later ones arrived (oldest {skipped[0]}): more than a "
                    f"publisher's occasional skip, so check whether the reader misses a kind of page"
                )
            if overdue:
                failures.append(
                    f"{slug}: {len(overdue)} episode(s) missing transcripts past the "
                    f"{grace}-day window (oldest {min(overdue)})"
                    + (f"; {pending} newer still pending" if pending else "")
                )
            elif pending:
                details.append(
                    f"{slug}: {pending} recent episode(s) awaiting transcripts inside the "
                    f"{grace}-day window"
                )
            if stale:
                warnings.append(
                    f"{slug}: {len(stale)} episode(s) older than {TRANSCRIPT_FAIL_WINDOW_DAYS} days never got a "
                    f"transcript (oldest {min(stale)}); they were extracted from show notes"
                )

        # The newest-transcript lag is only judged for the 'latest' shows. A 'complete'
        # show is judged episode by episode above, which knows which episodes expect no
        # transcript (short recaps) and which are still inside the grace window; the lag
        # can't, so a weekend of recaps plus Monday's not-yet transcript read as a 3-day
        # lag and failed (PR #85 review).
        if not is_strict:
            max_lag = int(policy.get("max_latest_lag_days", 30))
            if lag_days is None:
                bucket.append(f"{slug}: cannot compare latest episode/transcript dates")
            elif lag_days > max_lag:
                bucket.append(f"{slug}: latest transcript lags latest episode by {lag_days} days")

        min_coverage = policy.get("min_coverage")
        if min_coverage is not None and coverage < float(min_coverage):
            warnings.append(
                f"{slug}: transcript coverage {coverage:.1%} is below policy {float(min_coverage):.1%}"
            )

    status = "fail" if failures else ("warn" if warnings else "pass")
    summary = "Transcript coverage matches each show's current policy." if status == "pass" else (
        f"{len(failures)} failure(s), {len(warnings)} warning(s) in transcript coverage."
    )
    return CheckResult(
        "transcript_coverage_by_show", status, summary, failures + warnings + details, failures
    )


def check_episode_freshness(conn) -> CheckResult:
    """Flag shows whose newest episode is older than their staleness threshold —
    catches a feed/import that silently stopped (e.g. AI Daily's 17-day drift).
    (Sending this to Slack lives in the scheduled workflow; it needs the
    SLACK_WEBHOOK_URL secret — deferred. This check is the detector.)
    """
    rows = _rows(
        conn,
        """
        SELECT
          s.slug,
          MAX(e.publish_date)::date AS latest_episode,
          (CURRENT_DATE - MAX(e.publish_date)::date) AS days_since
        FROM shows s
        JOIN episodes e ON e.show_id = s.id
        GROUP BY s.slug
        ORDER BY s.slug;
        """,
    )
    failures: list[str] = []
    details: list[str] = []
    curated = curated_show_slugs()
    ended = ended_show_slugs()
    not_collected = not_collected_show_slugs()
    for row in rows:
        slug = row["slug"]
        if slug in not_collected:
            details.append(
                f"{slug}: not collected since {SHOWS[slug].collected_until} — staleness not applicable (skipped)"
            )
            continue
        if slug in curated:
            # Curated sources have no publishing cadence — "stale" just means Kevin
            # hasn't pulled anything lately, which is his call, not a pipeline failure.
            details.append(f"{slug}: curated source — staleness not applicable (skipped)")
            continue
        if slug in ended:
            # A concluded show is permanently stale. Failing on it every run forever
            # is the fastest way to teach ourselves to ignore this alert.
            details.append(
                f"{slug}: show ended {SHOWS[slug].ended_on} — staleness not applicable (skipped)"
            )
            continue
        days_since = row["days_since"]
        threshold = STALENESS_MAX_DAYS.get(slug, DEFAULT_STALENESS_MAX_DAYS)
        details.append(
            f"{slug}: latest_episode={row['latest_episode']} "
            f"({days_since}d ago, threshold {threshold}d)"
        )
        if days_since is not None and days_since > threshold:
            failures.append(
                f"{slug}: no new episode in {days_since} days (threshold {threshold}d)"
            )
    status = "fail" if failures else "pass"
    summary = (
        "Every show has a recent episode within its freshness threshold."
        if status == "pass"
        else f"{len(failures)} show(s) stale (no recent episodes)."
    )
    return CheckResult("episode_freshness_by_show", status, summary, failures + details, failures)


# ── Music shows: has the show stopped ACQUIRING songs? ──────────────────────────────
#
# episode_freshness_by_show and import_caught_up_to_feed both watch EPISODES, and both
# were green throughout the outage this check exists to catch: TAL's website scrape
# stopped producing song rows in January 2026, every Monday run reported success, and
# nobody found out for eight months (NOW.md's accepted gap, 2026-09-04). Episodes kept
# arriving and kept being imported — the songs simply stopped, and nothing watched that.
#
# The signal is NOT "an episode with zero songs". Measured against live Neon 2026-09-04:
# 213 of TAL's 904 episodes hold no songs and most are archive episodes with no music
# credits at all, and SOP's recent songless rows are mostly DUPLICATE episode rows whose
# twin carries the songs (id 3019 2026-02-10 has 0, id 2870 2026-02-12 has 17, same
# title). One songless episode is normal. A show that has stopped acquiring songs while
# episodes keep arriving is not.
#
# So the check anchors on the newest episode that HAS songs, and asks two questions that
# must BOTH be true before it fires:
#   - how long since then (days), and
#   - how many episodes have arrived since then with none (the streak).
# The episode count is what keeps a show merely ON BREAK from tripping this — no new
# episodes means no streak, and "the show went quiet" is episode_freshness_by_show's
# question, not this one. The day window is what keeps a BURST from tripping it — SOP
# published three episodes in three days in June 2026.
#
# THRESHOLDS, measured 2026-09-04 by backtesting both rules over every SOP and TAL
# episode in Neon. The honest era for this is "since the first song row was ever
# written" (2025-12-19): every song predating that arrived in one December-2025
# backfill, so the songless runs before it are backfill gaps, not live behaviour.
#   - SOP's worst LIVE songless run: 3 rows / 14 days (peaking 2026-02-10) — and only
#     TWO of those are distinct episodes: ids 1384 and 2871 share a title ("Does humor
#     belong in music?"), plus 3019.
#   - TAL pre-outage (2024-01-01 → 2025-12-31): longest run 1 episode. Its longest gap
#     between song-bearing episodes was 42 days — a publishing break, streak 1.
#   - FAIL (3 episodes AND 21 days) fires ZERO times on SOP's live era and zero times on
#     TAL pre-2026. On TAL's real outage it first becomes true 2026-02-22 — six weeks in,
#     instead of never.
#   - WARN (2 episodes AND 14 days) fires ONCE on SOP's live era, on that same run of
#     three rows (two real episodes plus a duplicate) — worth a glance, and a warn
#     neither Slacks nor exits non-zero (only failures do, see main()).
#
# The streak counts ROWS, not distinct titles, and that is deliberate. Deduping by title
# inside the predicate was checked day by day on 2026-09-04: SOP's verdict is identical
# on all 260 days either way, and on TAL dedup only ever pushes a REAL alarm later. So
# the predicate keeps rows and the detail line is honest about what it counted — loosen
# the sentence, never the test.
#
# BOTH axes are load-bearing, and each one is what stops the other's false positive:
# SOP's Feb-2026 run met the episode threshold (3) but not the day one (14 < 21); TAL's
# 42-day 2024 break met the day threshold but not the episode one.
#
# Deliberately NOT derived from STALENESS_MAX_DAYS or ShowConfig.feed_grace_days. Those
# size "when should the next EPISODE have arrived"; this sizes "how long may a working
# scraper go without producing a song", which is a different quantity that happens to be
# in the same units. Coupling them would move this alarm silently the next time someone
# tunes a staleness threshold.
MUSIC_SILENCE_FAIL_EPISODES = 3
MUSIC_SILENCE_FAIL_DAYS = 21
MUSIC_SILENCE_WARN_EPISODES = 2
MUSIC_SILENCE_WARN_DAYS = 14

# The music shows are exactly the ones whose songs become a Spotify playlist. Derived
# from show_config rather than listed here so onboarding a third music show cannot
# silently leave it unwatched — and so this never hardcodes two playlist ids.
MUSIC_SILENCE_SHOWS: tuple[str, ...] = tuple(
    sorted(cfg.slug for cfg in shows_with_spotify())
)

# Per show: the newest episode we hold, the newest one that HAS songs, and when a song
# row was last written at all. The last one is diagnostic, not a threshold: it separates
# "the scraper writes nothing" (TAL — last song row 2026-01-13) from "the scraper writes,
# but only for episodes we already had", which are different repairs.
_MUSIC_SILENCE_AGGREGATE_SQL = """
    SELECT s.slug,
           MAX(e.publish_date)::date AS newest_episode,
           MIN(e.publish_date)::date AS oldest_episode,
           MAX(e.publish_date) FILTER (
             WHERE EXISTS (SELECT 1 FROM songs g WHERE g.episode_id = e.id)
           )::date AS newest_with_songs,
           (SELECT MAX(g.created_at)::date
              FROM songs g
              JOIN episodes e2 ON e2.id = g.episode_id
             WHERE e2.show_id = s.id) AS last_song_written
    FROM shows s
    JOIN episodes e ON e.show_id = s.id
    WHERE s.slug = ANY(%s)
      AND e.publish_date IS NOT NULL
    GROUP BY s.id, s.slug
    ORDER BY s.slug;
"""

# The episodes IN the streak, as rows rather than a count, so the FAIL can name them —
# "13 episodes since" is not something a person can act on without first writing this
# query themselves (the rule PR #44 set for every FAIL in this file).
#
# A show that has NEVER had a song has no anchor, so every dated episode counts. That is
# the honest reading: a music show whose scraper has never produced a row is broken, and
# it clears itself the moment one song lands.
_MUSIC_SILENCE_STREAK_SQL = """
    WITH anchor AS (
      SELECT s.id AS show_id, s.slug,
             MAX(e.publish_date) FILTER (
               WHERE EXISTS (SELECT 1 FROM songs g WHERE g.episode_id = e.id)
             ) AS newest_with_songs
      FROM shows s
      JOIN episodes e ON e.show_id = s.id
      WHERE s.slug = ANY(%s)
        AND e.publish_date IS NOT NULL
      GROUP BY s.id, s.slug
    )
    SELECT a.slug, e.id, e.publish_date::date AS publish_date, e.title
    FROM anchor a
    JOIN episodes e ON e.show_id = a.show_id
    WHERE e.publish_date IS NOT NULL
      AND (a.newest_with_songs IS NULL OR e.publish_date > a.newest_with_songs)
    ORDER BY a.slug, e.publish_date, e.id;
"""


def check_music_songs_still_arriving(conn) -> CheckResult:
    """Is each music show still ACQUIRING songs, or has its scrape gone quiet?

    The failure this catches is a music pipeline that runs, exits 0, and produces
    nothing — which is indistinguishable from a quiet week unless something compares
    songs against the episodes that kept arriving. See the block comment above for the
    thresholds and the measurements behind them.
    """
    slugs = list(MUSIC_SILENCE_SHOWS)
    aggregates = {row["slug"]: row for row in _rows(conn, _MUSIC_SILENCE_AGGREGATE_SQL, [slugs])}
    streaks: dict[str, list[dict[str, Any]]] = {}
    for row in _rows(conn, _MUSIC_SILENCE_STREAK_SQL, [slugs]):
        streaks.setdefault(row["slug"], []).append(row)

    today = _today()
    ended = ended_show_slugs()
    failures: list[str] = []
    warnings: list[str] = []
    details: list[str] = []

    for slug in MUSIC_SILENCE_SHOWS:
        if slug in ended:
            # A concluded show can never acquire another song. Failing on it every run
            # forever is how this alert stops meaning anything — same reasoning as
            # check_episode_freshness, and stated here rather than filtered out of
            # MUSIC_SILENCE_SHOWS so the report says WHY the show is not judged.
            details.append(
                f"{slug}: show ended {SHOWS[slug].ended_on} — song acquisition not "
                "applicable (skipped)"
            )
            continue
        row = aggregates.get(slug)
        if row is None:
            # No dated episodes at all: a newly configured show before its first import.
            # Nothing to measure yet, and a check that fails on an empty show fails on
            # the day it is onboarded.
            details.append(f"{slug}: no dated episodes yet (skipped)")
            continue

        anchor = row["newest_with_songs"]
        # No anchor = no song has ever landed, so the show's own oldest episode is the
        # only honest "since". Both are dates from the same query, and the query cannot
        # return a row without at least one non-null publish_date.
        reference = anchor or row["oldest_episode"]
        stalled = streaks.get(slug, [])
        streak = len(stalled)
        days = (today - reference).days if reference else None
        written = row["last_song_written"]

        if days is None:
            details.append(f"{slug}: no dated episodes to measure against (skipped)")
            continue

        anchor_text = (
            f"newest episode with songs {anchor}"
            if anchor
            else f"NO song has ever been acquired (oldest episode {row['oldest_episode']})"
        )
        written_text = f"last song row written {written}" if written else "no song rows at all"
        named = _name_some(
            [f"ep {r['id']} ({r['publish_date']})" for r in stalled]
        )

        if streak >= MUSIC_SILENCE_FAIL_EPISODES and days >= MUSIC_SILENCE_FAIL_DAYS:
            failures.append(
                f"{slug}: NO NEW SONGS in {days} days — {anchor_text}, "
                f"{streak} episode row(s) published since with none "
                f"(duplicate titles counted; {written_text})"
                + named
            )
        elif streak >= MUSIC_SILENCE_WARN_EPISODES and days >= MUSIC_SILENCE_WARN_DAYS:
            warnings.append(
                f"{slug}: no new songs in {days} days — {anchor_text}, "
                f"{streak} episode row(s) published since with none "
                f"(duplicate titles counted; {written_text})"
                + named
            )
        else:
            details.append(
                f"{slug}: songs current — {anchor_text} ({days}d ago), "
                f"{streak} episode row(s) since with none"
            )

    if failures:
        status = "fail"
        summary = (
            f"{len(failures)} music show(s) have stopped acquiring songs: "
            + ", ".join(f.split(":", 1)[0] for f in failures)
            + "."
        )
    elif warnings:
        status = "warn"
        summary = (
            f"{len(warnings)} music show(s) may have stopped acquiring songs: "
            + ", ".join(w.split(":", 1)[0] for w in warnings)
            + "."
        )
    else:
        status = "pass"
        summary = "Every music show is still acquiring songs."
    return CheckResult(
        "music_songs_still_arriving", status, summary, failures + warnings + details, failures
    )


def _entity_update_overdue(
    waiting: timedelta,
    since_sync: Optional[timedelta] = None,
    sync_status: Optional[str] = None,
    max_lag_days: int = NOTION_SYNC_MAX_LAG_DAYS,
) -> bool:
    """Has the Notion sync stopped reaching this entity (one with an unsynced update)?

    Two ways to be sure, and they cover each other's blind spot:
    - the update has WAITED past the window. The daily sync picks up any entity whose
      updated_at is newer than its notion_synced_at, so an update younger than the
      window is the system working, however long ago the entity was last synced.
    - the sync has TRIED and FAILED on it, and its last good sync is older than the
      window. Needed because every new mention of an entity bumps its updated_at
      (load_entity_batch.upsert_entity), so an entity mentioned daily never has an
      update older than a day — the first rule alone would never see its sync failing.

    The intervals are computed by Postgres (`now() - updated_at`), not here: the columns
    are timestamp WITHOUT time zone, so comparing them with an aware datetime in Python
    raises TypeError — which would take down every remaining check in the run.
    """
    window = timedelta(days=max_lag_days)
    if waiting > window:
        return True
    return sync_status == "failed" and since_sync is not None and since_sync > window


def check_notion_sync_freshness(conn) -> CheckResult:
    """Notion is a DESTINATION — a green pipeline run proves data reached Neon, not Notion.

    Two drift detectors, both age-gated to NOTION_SYNC_MAX_LAG_DAYS so same-day work
    (synced later in the same run) never false-positives:
    - transcripts: rows for TRANSCRIPT_NOTION_SHOWS still missing a Notion page id
      (empty transcripts excluded — they're never marked synced by design and belong
      to check_transcript_coverage)
    - entities: rows synced once but whose updates stopped propagating
    Lingering 'failed' entity syncs are a WARN until the entity has gone unsynced past
    the window, then part of the FAIL (see _entity_update_overdue). sync_notion's
    >10%-per-run warning rides along in the run's announcement only when there is one,
    so this check is what makes a sync that keeps failing loud.
    """
    transcript_rows = _rows(
        conn,
        """
        SELECT s.slug, COUNT(*) AS unsynced, MIN(et.created_at)::date AS oldest
        FROM episode_transcripts et
        JOIN episodes ep ON ep.id = et.episode_id
        JOIN shows s ON s.id = ep.show_id
        WHERE s.slug = ANY(%s)
          AND et.transcript_text IS NOT NULL AND BTRIM(et.transcript_text) <> ''
          AND et.notion_transcript_page_id IS NULL
          AND et.created_at < now() - make_interval(days => %s)
        GROUP BY s.slug
        ORDER BY s.slug;
        """,
        # Watch BOTH full-text mirrors: the Transcripts DB and the Blog Posts DB.
        [list(TRANSCRIPT_NOTION_SHOWS + BLOG_NOTION_SHOWS), NOTION_SYNC_MAX_LAG_DAYS],
    )
    # Rows, so the FAIL can name the entities (4f) — "12 entity page(s) have Neon
    # updates that never reached Notion" is not something a person can act on without
    # first writing this query themselves.
    #
    # Every entity whose latest update hasn't reached Notion yet, with how long that
    # update has waited and how long since its last good sync, by the database's own
    # clock; _entity_update_overdue then keeps the ones the sync has stopped reaching. Until 2026-09-23 the window lived in this WHERE as
    # `notion_synced_at < updated_at - 2 days`, which measures the gap between the
    # last sync and the update, never how long the update has been waiting. An entity
    # last synced a week ago and updated one second ago failed at once — and on Mondays
    # the curated intake updates entities in the same minute this check runs, so
    # 09-14 and 09-21 went red for pages that reached Notion half an hour later.
    pending_entity_rows = _rows(
        conn,
        """
        SELECT id, canonical_name, now() - updated_at AS waiting,
               now() - notion_synced_at AS since_sync, notion_sync_status AS sync_status
        FROM ai_entities
        WHERE notion_page_id IS NOT NULL
          AND notion_synced_at < updated_at
        ORDER BY id;
        """,
    )
    stale_entity_rows = [
        r for r in pending_entity_rows
        if _entity_update_overdue(r["waiting"], r.get("since_sync"), r.get("sync_status"))
    ]
    stale_entities = len(stale_entity_rows)
    # Entities whose Notion page could never be CREATED: no page id, and the sync's last
    # attempt at them failed. The stale-entity query above can't see these (it needs a
    # page), and sync_notion exits 0 on per-row failures, so without this a Notion change
    # that rejects every new page would be silent run after run (review finding
    # 2026-09-23 — its per-run >10% warning used to post directly and now rides along).
    # The sync retries creates every day, so a one-off API blip clears itself next run.
    # A failed create stays a failure until the entity has a page or is EXPLICITLY
    # ineligible — it has no mentions left at all (a replaced batch can take them all
    # away), so sync_notion will never select it again. Age alone never resolves it
    # (review, 2026-09-24): a sync that stopped retrying must not turn into a recovery.
    # Known limit: an entity whose mentions drop below its group's threshold without
    # reaching zero keeps failing here; that needs a human look at the entity anyway.
    failed_create_rows = [
        r for r in _rows(
            conn,
            """
            SELECT id, canonical_name, notion_sync_attempt_at::date AS last_try,
                   EXISTS (SELECT 1 FROM ai_mentions m WHERE m.entity_id = ai_entities.id)
                     AS has_mentions
            FROM ai_entities
            WHERE notion_page_id IS NULL
              AND notion_sync_status = 'failed'
            ORDER BY id;
            """,
        )
        if r.get("has_mentions", True)
    ]
    failed_entities = int(
        _one(
            conn,
            "SELECT COUNT(*) AS count FROM ai_entities WHERE notion_sync_status = 'failed';",
        ).get("count")
        or 0
    )

    failures: list[str] = []
    warnings: list[str] = []
    for row in transcript_rows:
        failures.append(
            f"{row['slug']}: {row['unsynced']} transcript(s) unsynced to Notion "
            f"for >{NOTION_SYNC_MAX_LAG_DAYS}d (oldest {row['oldest']})"
        )
    if stale_entities:
        failures.append(
            f"{stale_entities} entity page(s) with Neon updates the Notion sync hasn't "
            f"delivered in >{NOTION_SYNC_MAX_LAG_DAYS}d"
            + _name_some(
                [f"{r['canonical_name']} ({r['id']})" for r in stale_entity_rows]
            )
        )
    if failed_create_rows:
        tries = [r["last_try"] for r in failed_create_rows if r.get("last_try")]
        failures.append(
            f"{len(failed_create_rows)} entity(ies) whose Notion page could not be created "
            f"(last tried {max(tries) if tries else 'unknown'})"
            + _name_some([f"{r['canonical_name']} ({r['id']})" for r in failed_create_rows])
        )
    if failed_entities:
        warnings.append(f"{failed_entities} entity(ies) lingering in notion_sync_status='failed'")

    status = "fail" if failures else ("warn" if warnings else "pass")
    summary = (
        "Notion mirrors (transcripts + entities) are keeping up with Neon."
        if status == "pass"
        else f"{len(failures)} Notion sync drift failure(s), {len(warnings)} warning(s)."
    )
    return CheckResult("notion_sync_freshness", status, summary, failures + warnings, failures)


def _held_episodes_by_show(conn, slugs: set[str] | None = None) -> dict[str, HeldEpisodes]:
    """Every episode we hold, per show, in the forms the feed check compares against.

    One round trip, and deliberately UNBOUNDED BY DATE (~4,300 rows fleet-wide on
    2026-09-03). A rolling date window is the obvious optimisation and it is a trap:
    Culture Gabfest ended 2026-07-01 and its RSS still serves 15 pre-July episodes, so
    any window that eventually excludes them would report the whole show as missing.
    Bound it by SHOW instead — which is what `slugs` does, so the music workflow's
    per-show run reads one show's rows rather than the fleet's.

    LEFT JOIN, and no `url IS NOT NULL` filter, so `latest` stays exactly the
    MAX(publish_date) the old query returned (a show with no episodes still gets an
    entry, and a row with a NULL url still counts toward the date shown in Slack).
    """
    where, params = "", ()
    if slugs:
        where, params = "WHERE s.slug = ANY(%s)", (sorted(slugs),)
    rows = _rows(
        conn,
        f"""
        SELECT s.slug, e.id, e.url, e.title, e.publish_date::date AS publish_date,
               CASE WHEN e.raw_content LIKE '{{%%' THEN e.raw_content::jsonb ->> 'guid' END AS raw_guid
        FROM shows s LEFT JOIN episodes e ON e.show_id = s.id
        {where}
        """,
        params,
    )
    from scrapers.rss.import_feed import HeldEpisode

    held: dict[str, HeldEpisodes] = {}
    for row in rows:
        entry = held.setdefault(row["slug"], HeldEpisodes(urls=set(), title_dates=set()))
        url, title, published = row.get("url"), row.get("title"), row.get("publish_date")
        if url:
            entry.urls.add(url)
        if title and published:
            entry.title_dates.add((title.strip().lower(), published))
        if published and (entry.latest is None or published > entry.latest):
            entry.latest = published
        if row.get("id") is not None:
            entry.rows.append(HeldEpisode(id=int(row["id"]), url=url, raw_guid=row.get("raw_guid"),
                                          title=title or "", publish_date=published, has_transcript=True))
    return held


def _importing_workflow(cfg) -> str:
    """Which workflow imports this show, for a backstop failure to point at. Music shows
    (the ones with a Spotify playlist) import in pipeline.yml; every other podcast in
    entities.yml."""
    return "pipeline.yml" if getattr(cfg, "spotify_playlist_id", None) else "entities.yml"


def check_import_caught_up(
    conn, slugs: Iterable[str] | None = None, owned: Iterable[str] | None = None
) -> CheckResult:
    """SECOND-SOURCE freshness: is our import behind each show's REAL feed?

    episode_freshness_by_show only knows "days since OUR latest", which can't tell a show
    on break from an import that silently broke. This asks each show's own feed (via
    feed_check) which episodes it has, and compares that to what we hold. A feed
    we can't reach is reported, not failed (don't cry wolf on a flaky feed); a confirmed
    BEHIND is a real, actionable failure.

    Two comparisons, chosen per show by ShowConfig.episode_identity:
      - BY IDENTITY where the feed's episode ids are the ids we store (every show but
        SOP). A set difference, so it sees a hole in the MIDDLE of a series — which
        MAX(publish_date) never could — and a re-dated episode we hold is a non-event,
        because identity doesn't move when a date does (the TAL false BEHIND, DEVLOG
        2026-09-01). That last part holds for rows carrying the show's own identity url;
        a row still held under a LEGACY url matches only by title+date and is not immune
        to a re-date — deliberately, and with the reasoning, in _feed_episode_is_held.
      - BY DATE for SOP, whose rows come from its website scraper while its feed is only
        the second source, so there is no id to compare.

    `slugs` narrows the check to specific shows. The music workflow passes the one show
    it just ran, so a single feed download proves that run actually discovered something,
    without paying for a feed call per show on every music run.

    A missing episode only counts as BEHIND once it is older than the show's
    feed_grace_days (see show_config) — newer ones are reported as pending. Without
    that, this check fired on nearly every August-2026 run for SOP, whose Tuesday
    episode simply hadn't met its Wednesday import yet.

    `owned` names the shows the CALLING run imports (None = all of them, the CLI
    default and pipeline.yml's scoped call). Any other show is judged as a backstop: it
    fails only once a missing episode is FEED_BACKSTOP_EXTRA_DAYS past its own window,
    and the failure says which workflow should have caught it. The daily entities run
    passes its own shows, so a music show's normal wait is pipeline.yml's to judge.
    """
    wanted = set(slugs) if slugs is not None else None
    owned_set = set(owned) if owned is not None else None
    held_by_show = _held_episodes_by_show(conn, wanted)
    failures: list[str] = []
    warnings: list[str] = []
    details: list[str] = []
    # A slug that isn't a show checks nothing and would otherwise report "Every show's
    # import is caught up" with an empty detail list — a green nobody earned, from a
    # typo or a renamed show. pipeline.yml runs this --strict to prove the run it just
    # did discovered something, so a silent pass there is the exact failure this check
    # exists to prevent.
    # An EMPTY scope is the same silent green by another route (`--shows " "` parses to
    # nothing), so it is named too rather than reported as a clean run of zero shows.
    if wanted is not None and not wanted:
        failures.append("no show slugs to check — the scope given was empty")
    unknown = sorted(wanted - set(SHOWS)) if wanted else []
    if unknown:
        failures.append(
            f"unknown show slug(s) {', '.join(unknown)} — nothing was checked for them "
            f"(known: {', '.join(sorted(SHOWS))})"
        )
    curated = curated_show_slugs()
    for slug, cfg in SHOWS.items():
        if wanted is not None and slug not in wanted:
            continue
        if slug in curated:
            # No feed to verify against — skipping avoids a permanent UNVERIFIED warn.
            details.append(f"{slug}: curated source — no feed second-source (skipped)")
            continue
        if cfg.collected_until is not None:
            # Its feed keeps publishing and nothing imports it any more, by choice.
            details.append(f"{slug}: not collected since {cfg.collected_until} — feed not compared (skipped)")
            continue
        held = held_by_show.get(slug) or HeldEpisodes(urls=set(), title_dates=set())
        latest = held.latest
        backstop = owned_set is not None and slug not in owned_set
        window = cfg.feed_grace_days + (FEED_BACKSTOP_EXTRA_DAYS if backstop else 0)
        # UNVERIFIED = None from either reader: couldn't get a trustworthy answer
        # (unreachable / error / empty). A persistent one means the second source itself
        # is broken — surface it as a WARN so it can't hide as a silent pass, without
        # crying wolf on a flaky run.
        if cfg.episode_identity:
            feed_episodes = feed_recent_episodes(cfg)
            if not feed_episodes:
                warnings.append(f"{slug}: feed UNVERIFIED — second source unreachable")
                continue
            # Some rows in this window carry a legacy url scheme and match only via the
            # title+date fallback (3 of TAL's 15 today — see _feed_episode_is_held).
            # Raising `limit` widens the window into older episodes, where more rows are
            # legacy-keyed and titles have had longer to be edited: a bigger window
            # bought with a softer identity. Deliberate or not at all.
            overdue_eps, pending_eps = split_missing_feed_episodes(feed_episodes, held, window)
            overdue = [ep.publish_date for ep in overdue_eps]
            pending = [ep.publish_date for ep in pending_eps]
            feed_latest = feed_episodes[0].publish_date
            everything_missing = len(overdue) + len(pending) == len(feed_episodes)
            # Name the episodes, not just a count: identity comparison knows exactly
            # WHICH ones are missing, and "BEHIND 3" alone leaves the reader to go find
            # out. Oldest first, so the list starts with the same episode the message's
            # "oldest missing" names; capped at 3 so a url-scheme change can't dump 15
            # titles into Slack.
            oldest_first = sorted(overdue_eps, key=lambda ep: ep.publish_date)
            named_missing = "; ".join(
                f"{ep.publish_date} {ep.title[:60]!r}" for ep in oldest_first[:3]
            )
            if len(oldest_first) > 3:
                named_missing += f"; +{len(oldest_first) - 3} more"
        else:
            # No comparable identity (SOP: its scraper writes the urls, its feed is only the
            # second source). Dates are all we can honestly compare — see
            # ShowConfig.episode_identity.
            feed_dates = feed_recent_dates(cfg)
            if not feed_dates:
                warnings.append(f"{slug}: feed UNVERIFIED — second source unreachable")
                continue
            overdue, pending = split_missing_feed_dates(feed_dates, latest, window)
            feed_latest = feed_dates[0]
            everything_missing = False  # a date compare cannot tell this apart
            named_missing = ""  # the feed's dates are all we have; no titles to name
        if overdue:
            # "Every one of them" is also the signature of an importer that changed its
            # url scheme, which would otherwise read as a catastrophic outage. Say both,
            # so the alert names what to check instead of just a number.
            scheme_hint = (
                " — EVERY recent feed episode is missing; check the importer, and whether"
                " the url scheme it writes still matches ShowConfig.episode_identity"
                if everything_missing
                else ""
            )
            owner_hint = (
                f" — this run doesn't import {slug}; {_importing_workflow(cfg)} does, and "
                "its own post-import check should have caught this. If it hasn't, check "
                "that the workflow is still being dispatched"
                if backstop
                else ""
            )
            failures.append(
                f"{slug}: BEHIND {len(overdue)} — feed at {feed_latest}, we have {latest} "
                f"(oldest missing {min(overdue)}, past the {window}-day "
                + ("backstop window" if backstop else "import window")
                + ")"
                + (f" — missing: {named_missing}" if named_missing else "")
                + scheme_hint
                + owner_hint
            )
        elif pending and backstop:
            # The owner's post-import check judges these; say so rather than pretend
            # they're all "inside the import window" when some may be past it.
            details.append(
                f"{slug}: {len(pending)} feed episode(s) not held yet (feed at {feed_latest}, "
                f"we have {latest}) — judged by {_importing_workflow(cfg)} after its import; "
                f"this run only fails it past {window} days"
            )
        elif pending:
            details.append(
                f"{slug}: caught up ({latest}) — {len(pending)} feed episode(s) pending "
                f"inside the {cfg.feed_grace_days}-day import window (feed at {feed_latest})"
            )
        else:
            details.append(f"{slug}: caught up ({latest})")
    if failures:
        status, summary = "fail", f"{len(failures)} show(s) behind their feed (missing episodes)."
    elif warnings:
        status, summary = "warn", f"{len(warnings)} show(s) could not be verified against their feed."
    else:
        status, summary = "pass", "Every show's import is caught up to its feed."
    return CheckResult(
        "import_caught_up_to_feed", status, summary, failures + warnings + details, failures
    )


# Which shows a zero-mention `completed` run is an ALARM for, and how far back to look.
#
# Scoped, because this check is named for AI Daily and `ai_runs` now carries every
# entity/media show: unscoped, one anomaly from any of them — or a legacy row whose
# show_id the FK set to NULL — pinned a check about AI Daily permanently red. Windowed
# for the same reason in time: without one, a single old anomaly outlives every fix,
# which is exactly the "silence you can't tell from fine" this phase exists to remove.
# 30 days matches the sibling declared_empty_runs query in the same function.
#
# Kevin's call, 2026-09-03: ai-daily-brief only for now. Whether a zero-mention run on
# Hard Fork / PCHH / Gabfest should also wake someone is a real product question, not
# an implementer's, so widening is left as ONE LINE here rather than a rewrite. Rows
# with a NULL show_id are deliberately out of scope — they cannot be attributed to any
# show, so no show-scoped check can honestly claim them.
#
# Parameterized (unlike declared_empty_runs' literal INTERVAL two blocks down) for that
# same reason: this one is expected to change, that one is not.
ZERO_MENTION_RUN_SHOWS = ("ai-daily-brief",)
ZERO_MENTION_RUN_WINDOW_DAYS = 30


def check_ai_daily_extraction(conn) -> CheckResult:
    # Rows, not a COUNT: the count is len(rows) and the ids come along for free, so the
    # FAIL detail can name the episodes instead of only counting them (4f). The number
    # is unchanged by construction — episode_transcripts.episode_id is UNIQUE, so this
    # join could never return two rows for one episode and the old COUNT(*) FILTER was
    # already counting distinct episodes (verified against Neon, 2026-09-03).
    missing_rows = _rows(
        conn,
        """
        WITH ai_show AS (
          SELECT id FROM shows WHERE slug = 'ai-daily-brief'
        )
        SELECT ep.id, ep.publish_date::date AS publish_date
        FROM episodes ep
        JOIN ai_show s ON s.id = ep.show_id
        JOIN episode_transcripts et ON et.episode_id = ep.id
        -- A transcript that landed within the last few hours is simply waiting for its
        -- extraction (the daily run imports, then extracts ~3 minutes later). Any reader
        -- in that gap — the pulse did on 2026-09-01 — would otherwise report a phantom
        -- integrity issue. 6h is far past that gap and far short of the 1–2 day real
        -- holes this check caught on 2026-08-01.
        WHERE et.created_at < NOW() - INTERVAL '6 hours'
          -- An episode the extractor ran on and kept nothing for is a declared empty
          -- result (ai_runs.status = 'completed_empty', reasons in parameters), not a
          -- missing extraction. Counting it here would pin this check red forever.
          AND NOT EXISTS (
            SELECT 1 FROM ai_runs r
            WHERE r.status = 'completed_empty'
              AND r.parameters->'episodes' @> to_jsonb(ep.id)
          )
          AND NOT EXISTS (
            SELECT 1 FROM ai_mentions m WHERE m.episode_id = ep.id
          )
        ORDER BY ep.id;
        """,
    )
    missing_mentions = len(missing_rows)
    declared_empty_runs = int(
        _one(
            conn,
            """
            SELECT COUNT(*) AS count
            FROM ai_runs r
            WHERE r.status = 'completed_empty'
              AND r.created_at >= NOW() - INTERVAL '30 days';
            """,
        ).get("count")
        or 0
    )
    # Orphans only: transcript_id points at a transcript row that no longer exists.
    # The other shape of broken provenance — NULL transcript_id on an episode that HAS a
    # transcript — is the transcript race, and check_transcript_race_selfheal owns it. It
    # used to be counted here too, which meant one problem raised two alerts and neither
    # said whether the pipeline was already fixing it.
    orphan_rows = _rows(
        conn,
        """
        SELECT m.id, m.episode_id, m.transcript_id
        FROM ai_mentions m
        WHERE m.transcript_id IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM episode_transcripts et WHERE et.id = m.transcript_id)
        ORDER BY m.id;
        """,
    )
    orphan_transcript_mentions = len(orphan_rows)
    zero_mention_rows = _rows(
        conn,
        """
        SELECT r.id, r.batch_name
        FROM ai_runs r
        JOIN shows s ON s.id = r.show_id
        LEFT JOIN ai_mentions m ON m.run_id = r.id
        WHERE r.status = 'completed'
          AND s.slug = ANY(%s)
          AND r.created_at >= NOW() - make_interval(days => %s)
        GROUP BY r.id, r.batch_name
        HAVING COUNT(m.id) = 0
        ORDER BY r.id;
        """,
        [list(ZERO_MENTION_RUN_SHOWS), ZERO_MENTION_RUN_WINDOW_DAYS],
    )
    zero_mention_runs = len(zero_mention_rows)

    issue_count = missing_mentions + orphan_transcript_mentions + zero_mention_runs
    details = []
    if missing_mentions:
        details.append(
            f"AI Daily episodes transcripted >6h ago without mentions: {missing_mentions}"
            + _name_some([f"ep {r['id']} ({r['publish_date']})" for r in missing_rows])
        )
    if orphan_transcript_mentions:
        details.append(
            f"AI mentions pointing at a deleted transcript: {orphan_transcript_mentions}"
            + _name_some(
                [f"mention {r['id']} (ep {r['episode_id']})" for r in orphan_rows]
            )
        )
    if zero_mention_runs:
        details.append(
            f"completed AI runs with zero mentions: {zero_mention_runs}"
            + _name_some(
                [f"run {r['id']} ({r['batch_name']})" for r in zero_mention_rows]
            )
        )
    if declared_empty_runs:
        # Informational — a declared empty result is an answer, not an issue. Listed so
        # a sudden run of them (a broken prompt, a filter that eats everything) is
        # visible without turning the check red.
        details.append(
            f"batches declared empty after extraction in the last 30 days: {declared_empty_runs} "
            f"(ai_runs.status = 'completed_empty'; reasons in parameters.dropped)"
        )

    status = _status_from_count(issue_count)
    summary = "AI Daily transcripts, mentions, transcripts, and runs line up." if status == "pass" else (
        f"{issue_count} AI extraction integrity issue(s) found."
    )
    return CheckResult("ai_daily_extraction_integrity", status, summary, details)


# A batch load is pure DB work over a few episodes' worth of CSV rows — seconds in the
# healthy case. A single 'loading' row cannot legitimately be older than ONE attempt of
# the load step (run_script's 600s timeout), because each retry re-runs
# load_entity_batch with the same batch name and delete_existing_run wipes the previous
# attempt's row before inserting a fresh one. So 10 minutes is the edge of "still in
# flight" and 30 is three times past it: at that age the orchestrator process itself is
# gone, not merely slow.
AI_RUN_LOADING_WARN_MINUTES = 10
AI_RUN_LOADING_FAIL_MINUTES = 30


def check_ai_run_completeness(conn) -> CheckResult:
    """Did every 'completed' run load as many mentions as its CSV actually had?

    load_entity_batch records expected_mentions on the run row at load time, from the
    same mentions.csv it is about to read — evidence and comparison from one file, read
    once, in one process. A completed run whose live mention count disagrees with that
    number is unambiguously wrong, so this is a fail with no warn tier; a batch that is
    merely still in flight is 'loading', which the check below owns.

    The `? 'expected_mentions'` guard is load-bearing: 628 runs predating this field
    (2026-09-03) have no honest number to be judged against, and flagging them would
    turn the check red on rollout day for data written under a different contract.
    """
    rows = _rows(
        conn,
        """
        WITH run_counts AS (
          SELECT r.id AS run_id, s.slug, r.batch_name,
                 -- Cast only what is actually a whole number. A bare ::int on a
                 -- malformed value raises, which would take down the whole data_health
                 -- process over one bad row; NULL here keeps the row visible (IS
                 -- DISTINCT FROM below flags it) and contains the damage to one detail
                 -- line. The regex is not redundant with jsonb_typeof: 20.5 is a JSON
                 -- 'number' and ::int still raises on it. Bounded to 9 digits because
                 -- '^[0-9]+$' alone still admits 99999999999, which overflows int and
                 -- raises — the guard is only worth having if it is total.
                 CASE WHEN jsonb_typeof(r.parameters->'expected_mentions') = 'number'
                       AND r.parameters->>'expected_mentions' ~ '^[0-9]{1,9}$'
                      THEN (r.parameters->>'expected_mentions')::int END
                   AS expected_mentions,
                 COUNT(m.id) AS actual_mentions
          FROM ai_runs r
          JOIN shows s ON s.id = r.show_id
          LEFT JOIN ai_mentions m ON m.run_id = r.id
          WHERE r.status = 'completed'
            AND r.parameters ? 'expected_mentions'
          GROUP BY r.id, s.slug, r.batch_name, r.parameters
        )
        -- IS DISTINCT FROM, not <>: a row whose expected_mentions key exists but holds
        -- null is malformed, and plain <> would evaluate to NULL and quietly drop it —
        -- the silent-skip this check exists to prevent.
        SELECT * FROM run_counts
        WHERE actual_mentions IS DISTINCT FROM expected_mentions
        ORDER BY run_id;
        """,
    )
    if not rows:
        return CheckResult(
            "ai_run_completeness",
            "pass",
            "Every completed AI run loaded as many mentions as its CSV had.",
            [],
        )
    details = [
        f"{r['slug']} run {r['run_id']} ({r['batch_name']}): "
        + (
            f"expected {r['expected_mentions']}, has {r['actual_mentions']}"
            if r["expected_mentions"] is not None
            else f"expected_mentions is not a number (malformed run row); "
                 f"has {r['actual_mentions']}"
        )
        for r in rows
    ]
    return CheckResult(
        "ai_run_completeness",
        "fail",
        f"{len(rows)} completed AI run(s) loaded a different number of mentions "
        "than their CSV had.",
        details,
    )


def check_ai_run_stuck_loading(conn) -> CheckResult:
    """Is a batch load stuck mid-transaction — a crash that never reached 'completed'?

    Mirrors check_transcript_race_selfheal's warn-then-fail-by-age shape. A 'loading'
    row seconds old is a batch in flight, which is the system working. One older than a
    single load attempt could possibly run has been abandoned, and its episodes are
    sitting with no mentions, waiting for the next run to re-extract them. started_at is
    the only honest age signal here — a loading row deliberately carries no completed_at.

    ONLY rows whose work is still undone count, and that clause is what keeps this check
    honest rather than permanently red. A retry deletes the previous attempt's row only
    when it re-runs under the SAME batch name, and the name is derived from the current
    unextracted set (run_new_episodes: `incremental-{first}-to-{last}`). So a crash on
    Monday followed by a new episode on Tuesday produces a DIFFERENT name: Tuesday's
    load succeeds, Monday's row is stranded forever, and an age-only check would fail
    every day after that — telling Kevin to re-run episodes that already loaded, on a
    daily --strict run that Slacks. Asking whether the batch's episodes still lack
    mentions answers the question the alert actually claims to answer, and it clears
    itself the moment the work is done by any route.

    If you ever test the CASE digit-guards here or in check_ai_run_completeness, drive
    them from a column or a set-returning function, never from a literal. Postgres folds
    constant expressions at PLAN time, so `CASE WHEN '9'x11 ~ ... THEN '9'x11::int END`
    raises before the CASE can guard anything, and the guard looks broken when it is
    not. Both real call sites are non-foldable — r.parameters is a column, and
    declared.episode_id comes from an SRF in FROM — so the guard genuinely runs in
    production (verified both shapes against Neon, 2026-09-03).
    """
    rows = _rows(
        conn,
        """
        SELECT r.id AS run_id, s.slug, r.batch_name,
               EXTRACT(EPOCH FROM (NOW() - r.started_at)) / 60 AS minutes_pending
        FROM ai_runs r
        JOIN shows s ON s.id = r.show_id
        WHERE r.status = 'loading'
          -- Still undone: not ONE episode this batch declared has any mention yet.
          -- All-undone rather than any-undone, deliberately: a batch that mixes loaded
          -- and unloaded episodes is unreachable through either orchestrator path
          -- (find_unextracted_episodes returns only mention-less episodes, and the
          -- self-heal path's delete clears the whole batch), and any-undone would need
          -- an extra clause to keep the empty-list case flagged.
          --
          -- Both guards below exist so one malformed run row cannot abort the entire
          -- health run: jsonb_array_elements_text raises on a scalar, so a present-but-
          -- null 'episodes' would take down every remaining check, and COALESCE does
          -- NOT catch that (-> returns jsonb null, not SQL NULL). A non-array, or an
          -- element that is not an int-sized integer, is therefore read as "nothing
          -- loaded yet", which flags the row for a human rather than hiding it or
          -- crashing. Nine digits, not '+', because an 11-digit element overflows int
          -- and raises — no real episode id is anywhere near that.
          AND NOT EXISTS (
              SELECT 1
              FROM jsonb_array_elements_text(
                       CASE WHEN jsonb_typeof(r.parameters->'episodes') = 'array'
                            THEN r.parameters->'episodes'
                            ELSE '[]'::jsonb END
                   ) AS declared(episode_id)
              JOIN ai_mentions m
                ON m.episode_id = CASE WHEN declared.episode_id ~ '^[0-9]{1,9}$'
                                       THEN declared.episode_id::int END
          )
        ORDER BY r.started_at;
        """,
    )
    if not rows:
        return CheckResult(
            "ai_run_stuck_loading",
            "pass",
            "No batch load is stuck mid-transaction.",
            [],
        )

    details = [
        f"{r['slug']} run {r['run_id']} ({r['batch_name']}): "
        f"{float(r['minutes_pending'] or 0):.0f}m in 'loading'"
        for r in rows
    ]
    oldest = max(float(r["minutes_pending"] or 0) for r in rows)
    if oldest > AI_RUN_LOADING_FAIL_MINUTES:
        stuck = [r for r in rows if float(r["minutes_pending"] or 0) > AI_RUN_LOADING_FAIL_MINUTES]
        # "N of M": details list every loading row, so a bare N would not add up.
        return CheckResult(
            "ai_run_stuck_loading",
            "fail",
            f"{len(stuck)} of {len(rows)} batch load(s) in 'loading' started more than "
            f"{AI_RUN_LOADING_FAIL_MINUTES} minutes ago — abandoned, not in progress; "
            "their episodes still have no mentions and need a re-run.",
            details,
        )
    if oldest > AI_RUN_LOADING_WARN_MINUTES:
        return CheckResult(
            "ai_run_stuck_loading",
            "warn",
            f"{len(rows)} batch load(s) in 'loading', the oldest {oldest:.0f}m in — "
            "past a single load attempt's timeout, so probably not still running.",
            details,
        )
    # A batch loading right now is the system working. Reporting it as a warning every
    # time the pulse overlaps the entities run is how an alert stops meaning anything.
    return CheckResult(
        "ai_run_stuck_loading",
        "pass",
        f"{len(rows)} batch load(s) in flight; none older than "
        f"{AI_RUN_LOADING_WARN_MINUTES} minutes.",
        details,
    )


def check_transcript_race_selfheal(conn) -> CheckResult:
    """Is the transcript-race self-heal keeping up?

    A pending episode is one whose mentions carry no transcript_id even though the episode
    has a transcript — extracted from show notes before the real text arrived. The pipeline
    re-extracts these on its own (run_new_episodes.step_self_heal_transcript_race), bounded
    per run, so a small pending count right after a transcript lands is the system working,
    not a fault.

    What deserves an alert is a queue that is not draining: an episode still pending days
    after its transcript arrived means the heal is failing or never running, and the check
    that only counted rows could never tell those apart.
    """
    rows = _rows(
        conn,
        """
        SELECT s.slug,
               m.episode_id,
               COUNT(*) AS mentions,
               MAX(et.created_at)::date AS transcript_arrived,
               (CURRENT_DATE - MAX(et.created_at)::date) AS days_pending
        FROM ai_mentions m
        JOIN episodes ep ON ep.id = m.episode_id
        JOIN shows s ON s.id = ep.show_id
        JOIN episode_transcripts et ON et.episode_id = m.episode_id
        WHERE m.transcript_id IS NULL
        GROUP BY s.slug, m.episode_id
        ORDER BY days_pending DESC, m.episode_id;
        """,
    )
    if not rows:
        return CheckResult(
            "transcript_race_selfheal",
            "pass",
            "No episodes are waiting to be re-extracted from a late transcript.",
            [],
        )

    stuck = [r for r in rows if int(r["days_pending"] or 0) > SELF_HEAL_MAX_PENDING_DAYS]
    details = [
        f"{r['slug']} ep {r['episode_id']}: {r['mentions']} show-notes mention(s), "
        f"transcript arrived {r['transcript_arrived']} ({r['days_pending']}d pending)"
        for r in rows
    ]
    if stuck:
        status = "fail"
        summary = (
            f"{len(stuck)} episode(s) still not re-extracted more than "
            f"{SELF_HEAL_MAX_PENDING_DAYS} days after their transcript arrived — "
            "the self-heal is not draining."
        )
    else:
        status = "warn"
        summary = (
            f"{len(rows)} episode(s) queued for self-heal re-extraction; "
            "the next pipeline run should clear them."
        )
    return CheckResult("transcript_race_selfheal", status, summary, details)


def check_ai_mention_fields(conn) -> CheckResult:
    # The offending rows themselves, not five counts: `bad_confidence=3` in a Slack
    # message gives nobody a way to find those three mentions (4f). Same predicates as
    # before, once per row instead of once per aggregate, so every count is unchanged —
    # including a row with two problems counting toward both, which is how issue_count
    # has always behaved. NULL confidence is still fine by design: only a present value
    # outside [0,1] is a fault, which is what lets the extractor write an honest NULL.
    bad_rows = _rows(
        conn,
        """
        SELECT id,
               (mention_text IS NULL OR BTRIM(mention_text) = '') AS missing_mention_text,
               (canonical_name IS NULL OR BTRIM(canonical_name) = '') AS missing_canonical_name,
               (context_snippet IS NULL OR BTRIM(context_snippet) = '') AS missing_context,
               (confidence IS NOT NULL AND (confidence < 0 OR confidence > 1)) AS bad_confidence,
               (mention_count < 1) AS bad_mention_count
        FROM ai_mentions
        WHERE mention_text IS NULL OR BTRIM(mention_text) = ''
           OR canonical_name IS NULL OR BTRIM(canonical_name) = ''
           OR context_snippet IS NULL OR BTRIM(context_snippet) = ''
           OR (confidence IS NOT NULL AND (confidence < 0 OR confidence > 1))
           OR mention_count < 1
        ORDER BY id;
        """,
    )
    details = []
    issue_count = 0
    for key in (
        "missing_mention_text",
        "missing_canonical_name",
        "missing_context",
        "bad_confidence",
        "bad_mention_count",
    ):
        ids = [str(r["id"]) for r in bad_rows if r[key]]
        issue_count += len(ids)
        if ids:
            details.append(f"{key}={len(ids)}" + _name_some(ids))

    status = _status_from_count(issue_count)
    summary = "AI mention required fields and numeric ranges are clean." if status == "pass" else (
        f"{issue_count} AI mention field issue(s) found."
    )
    return CheckResult("ai_mention_required_fields", status, summary, details)


# Share of a show's recent mentions that may be sponsor reads before it looks wrong.
# Measured 2026-09-02 over the 30-day window this check actually scans, with the retag
# applied: AI Daily 5.8% (21/360), Hard Fork 0% (0/33), PCHH 0% (0/121). 30% is ~5x the
# observed ceiling, so it fires on a real regime change (a roster parse that starts
# matching prose, a cue phrase that starts matching editorial speech) and not on a week
# with more ads than usual.
SPONSOR_SHARE_WARN_THRESHOLD = 0.30
SPONSOR_SHARE_WINDOW_DAYS = 30
# Below this many mentions the ratio is noise — three mentions, two of them ads, is 67%
# and means nothing. Shows with a quiet month are reported as "too few to judge".
SPONSOR_SHARE_MIN_MENTIONS = 20
# Podcasts only, and only those still publishing. Curated sources (blogs, saved
# articles) carry no ad reads by construction, and an ended show has no recent window —
# both would report a permanent, meaningless 0%. Derived from show_config rather than
# listed here so onboarding a podcast does not silently leave it unwatched.
SPONSOR_SHARE_SHOWS = {
    slug
    for slug, cfg in SHOWS.items()
    if cfg.has_ad_reads
    and cfg.extraction_type in {"entity_extraction", "media_extraction"}
    and slug not in ended_show_slugs()
}


def check_sponsor_share(conn) -> CheckResult:
    """What fraction of each tech show's recent mentions are tagged as sponsor reads.

    Two different failures show up here, which is why the thresholds are asymmetric.
    A HIGH share means the detector has started over-claiming — a roster entry parsed
    out of prose, or a cue phrase that matches ordinary speech — and that quietly caps
    real entities out of the rankings. A share of exactly 100% means the opposite kind
    of broken: nothing editorial got through at all, which is not a bad week, it is a
    pipeline that stopped working (the 2026-08-23 shape, where post-filters removed
    every candidate).

    Grace-window discipline, as elsewhere in this file: a show with too few recent
    mentions to form a meaningful ratio is reported, not judged. A quiet week must never
    turn into a red run.
    """
    rows = _rows(
        conn,
        """
        SELECT s.slug,
               COUNT(*) AS mentions,
               COUNT(*) FILTER (WHERE m.sponsor_source IS NOT NULL) AS ads
        FROM ai_mentions m
        JOIN episodes ep ON ep.id = m.episode_id
        JOIN shows s ON s.id = ep.show_id
        WHERE ep.publish_date >= CURRENT_DATE - make_interval(days => %s)
          AND s.slug = ANY(%s)
        GROUP BY s.slug
        ORDER BY s.slug;
        """,
        (SPONSOR_SHARE_WINDOW_DAYS, sorted(SPONSOR_SHARE_SHOWS)),
    )

    details: list[str] = []
    status = "pass"
    for row in rows:
        mentions = int(row["mentions"] or 0)
        ads = int(row["ads"] or 0)
        if mentions < SPONSOR_SHARE_MIN_MENTIONS:
            details.append(
                f"{row['slug']}: {mentions} mention(s) in {SPONSOR_SHARE_WINDOW_DAYS}d "
                f"— too few to judge"
            )
            continue
        share = ads / mentions
        if ads == mentions:
            status = "fail"
            details.append(
                f"{row['slug']}: ALL {mentions} recent mention(s) are sponsor reads — "
                f"no editorial content got through"
            )
        elif share > SPONSOR_SHARE_WARN_THRESHOLD:
            if status != "fail":
                status = "warn"
            details.append(
                f"{row['slug']}: {ads}/{mentions} ({share:.0%}) sponsor reads, over the "
                f"{SPONSOR_SHARE_WARN_THRESHOLD:.0%} threshold"
            )
        else:
            details.append(f"{row['slug']}: {ads}/{mentions} ({share:.0%}) sponsor reads")

    summary = {
        "pass": "Sponsor-read share is within range for every tech show.",
        "warn": "A tech show's sponsor-read share is above the expected range.",
        "fail": "A tech show has no editorial mentions at all in the recent window.",
    }[status]
    return CheckResult("sponsor_share", status, summary, details,
                       [d for d in details if "no editorial content got through" in d])


def check_possible_entity_alias_splits(conn) -> CheckResult:
    rows = _rows(
        conn,
        """
        SELECT
          entity_type,
          REGEXP_REPLACE(normalized_name, '[^a-z0-9]', '', 'g') AS compact_key,
          COALESCE(platform, '') AS platform_key,
          COUNT(*) AS entity_count,
          ARRAY_AGG(id ORDER BY id) AS entity_ids,
          ARRAY_AGG(canonical_name ORDER BY id) AS names
        FROM ai_entities
        GROUP BY entity_type, REGEXP_REPLACE(normalized_name, '[^a-z0-9]', '', 'g'), COALESCE(platform, '')
        HAVING COUNT(*) > 1
        ORDER BY entity_count DESC, entity_type, compact_key
        LIMIT 25;
        """,
    )
    details = [
        (
            f"{row['entity_type']} compact_key=`{row['compact_key']}` "
            f"ids={row['entity_ids']} names={row['names']}"
        )
        for row in rows
    ]
    status = _status_from_count(len(rows), warn_only=True)
    summary = "No likely entity alias splits found with compact matching." if status == "pass" else (
        f"{len(rows)} possible entity alias split(s) found."
    )
    return CheckResult("possible_entity_alias_splits", status, summary, details)


def check_optional_null_map(conn) -> CheckResult:
    columns = [
        "description_body",
        "episode_number",
        "audio_url",
        "image_url",
        "raw_content",
        "has_songs_discussed",
    ]
    selects = ", ".join(
        f"COUNT(*) FILTER (WHERE e.{column} IS NULL) AS {column}_nulls"
        for column in columns
    )
    rows = _rows(
        conn,
        f"""
        SELECT s.slug, COUNT(*) AS episodes, {selects}
        FROM shows s
        JOIN episodes e ON e.show_id = s.id
        GROUP BY s.slug
        ORDER BY s.slug;
        """,
    )
    details = [json.dumps(row, default=str) for row in rows]
    details.extend(f"{key}: {note}" for key, note in OPTIONAL_NULL_NOTES.items())
    return CheckResult(
        "optional_null_map",
        "pass",
        "Optional/null-prone episode fields mapped for human review.",
        details,
    )


def check_spotify_signin(today: date | None = None) -> Optional[CheckResult]:
    """Days left on the Spotify sign-in the music runs use, as its own check.

    Spotify ends a sign-in 180 days after it was made (since 2026-07-20). The pipeline
    step reads the date before its first token refresh drops it and leaves it for this
    step (common.record_spotify_signin), so this runs only in pipeline.yml's feed_check
    step: None anywhere else. Fails 21 days out, while the playlists still update, so
    its issue reaches whoever signs in again in time. Once the sign-in has ended the
    import step fails on its own with the fix in its words, a new message of its own.
    """
    found, due = recorded_spotify_signin()
    if not found:
        return None
    status, sentence = spotify_signin_status(due, today)
    return CheckResult("spotify_signin_countdown", status, sentence, [])


# The Cloudflare timer that starts every run (cloudflare-trigger/worker.js) holds a GitHub
# key and says on this page when GitHub last told it the key ends.
TRIGGER_HEALTH_URL = "https://list-maker-cron.kevinhg.workers.dev/health"
GITHUB_KEY_HOWTO = (
    "make a new one and paste it into Cloudflare, about two minutes on a phone: "
    "https://github.com/khglynn/list-maker/blob/main/cloudflare-trigger/README.md#renewing-the-github-key"
)


def _trigger_health(attempts: int = 3) -> dict[str, Any]:
    """The timer's health page. Asked again after a miss: one dropped request isn't news."""
    for attempt in range(1, attempts + 1):
        try:
            response = requests.get(TRIGGER_HEALTH_URL, timeout=10)
            response.raise_for_status()
            return response.json()
        except requests.RequestException:
            if attempt == attempts:
                raise
            time.sleep(5 * attempt)


def _github_key_due() -> date:
    """The UTC date the timer's GitHub key ends, or a ValueError saying why nobody knows.

    GitHub sends the date with every answer to a key that has one, as "2027-01-20 06:00:00
    UTC" or with an offset instead ("-0600"); the timer passes it on as it came.
    """
    try:
        health = _trigger_health()
    except requests.RequestException as exc:
        raise ValueError(f"the timer's health page didn't answer ({exc})") from exc
    if "github_key" not in health:
        raise ValueError("the live timer is older than this check, so cloudflare-trigger needs a deploy")
    if not health["github_key"]:
        raise ValueError("the timer has no answer from GitHub on record")
    ends_at = health["github_key"].get("ends_at")
    if not ends_at:
        raise ValueError("GitHub's last answer to the timer had no end date (a key made without one sends none)")
    try:
        ends = datetime.strptime(ends_at.replace("UTC", "+0000"), "%Y-%m-%d %H:%M:%S %z")
    except ValueError as exc:
        raise ValueError(f"GitHub sent the end date in a new form, {ends_at!r}") from exc
    return ends.astimezone(timezone.utc).date()


def check_github_key(today: date | None = None) -> CheckResult:
    """Days left on the GitHub key the Cloudflare timer starts every run with.

    When it ends, no run starts, so nothing here could say so: this fails 21 days out,
    while runs still start (the Spotify countdown's rule, common.renewal_status). The date
    is GitHub's own, read by the timer each day, so a renewal needs no date changed here.
    A date that can't be read fails too, unlike an unstamped Spotify sign-in: a warning
    reaches nobody, and the end would then come unannounced.
    """
    try:
        status, sentence = renewal_status("The GitHub key that starts every run", _github_key_due(),
                                          "no podcast or music run starts", GITHUB_KEY_HOWTO, today)
    except ValueError as exc:
        status = "fail"
        sentence = f"Nobody would be warned before the GitHub key that starts every run ends: {exc}."
    return CheckResult("github_key_countdown", status, sentence, [])


def run_checks(
    conn, include_feed_check: bool = False, feed_owned: Iterable[str] | None = None
) -> list[CheckResult]:
    checks = [
        check_expected_shows(conn),
        check_episode_identity(conn),
        check_duplicate_episodes(conn),
        check_transcript_coverage(conn),
        check_episode_freshness(conn),
        check_music_songs_still_arriving(conn),
        check_notion_sync_freshness(conn),
        check_ai_daily_extraction(conn),
        check_ai_run_completeness(conn),
        check_ai_run_stuck_loading(conn),
        check_transcript_race_selfheal(conn),
        check_ai_mention_fields(conn),
        check_sponsor_share(conn),
        check_possible_entity_alias_splits(conn),
    ]
    if include_feed_check:
        # Opt-in: these two reach the network, one for every show's RSS feed. The CLI
        # enables them (the daily alarm); the pulse omits them because it does its own
        # per-show feed display.
        checks.append(check_import_caught_up(conn, owned=feed_owned))
        checks.append(check_github_key())
    return checks


def render_text(results: list[CheckResult]) -> str:
    lines = [
        "Podcast data health report",
        f"Generated: {datetime.now(timezone.utc).isoformat()}",
        "",
    ]
    for result in results:
        lines.append(f"[{result.status.upper()}] {result.name}")
        lines.append(f"  {result.summary}")
        for detail in result.details:
            lines.append(f"  - {detail}")
        lines.append("")
    failures = sum(1 for result in results if result.status == "fail")
    warnings = sum(1 for result in results if result.status == "warn")
    lines.append(f"Totals: {failures} failure(s), {warnings} warning(s), {len(results)} checks")
    return "\n".join(lines)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run read-only Neon data health checks.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if any check fails. Use this in automation.",
    )
    parser.add_argument(
        "--feed-check-only",
        action="store_true",
        help=(
            "Run ONLY the second-source feed comparison. The music workflow uses this "
            "so a show that stopped discovering fails its own run instead of exiting 0."
        ),
    )
    parser.add_argument(
        "--shows",
        help="Comma-separated slugs to limit the feed check to (default: all shows).",
    )
    parser.add_argument(
        "--results-file",
        help=(
            "Also write every check result as JSON here. The scheduled workflows pass it "
            "so their announce step (pipeline/announce.py) can say which checks failed."
        ),
    )
    parser.add_argument(
        "--music-as-backstop",
        action="store_true",
        help=(
            "Judge the music shows (the ones with a Spotify playlist, imported by "
            "pipeline.yml) only as a backstop, a week past their window; every other show "
            "at its own window. entities.yml passes this. Derived from show_config, not "
            "from which shows a run happened to import: a narrower manual run must not "
            "move its skipped shows onto the backstop window."
        ),
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    load_environment()
    slugs = [s.strip() for s in args.shows.split(",") if s.strip()] if args.shows else None
    owned = entities_owned_slugs() if args.music_as_backstop else None
    conn = get_db_connection()
    try:
        if args.feed_check_only:
            # One feed comparison, scoped to the show(s) that just ran. Cheap enough to
            # sit at the end of every music run, which is the point: the music pipeline
            # had no way to fail when its discovery stopped finding anything.
            results = [check_import_caught_up(conn, slugs)]
            signin = check_spotify_signin()
            if signin:
                results.append(signin)
        else:
            # Daily CLI run includes the second-source feed check (the loud import-behind alarm).
            results = run_checks(conn, include_feed_check=True, feed_owned=owned)
            # Appended to the REPORT, never to run_checks(). check_optional_null_map
            # hardcodes status="pass", so it can never appear in the fail/warn
            # reduction that drives the Slack alert here or the pulse digest — it was
            # paying for a per-show COUNT(*) over the whole episodes table on every
            # daily AND biweekly run to contribute nothing to either. Its details (the
            # per-show null map) are for a human reading the CLI output, so that is
            # where it lives now.
            results.append(check_optional_null_map(conn))
    finally:
        conn.close()

    if args.json:
        print(json.dumps([asdict(result) for result in results], default=str, indent=2))
    else:
        print(render_text(results))

    # No Slack from here. Until 2026-09-23 this posted its own ":warning: data health"
    # line on every failing run, one second before the workflow's "FAILED" line, and
    # again every day the condition held (June 8 to August 26, near daily). The
    # workflows' announce step now speaks once per change of state, from these results.
    if args.results_file:
        path = Path(args.results_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([asdict(r) for r in results], default=str, indent=2))

    failed = [r for r in results if r.status == "fail"]
    if args.strict and failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
