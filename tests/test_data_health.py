from datetime import date, timedelta

import pytest

from pipeline.data_health import (
    CheckResult,
    HeldEpisodes,
    _date_lag_days,
    check_episode_freshness,
    check_import_caught_up,
    check_notion_sync_freshness,
    render_text,
)
from pipeline.feed_check import FeedEpisode


def _held_row(slug: str, url: str | None, title: str | None, publish_date: date | None) -> dict:
    """One row as _held_episodes_by_show's bulk query returns it."""
    return {"slug": slug, "id": len(f"{slug}{url}{title}") * 1000 + (publish_date.toordinal() % 1000 if publish_date else 0),
            "url": url, "title": title, "publish_date": publish_date, "raw_guid": None}


def _held(*episodes: tuple[str, str, date]) -> HeldEpisodes:
    """A HeldEpisodes built from (url, title, publish_date) triples."""
    held = HeldEpisodes(urls=set(), title_dates=set())
    for url, title, published in episodes:
        held.urls.add(url)
        held.title_dates.add((title.strip().lower(), published))
        if held.latest is None or published > held.latest:
            held.latest = published
    return held


def _pending_entity(entity_id: int, *, waiting: timedelta, name: str | None = None) -> dict:
    """One row of the pending-entity query: an update that has waited `waiting`
    (Postgres computes it as `now() - updated_at`)."""
    return {"id": entity_id, "canonical_name": name or f"Tool {entity_id}", "waiting": waiting}


def _patch_notion_freshness(
    monkeypatch, *, transcript_rows, stale_entity_rows, failed_entities, failed_create_rows=()
):
    """The check makes TWO _rows calls (transcript backlog, pending entity pages) and one
    _one call (failed entity count) — dispatch both on SQL content.

    The entity query became row-returning in 4f so the FAIL can name the entities
    rather than only count them; a blanket `_rows` stub would hand the transcript rows
    to both queries and quietly test the wrong thing. Rows given as plain
    {"id", "canonical_name"} dicts are treated as updates that have waited three days
    (overdue), so the naming and capping tests keep reading as they did.
    """
    import pipeline.data_health as dh

    entity_rows = [
        row if "waiting" in row else {**_pending_entity(row["id"], waiting=timedelta(days=3)), **row}
        for row in stale_entity_rows
    ]

    def fake_rows(conn, sql, params=None):
        if "notion_page_id IS NULL" in sql:
            return list(failed_create_rows)
        return entity_rows if "FROM ai_entities" in sql else transcript_rows

    monkeypatch.setattr(dh, "_rows", fake_rows)
    monkeypatch.setattr(
        dh, "_one", lambda conn, sql, params=None: {"count": failed_entities}
    )


def test_date_lag_days_handles_missing_dates() -> None:
    assert _date_lag_days(None, date(2026, 1, 1)) is None
    assert _date_lag_days(date(2026, 1, 1), None) is None


def test_date_lag_days_counts_episode_minus_transcript_date() -> None:
    assert _date_lag_days(date(2026, 1, 10), date(2026, 1, 3)) == 7


def test_render_text_summarizes_failures_and_warnings() -> None:
    report = render_text(
        [
            CheckResult("clean", "pass", "Looks good.", []),
            CheckResult("needs_attention", "warn", "Review this.", ["one detail"]),
            CheckResult("broken", "fail", "Fix this.", ["bad detail"]),
        ]
    )

    assert "[PASS] clean" in report
    assert "[WARN] needs_attention" in report
    assert "[FAIL] broken" in report
    assert "Totals: 1 failure(s), 1 warning(s), 3 checks" in report


def test_check_episode_freshness_flags_stale(monkeypatch) -> None:
    import pipeline.data_health as dh

    rows = [
        {"slug": "ai-daily-brief", "latest_episode": date(2026, 6, 5), "days_since": 1},
        {"slug": "tal", "latest_episode": date(2026, 4, 27), "days_since": 40},
        {"slug": "sop", "latest_episode": date(2026, 6, 1), "days_since": 5},
    ]
    monkeypatch.setattr(dh, "_rows", lambda *a, **k: rows)

    result = check_episode_freshness(conn=None)
    assert result.status == "fail"
    assert any("tal: no new episode in 40 days" in d for d in result.details)
    assert not any("ai-daily-brief: no new episode" in d for d in result.details)
    assert not any("sop: no new episode" in d for d in result.details)


def test_check_episode_freshness_skips_ended_shows(monkeypatch) -> None:
    """Culture Gabfest ended 2026-07-01. Without this skip the check fails every run
    forever on a show that can never be fresh again — noise, not signal."""
    import pipeline.data_health as dh

    rows = [
        {"slug": "culture-gabfest", "latest_episode": date(2026, 7, 1), "days_since": 400},
        {"slug": "ai-daily-brief", "latest_episode": date(2026, 8, 1), "days_since": 1},
    ]
    monkeypatch.setattr(dh, "_rows", lambda *a, **k: rows)

    result = check_episode_freshness(conn=None)
    assert result.status == "pass"
    assert not any("culture-gabfest: no new episode" in d for d in result.details)
    assert any("culture-gabfest: show ended 2026-07-01" in d for d in result.details)


def test_check_episode_freshness_passes_when_all_recent(monkeypatch) -> None:
    import pipeline.data_health as dh

    rows = [{"slug": "ai-daily-brief", "latest_episode": date(2026, 6, 6), "days_since": 0}]
    monkeypatch.setattr(dh, "_rows", lambda *a, **k: rows)

    assert check_episode_freshness(conn=None).status == "pass"


def test_feed_check_can_scope_to_one_show(monkeypatch) -> None:
    """The music workflow runs this per-show, so it must hit exactly one feed —
    paying for a call per show on every music run is what makes people delete the check."""
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [_held_row("tal", "held-1", "Old one", date(2026, 5, 17))])
    asked: list[str] = []

    def fake_feed(cfg, limit=15):
        asked.append(cfg.slug)
        return [FeedEpisode("tal-new", date(2026, 7, 26), "A new episode")]

    # TAL is identity-compared (its discovery runs the Taddy importer), so the seam
    # this test holds is feed_recent_episodes, not feed_recent_dates.
    monkeypatch.setattr(dh, "feed_recent_episodes", fake_feed)

    result = check_import_caught_up(conn=None, slugs=["tal"])

    assert asked == ["tal"]  # not sop, not the whole catalogue
    assert result.status == "fail"
    assert any("tal: BEHIND" in d for d in result.details)


def test_feed_check_unscoped_still_covers_every_show(monkeypatch) -> None:
    """Both readers must be asked: SOP has no comparable identity and takes the date
    path, every other show takes the identity path. Watching only one seam would let
    half the catalogue go unchecked while the test still passed."""
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [])
    asked: list[str] = []
    monkeypatch.setattr(
        dh, "feed_recent_dates", lambda cfg, limit=15: asked.append(cfg.slug) or None
    )
    monkeypatch.setattr(
        dh, "feed_recent_episodes", lambda cfg, limit=15: asked.append(cfg.slug) or None
    )

    check_import_caught_up(conn=None)

    assert "tal" in asked and "sop" in asked


def test_notion_sync_freshness_fails_on_transcript_backlog(monkeypatch) -> None:
    _patch_notion_freshness(
        monkeypatch,
        transcript_rows=[{"slug": "ai-daily-brief", "unsynced": 3, "oldest": date(2026, 6, 7)}],
        stale_entity_rows=[],
        failed_entities=0,
    )
    result = check_notion_sync_freshness(conn=None)
    assert result.status == "fail"
    assert any("ai-daily-brief: 3 transcript(s) unsynced" in d for d in result.details)


def test_notion_sync_freshness_fails_on_stale_entity_pages(monkeypatch) -> None:
    _patch_notion_freshness(
        monkeypatch,
        transcript_rows=[],
        stale_entity_rows=[
            {"id": i, "canonical_name": f"Tool {i}"} for i in range(1, 6)
        ],
        failed_entities=0,
    )
    result = check_notion_sync_freshness(conn=None)
    assert result.status == "fail"
    assert any("5 entity page(s)" in d for d in result.details)
    # 4f: the alert names them, so a person can open those pages without first
    # writing the query themselves.
    assert any("Tool 1 (1)" in d for d in result.details)


def test_notion_drift_ignores_an_update_made_seconds_ago(monkeypatch) -> None:
    """The 2026-09-14 and 09-21 false alarms.

    On Mondays the curated intake updates entities in the same minute this check runs.
    An entity last synced days ago and updated seconds ago is the daily sync's next job,
    not drift, however old its last sync is. The old WHERE clause compared the sync time
    with the update time and never asked how long the update had waited, so it failed.
    """
    _patch_notion_freshness(
        monkeypatch,
        transcript_rows=[],
        stale_entity_rows=[_pending_entity(7, waiting=timedelta(seconds=5), name="Codex")],
        failed_entities=0,
    )
    assert check_notion_sync_freshness(conn=None).status == "pass"


def test_notion_drift_fails_on_an_update_that_has_waited_three_days(monkeypatch) -> None:
    _patch_notion_freshness(
        monkeypatch,
        transcript_rows=[],
        stale_entity_rows=[
            _pending_entity(7, waiting=timedelta(seconds=5), name="Codex"),
            _pending_entity(8, waiting=timedelta(days=3), name="Claude Code"),
        ],
        failed_entities=0,
    )
    result = check_notion_sync_freshness(conn=None)
    assert result.status == "fail"
    detail = next(d for d in result.details if "entity page(s)" in d)
    # Only the update that has waited past the window is named or counted.
    assert "1 entity page(s)" in detail
    assert "Claude Code (8)" in detail
    assert "Codex" not in detail


def test_notion_drift_catches_a_daily_mentioned_entity_whose_sync_keeps_failing(monkeypatch) -> None:
    """Reviewer finding (2026-09-23): every new mention bumps an entity's updated_at
    (load_entity_batch.upsert_entity), so an entity mentioned daily never has an update
    older than a day. If its Notion sync fails every day, the wait rule alone never sees
    it. The sync's own 'failed' mark, with no good sync for 2+ days, does."""
    hot = {**_pending_entity(9, waiting=timedelta(hours=5), name="ChatGPT"),
           "since_sync": timedelta(days=4), "sync_status": "failed"}
    fresh_fail = {**_pending_entity(10, waiting=timedelta(hours=5), name="Claude"),
                  "since_sync": timedelta(days=1), "sync_status": "failed"}
    race = {**_pending_entity(11, waiting=timedelta(seconds=5), name="Codex"),
            "since_sync": timedelta(days=7), "sync_status": "synced"}
    _patch_notion_freshness(monkeypatch, transcript_rows=[],
                            stale_entity_rows=[hot, fresh_fail, race], failed_entities=2)
    result = check_notion_sync_freshness(conn=None)
    assert result.status == "fail"
    detail = next(d for d in result.details if "entity page(s)" in d)
    assert "1 entity page(s)" in detail and "ChatGPT (9)" in detail
    assert "Claude" not in detail and "Codex" not in detail  # inside the window / the race
    assert result.failures and all("warn" not in f for f in result.failures)


def test_notion_pages_that_cannot_be_created_fail_the_check(monkeypatch) -> None:
    """Review finding C11: a Notion change that rejects every new page left the run green
    (sync_notion exits 0 on per-row failures) and the stale query needs a page to exist.
    Before this PR its >10% warning posted daily; now it's a failure, said once, weekly."""
    from datetime import date as _date

    _patch_notion_freshness(
        monkeypatch, transcript_rows=[], stale_entity_rows=[], failed_entities=2,
        failed_create_rows=[{"id": 5, "canonical_name": "Cursor", "last_try": _date(2026, 9, 22),
                             "since_try": timedelta(hours=30)},
                            {"id": 6, "canonical_name": "Warp", "last_try": _date(2026, 9, 23),
                             "since_try": timedelta(hours=6)}],
    )
    result = check_notion_sync_freshness(conn=None)
    assert result.status == "fail"
    line = next(f for f in result.failures if "could not be created" in f)
    assert line.startswith("2 entity(ies)") and "last tried 2026-09-23" in line and "Cursor (5)" in line


def test_per_show_checks_hand_their_failing_lines_to_the_announcer(monkeypatch) -> None:
    result = _feed_check(
        monkeypatch,
        rows=[_held_row("ai-daily-brief", "taddy:held", "Held one", date(2026, 9, 18))],
        feed_episodes={"ai-daily-brief": [FeedEpisode("taddy:missing", date(2026, 9, 19), "New")]},
        today=date(2026, 9, 22),
        slugs=["ai-daily-brief"],
    )
    assert result.status == "fail"
    assert len(result.failures) == 1 and result.failures[0].startswith("ai-daily-brief: BEHIND 1")


def test_entity_update_overdue_is_measured_from_the_update_not_the_last_sync() -> None:
    from pipeline.data_health import NOTION_SYNC_MAX_LAG_DAYS, _entity_update_overdue

    window = timedelta(days=NOTION_SYNC_MAX_LAG_DAYS)
    assert not _entity_update_overdue(timedelta(seconds=1))
    assert not _entity_update_overdue(window)  # at the edge: still inside the window
    assert _entity_update_overdue(window + timedelta(minutes=1))


def test_stale_entity_failure_caps_the_names_it_lists(monkeypatch) -> None:
    """A systemic sync break must post a bounded line, not 400 entity names."""
    _patch_notion_freshness(
        monkeypatch,
        transcript_rows=[],
        stale_entity_rows=[
            {"id": i, "canonical_name": f"Tool {i}"} for i in range(1, 26)
        ],
        failed_entities=0,
    )
    detail = next(
        d for d in check_notion_sync_freshness(conn=None).details if "entity page(s)" in d
    )
    assert "25 entity page(s)" in detail  # the count stays exact
    assert "+15 more" in detail           # only the naming is capped, at 10
    assert "Tool 11 (11)" not in detail


def test_notion_sync_freshness_warns_on_lingering_failed(monkeypatch) -> None:
    _patch_notion_freshness(
        monkeypatch, transcript_rows=[], stale_entity_rows=[], failed_entities=2
    )
    result = check_notion_sync_freshness(conn=None)
    assert result.status == "warn"


def test_notion_sync_freshness_passes_when_clean(monkeypatch) -> None:
    _patch_notion_freshness(
        monkeypatch, transcript_rows=[], stale_entity_rows=[], failed_entities=0
    )
    assert check_notion_sync_freshness(conn=None).status == "pass"


def test_selfheal_check_passes_when_queue_is_empty(monkeypatch) -> None:
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [])
    result = dh.check_transcript_race_selfheal(conn=None)
    assert result.status == "pass"


def test_selfheal_check_warns_while_the_queue_is_still_draining(monkeypatch) -> None:
    """A freshly-damaged episode is the system working, not a fault — the next run
    heals it. Failing here would train us to ignore the alert."""
    import pipeline.data_health as dh

    rows = [{
        "slug": "ai-daily-brief", "episode_id": 7261, "mentions": 3,
        "transcript_arrived": date(2026, 8, 1), "days_pending": 1,
    }]
    monkeypatch.setattr(dh, "_rows", lambda *a, **k: rows)

    result = dh.check_transcript_race_selfheal(conn=None)
    assert result.status == "warn"
    assert "queued for self-heal" in result.summary


def test_selfheal_check_fails_when_the_queue_stops_draining(monkeypatch) -> None:
    """Days-old pending episodes mean the heal is failing or never running. Counting
    rows alone could not tell that apart from a heal in progress."""
    import pipeline.data_health as dh

    rows = [{
        "slug": "hard-fork", "episode_id": 5133, "mentions": 7,
        "transcript_arrived": date(2026, 6, 18), "days_pending": 45,
    }]
    monkeypatch.setattr(dh, "_rows", lambda *a, **k: rows)

    result = dh.check_transcript_race_selfheal(conn=None)
    assert result.status == "fail"
    assert "not draining" in result.summary
    assert any("hard-fork ep 5133" in d for d in result.details)


def _extraction_check(
    monkeypatch,
    *,
    missing_rows=None,
    orphan_rows=None,
    zero_mention_rows=None,
    declared_empty: int = 0,
):
    """Drive check_ai_daily_extraction with all four of its queries stubbed.

    Three became _rows in 4f (so each count can name the rows behind it) and the
    informational declared-empty tally is still a _one. Both seams are dispatched by
    SQL content on purpose: a blanket stub would hand one query's rows to another and
    the test would keep passing while measuring nothing.

    Returns (result, calls) where calls is [(flattened_sql, params), ...].
    """
    import pipeline.data_health as dh

    calls: list[tuple[str, object]] = []

    def fake_rows(conn, sql, params=None):
        flat = " ".join(sql.split())
        calls.append((flat, params))
        if "HAVING COUNT(m.id) = 0" in flat:
            return zero_mention_rows or []
        if "m.transcript_id IS NOT NULL" in flat:
            return orphan_rows or []
        return missing_rows or []

    def fake_one(conn, sql, params=None):
        flat = " ".join(sql.split())
        calls.append((flat, params))
        return {"count": declared_empty}

    monkeypatch.setattr(dh, "_rows", fake_rows)
    monkeypatch.setattr(dh, "_one", fake_one)
    return dh.check_ai_daily_extraction(conn=None), calls


def test_extraction_integrity_no_longer_double_reports_the_race(monkeypatch) -> None:
    """The race has one owner (check_transcript_race_selfheal). This check keeps only
    the orphan case: transcript_id pointing at a transcript that no longer exists."""
    result, calls = _extraction_check(monkeypatch)

    assert result.status == "pass"
    orphan_sql = next(s for s, _ in calls if "m.transcript_id IS NOT NULL" in s)
    assert "m.transcript_id IS NULL" not in orphan_sql


# ---- feed check grace window (the August-2026 "1 show behind" noise) ----

def _feed_check(
    monkeypatch,
    *,
    rows: list[dict],
    today: date,
    slugs: list[str],
    feed_dates: dict | None = None,
    feed_episodes: dict | None = None,
    owned: list[str] | None = None,
):
    """Drive check_import_caught_up with both feed readers stubbed.

    Both seams are always patched, never just the one a given show uses — an unpatched
    reader would reach the real network inside a "hermetic" test, and the identity path
    and the date path are chosen per show by ShowConfig.episode_identity.
    """
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: rows)
    monkeypatch.setattr(dh, "feed_recent_dates", lambda cfg, limit=15: (feed_dates or {}).get(cfg.slug))
    monkeypatch.setattr(
        dh, "feed_recent_episodes", lambda cfg, limit=15: (feed_episodes or {}).get(cfg.slug)
    )
    monkeypatch.setattr(dh, "_today", lambda: today)
    return check_import_caught_up(conn=None, slugs=slugs, owned=owned)


def test_feed_check_tolerates_a_fresh_episode_inside_the_import_window(monkeypatch) -> None:
    # Tuesday: SOP published today; its next import is Wednesday. Not a gap.
    # SOP is the date-compared show (its scraper writes the urls Taddy never sees).
    result = _feed_check(
        monkeypatch,
        rows=[_held_row("sop", "https://switchedonpop.com/episodes/x", "X", date(2026, 8, 25))],
        feed_dates={"sop": [date(2026, 9, 1), date(2026, 8, 25)]},
        today=date(2026, 9, 1),
        slugs=["sop"],
    )
    assert result.status == "pass"
    assert any(d.startswith("sop: caught up") and "pending" in d for d in result.details)


def test_feed_check_fails_once_a_missing_episode_is_older_than_the_grace(monkeypatch) -> None:
    # Monday 09-07: six days on, past SOP's 6-day window (Wed AND Fri imports both had
    # their turn), and the Tuesday 09-01 episode is still absent.
    result = _feed_check(
        monkeypatch,
        rows=[_held_row("sop", "https://switchedonpop.com/episodes/x", "X", date(2026, 8, 25))],
        feed_dates={"sop": [date(2026, 9, 1), date(2026, 8, 25)]},
        today=date(2026, 9, 7),
        slugs=["sop"],
    )
    assert result.status == "fail"
    assert any(d.startswith("sop: BEHIND 1") and "import window" in d for d in result.details)


def test_feed_grace_is_per_show(monkeypatch) -> None:
    # The same 3-day-old feed episode is fine for SOP (6-day window) and a real miss
    # for AI Daily (2-day window, imported every day). SOP is compared by date, AI Daily
    # by identity — the grace window means the same thing on both paths.
    result = _feed_check(
        monkeypatch,
        rows=[
            _held_row("sop", "https://switchedonpop.com/episodes/x", "X", date(2026, 8, 25)),
            _held_row("ai-daily-brief", "taddy:held", "Held one", date(2026, 8, 29)),
        ],
        feed_dates={"sop": [date(2026, 9, 1)]},
        feed_episodes={"ai-daily-brief": [FeedEpisode("taddy:missing", date(2026, 9, 1), "New")]},
        today=date(2026, 9, 4),
        slugs=["sop", "ai-daily-brief"],
    )
    assert result.status == "fail"
    assert any(d.startswith("sop: caught up") for d in result.details)
    assert any(d.startswith("ai-daily-brief: BEHIND 1") for d in result.details)


def test_sop_friday_episode_waiting_for_wednesday_is_pending_not_behind(monkeypatch) -> None:
    """The 2026-09-22 false alarm, replayed: Taddy dated SOP's episode Friday 09-18, the
    Friday scrape found nothing (the website listed it later), and the next SOP import is
    Wednesday 09-23. On Tuesday 09-22 that is a normal wait, not a missed import."""
    result = _feed_check(
        monkeypatch,
        rows=[_held_row("sop", "https://switchedonpop.com/episodes/x", "X", date(2026, 9, 15))],
        feed_dates={"sop": [date(2026, 9, 18), date(2026, 9, 15)]},
        today=date(2026, 9, 22),
        slugs=["sop"],
    )
    assert result.status == "pass"
    assert any(d.startswith("sop: caught up") and "pending" in d for d in result.details)


ENTITY_RUN_SHOWS = ["ai-daily-brief", "hard-fork", "pchh", "culture-gabfest"]


def test_entities_run_leaves_a_music_show_to_its_owner_until_the_backstop(monkeypatch) -> None:
    """The 2026-09-22 "entity pipeline FAILED": a music show judged by the run that
    doesn't import it. Past SOP's own window but inside the backstop, the entities run
    only notes it — pipeline.yml's post-import check is where SOP goes red (at its next
    import after the window, about a week in; see FEED_BACKSTOP_EXTRA_DAYS)."""
    result = _feed_check(
        monkeypatch,
        rows=[_held_row("sop", "https://switchedonpop.com/episodes/x", "X", date(2026, 9, 15))],
        feed_dates={"sop": [date(2026, 9, 16), date(2026, 9, 15)]},
        today=date(2026, 9, 24),  # 8 days: past SOP's 6-day window, inside the backstop
        slugs=None,
        owned=ENTITY_RUN_SHOWS,
    )
    assert result.status != "fail"
    line = next(d for d in result.details if d.startswith("sop:"))
    assert "pipeline.yml" in line and "not held yet" in line


def test_entities_run_still_backstops_a_music_show_that_stopped_importing(monkeypatch) -> None:
    """July 2026: pipeline.yml never ran on a Monday for six weeks, so no post-import
    check could see TAL falling behind. A week past its own window, the entities run
    still fails it — and says which workflow should have caught it."""
    result = _feed_check(
        monkeypatch,
        rows=[_held_row("tal", "taddy:held", "Held one", date(2026, 7, 6))],
        feed_episodes={"tal": [FeedEpisode("taddy:missing", date(2026, 7, 13), "Missed Monday")]},
        today=date(2026, 7, 23),  # 10 days: past TAL's 2 + 7-day backstop
        slugs=None,
        owned=ENTITY_RUN_SHOWS,
    )
    assert result.status == "fail"
    line = next(d for d in result.details if d.startswith("tal: BEHIND 1"))
    assert "backstop window" in line
    assert "pipeline.yml" in line and "still being dispatched" in line


def test_entities_run_judges_its_own_shows_at_their_own_window(monkeypatch) -> None:
    result = _feed_check(
        monkeypatch,
        rows=[_held_row("ai-daily-brief", "taddy:held", "Held one", date(2026, 9, 18))],
        feed_episodes={"ai-daily-brief": [FeedEpisode("taddy:missing", date(2026, 9, 19), "New")]},
        today=date(2026, 9, 22),  # 3 days: past AI Daily's 2-day window
        slugs=["ai-daily-brief"],
        owned=ENTITY_RUN_SHOWS,
    )
    assert result.status == "fail"
    line = next(d for d in result.details if d.startswith("ai-daily-brief: BEHIND 1"))
    assert "import window" in line and "backstop" not in line


def test_unowned_backstop_is_the_owners_window_plus_a_week() -> None:
    from pipeline.data_health import FEED_BACKSTOP_EXTRA_DAYS
    from pipeline.show_config import SHOWS

    # Every show's importer runs at least weekly, so a week past its own window it has
    # had another full turn. TAL's backstop (9 days) stays faster than its 21-day
    # staleness check, which is the only other alarm for a workflow that stopped running.
    assert FEED_BACKSTOP_EXTRA_DAYS == 7
    assert SHOWS["tal"].feed_grace_days + FEED_BACKSTOP_EXTRA_DAYS < 21


def test_cli_passes_the_owned_shows_to_the_feed_check(monkeypatch) -> None:
    import sys

    import pipeline.data_health as dh

    seen = {}
    monkeypatch.setattr(sys, "argv", ["data_health.py", "--music-as-backstop"])
    monkeypatch.setattr(dh, "load_environment", lambda: None)
    monkeypatch.setattr(dh, "get_db_connection", lambda: type("C", (), {"close": lambda self: None})())

    def fake_run_checks(conn, include_feed_check=False, feed_owned=None):
        seen["owned"] = feed_owned
        return []

    monkeypatch.setattr(dh, "run_checks", fake_run_checks)
    monkeypatch.setattr(dh, "check_optional_null_map", lambda conn: CheckResult("optional_null_map", "pass", "", []))
    dh.main()
    # Derived from show_config, never from the run's own show list (review C3): the
    # music shows are the backstop ones, everything else is judged at its own window.
    assert "sop" not in seen["owned"] and "tal" not in seen["owned"]
    assert {"ai-daily-brief", "hard-fork", "pchh", "culture-gabfest"} <= set(seen["owned"])


def test_split_missing_feed_dates_partitions_by_grace() -> None:
    from pipeline.data_health import split_missing_feed_dates

    today = date(2026, 9, 10)
    overdue, pending = split_missing_feed_dates(
        [date(2026, 9, 9), date(2026, 9, 5), date(2026, 9, 1)], date(2026, 9, 1), 2, today=today
    )
    assert overdue == [date(2026, 9, 5)]
    assert pending == [date(2026, 9, 9)]
    # Nothing in the DB at all: every feed date is missing, still graded by age.
    assert split_missing_feed_dates([date(2026, 9, 9)], None, 2, today=today) == ([], [date(2026, 9, 9)])
    assert split_missing_feed_dates([date(2026, 9, 1)], None, 2, today=today) == ([date(2026, 9, 1)], [])


# ---- feed check BY EPISODE IDENTITY (the re-dating false positive + mid-series holes) ----

def test_split_missing_feed_episodes_catches_a_mid_series_hole() -> None:
    """THE acceptance case. B is missing and OLDER than the newest episode we hold, so
    MAX(publish_date) can never see it — split_missing_feed_dates would call this show
    caught up forever. Identity is a set question, so the hole is just another entry."""
    from pipeline.data_health import split_missing_feed_episodes

    feed = [
        FeedEpisode("ep-A", date(2026, 9, 1), "A"),
        FeedEpisode("ep-B", date(2026, 8, 25), "B"),
        FeedEpisode("ep-C", date(2026, 8, 18), "C"),
    ]
    held = _held(("ep-A", "A", date(2026, 9, 1)), ("ep-C", "C", date(2026, 8, 18)))

    overdue, pending = split_missing_feed_episodes(feed, held, 2, today=date(2026, 9, 1))

    assert [ep.identity for ep in overdue] == ["ep-B"]
    assert pending == []
    # And proof the old comparison is blind to it: nothing in the feed is newer than
    # the newest date we hold, so the date-only split reports nothing at all.
    from pipeline.data_health import split_missing_feed_dates

    assert split_missing_feed_dates(
        [ep.publish_date for ep in feed], held.latest, 2, today=date(2026, 9, 1)
    ) == ([], [])


def test_split_missing_feed_episodes_ignores_a_redated_episode() -> None:
    """The TAL incident (DEVLOG 2026-09-01): Taddy moved an episode's publish date, the
    date check read the new date as a brand-new missing episode, and the channel got a
    BEHIND that no import could ever clear. Identity does not move when a date does —
    episodes.url is UNIQUE and both upserts COALESCE publish_date ON CONFLICT (url)."""
    from pipeline.data_health import split_missing_feed_episodes

    held = _held(("ep-X", "The Episode", date(2026, 7, 1)))  # stored under its ORIGINAL date
    redated = [FeedEpisode("ep-X", date(2026, 8, 20), "The Episode")]

    # Nothing missing, at any grace window or any "today".
    assert split_missing_feed_episodes(redated, held, 2, today=date(2026, 9, 1)) == ([], [])
    assert split_missing_feed_episodes(redated, held, 0, today=date(2026, 12, 31)) == ([], [])


def test_split_missing_feed_episodes_keeps_the_grace_window() -> None:
    """A missing episode inside the show's import window is pending, not an alarm — the
    contract split_missing_feed_dates set in PR #4, unchanged by the identity switch."""
    from pipeline.data_health import split_missing_feed_episodes

    feed = [FeedEpisode("ep-new", date(2026, 9, 5), "New"), FeedEpisode("ep-old", date(2026, 9, 1), "Old")]
    held = _held(("ep-held", "Held", date(2026, 8, 30)))

    overdue, pending = split_missing_feed_episodes(feed, held, 2, today=date(2026, 9, 6))

    assert [ep.identity for ep in overdue] == ["ep-old"]  # past the 2-day window
    assert [ep.identity for ep in pending] == ["ep-new"]  # published yesterday, still fine


def test_feed_episode_held_by_title_and_date_when_the_url_scheme_is_older() -> None:
    """A row written before a show's importer changed hands holds the same episode under
    an older url. Measured 2026-09-03: 3 of TAL's 15 recent feed episodes are exactly
    this. Falling back to the importer's own title+date dedup rule is what stops them
    reporting BEHIND forever — if the importer would call it present, no import can
    ever create it, so 'missing' would be an alarm nothing could clear."""
    from pipeline.data_health import _feed_episode_is_held

    held = _held(("https://www.thisamericanlife.org/anon", "An Update from Ira", date(2025, 10, 16)))
    legacy = FeedEpisode("taddy:uuid-not-in-db", date(2025, 10, 16), "An Update from Ira")

    assert _feed_episode_is_held(legacy, held) is True
    # Same title, different date = a different episode. Not held.
    assert _feed_episode_is_held(
        FeedEpisode("taddy:other", date(2026, 1, 9), "An Update from Ira"), held
    ) is False
    # An untitled feed row must not match some other episode's title...
    assert _feed_episode_is_held(FeedEpisode("taddy:blank", date(2025, 10, 16), ""), held) is False
    # ...but it must match the title the IMPORTER gives an untitled episode, or we would
    # report an episode we hold — under a title we chose — as missing forever.
    untitled = _held(("legacy://x", "Untitled Episode", date(2026, 8, 20)))
    assert _feed_episode_is_held(FeedEpisode("taddy:blank", date(2026, 8, 20), ""), untitled) is True


def test_feed_check_catches_a_mid_series_hole_end_to_end(monkeypatch) -> None:
    """The same gap through the real check: status fail, and the gap's date named."""
    result = _feed_check(
        monkeypatch,
        rows=[
            _held_row("ai-daily-brief", "taddy:A", "A", date(2026, 9, 1)),
            _held_row("ai-daily-brief", "taddy:C", "C", date(2026, 8, 18)),
        ],
        feed_episodes={
            "ai-daily-brief": [
                FeedEpisode("taddy:A", date(2026, 9, 1), "A"),
                FeedEpisode("taddy:B", date(2026, 8, 25), "B"),
                FeedEpisode("taddy:C", date(2026, 8, 18), "C"),
            ]
        },
        today=date(2026, 9, 1),
        slugs=["ai-daily-brief"],
    )

    assert result.status == "fail"
    assert any(
        d.startswith("ai-daily-brief: BEHIND 1") and "oldest missing 2026-08-25" in d
        for d in result.details
    ), result.details
    # Actionable, not just a count: identity comparison knows exactly which episode is
    # missing, so the alert names it rather than leaving the reader to go find out.
    assert any("missing: 2026-08-25 'B'" in d for d in result.details), result.details
    # We hold the NEWEST episode, so the Slack line still reads "we have 2026-09-01" —
    # which is exactly why the date-only check called this show caught up.
    assert any("we have 2026-09-01" in d for d in result.details)


def test_feed_check_names_a_scheme_change_when_every_episode_looks_missing(monkeypatch) -> None:
    """All 15 missing is either a dead importer or an importer that quietly changed the
    url it writes. The alert has to name both, or the second one reads as the first."""
    result = _feed_check(
        monkeypatch,
        rows=[_held_row("pchh", "old-scheme://1", "Held", date(2026, 8, 28))],
        feed_episodes={
            "pchh": [
                FeedEpisode("taddy:1", date(2026, 8, 28), "One"),
                FeedEpisode("taddy:2", date(2026, 8, 21), "Two"),
            ]
        },
        today=date(2026, 9, 1),
        slugs=["pchh"],
    )

    assert result.status == "fail"
    assert any("EVERY recent feed episode is missing" in d for d in result.details)


def test_feed_check_still_skips_curated_sources(monkeypatch) -> None:
    """Blogs and research docs have no feed of any kind — neither reader is even asked."""
    asked: list[str] = []
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [])
    monkeypatch.setattr(dh, "feed_recent_dates", lambda cfg, limit=15: asked.append(cfg.slug))
    monkeypatch.setattr(dh, "feed_recent_episodes", lambda cfg, limit=15: asked.append(cfg.slug))

    result = check_import_caught_up(conn=None, slugs=["openai-blog", "agentic-research"])

    assert asked == []
    assert result.status == "pass"
    assert all("curated source" in d for d in result.details)


def test_transcript_coverage_tolerates_a_transcript_that_is_not_out_yet(monkeypatch) -> None:
    """A publisher posts its transcript a day or few after the episode. Yesterday's
    episode without one is 'pending', not a failure — 08-07 and 08-24 reddened the check
    for exactly that."""
    import pipeline.data_health as dh

    today = date(2026, 9, 2)
    coverage_rows = [{
        "slug": "ai-daily-brief", "episodes": 1074, "transcripts": 1073, "missing_transcripts": 1,
        "latest_episode": date(2026, 9, 1), "latest_transcript": date(2026, 8, 31),
    }]
    missing_rows = [{"slug": "ai-daily-brief", "publish_date": date(2026, 9, 1)}]
    calls: list[str] = []

    def fake_rows(conn, sql, params=None):
        calls.append(sql)
        return missing_rows if "et.id IS NULL AND s.slug = ANY" in sql else coverage_rows

    monkeypatch.setattr(dh, "_rows", fake_rows)
    monkeypatch.setattr(dh, "_today", lambda: today)
    result = dh.check_transcript_coverage(conn=None)
    assert result.status == "pass", result.details
    assert any("awaiting transcripts inside the 3-day window" in d for d in result.details)

    # A Friday episode whose transcript is posted Monday is a normal week, not a gap.
    monkeypatch.setattr(dh, "_today", lambda: date(2026, 9, 4))
    assert dh.check_transcript_coverage(conn=None).status == "pass"

    # The same episode five days later, with nothing newer arrived, is a real gap.
    monkeypatch.setattr(dh, "_today", lambda: date(2026, 9, 7))
    result = dh.check_transcript_coverage(conn=None)
    assert result.status == "fail"
    assert any("missing transcripts past the 3-day window" in d for d in result.details)


def _coverage(monkeypatch, slug, latest_transcript, missing, today):
    """check_transcript_coverage over one show: `missing` are the publish dates of its
    episodes without a transcript (all full length)."""
    import pipeline.data_health as dh

    coverage_rows = [{
        "slug": slug, "episodes": 468, "transcripts": 468 - len(missing),
        "missing_transcripts": len(missing),
        "latest_episode": max([latest_transcript, *missing]), "latest_transcript": latest_transcript,
    }]
    missing_rows = [{"slug": slug, "publish_date": d, "duration_seconds": 1245} for d in missing]
    monkeypatch.setattr(dh, "_rows", lambda conn, sql, params=None: missing_rows if "et.id IS NULL AND s.slug = ANY" in sql else coverage_rows)
    monkeypatch.setattr(dh, "_today", lambda: today)
    return dh.check_transcript_coverage(conn=None)


def test_one_episode_the_publisher_skipped_is_a_warning_not_a_red_run(monkeypatch) -> None:
    """Issue #91, 2026-11-29: NPR never posted 11-26's PCHH transcript, while 11-25's and
    11-27's arrived through the same reader a day late. The import works; only NPR can
    fill the gap, and extraction falls back to the show notes after a week. That was a
    FAIL for 19 days that nothing on our side could clear."""
    result = _coverage(monkeypatch, "pchh", date(2026, 11, 27), [date(2026, 11, 26)], date(2026, 11, 30))

    assert result.status == "warn", result.details
    assert result.failures == []
    assert any("pchh: 1 episode(s) past the 3-day wait" in d and "publisher hasn't posted" in d
               for d in result.details)


def test_a_reader_that_stopped_working_still_fails(monkeypatch) -> None:
    """A real break (NPR changes its markup) stops every new transcript, so nothing newer
    than the missing episodes arrives and they fail past the wait, as before."""
    missing = [date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 26)]
    result = _coverage(monkeypatch, "pchh", date(2026, 11, 23), missing, date(2026, 11, 30))

    assert result.status == "fail"
    assert any("pchh: 3 episode(s) missing transcripts past the 3-day window (oldest 2026-11-24)" in f
               for f in result.failures)


def test_a_skip_and_a_newer_overdue_episode_fail_on_the_newer_one(monkeypatch) -> None:
    """An old skip doesn't excuse a newer episode that is also late with nothing after it."""
    missing = [date(2026, 11, 20), date(2026, 11, 26)]
    result = _coverage(monkeypatch, "machine-gods", date(2026, 11, 21), missing, date(2026, 11, 30))

    assert result.status == "fail"
    assert any("machine-gods: 1 episode(s) missing transcripts past the 3-day window (oldest 2026-11-26)" in f
               for f in result.failures)
    assert any("past the 3-day wait have no transcript" in d for d in result.details)


def test_three_skips_in_three_weeks_are_a_reader_problem(monkeypatch) -> None:
    """A reader that misses one kind of page looks like a run of publisher skips; three
    inside the 21-day window fail."""
    missing = [date(2026, 11, 12), date(2026, 11, 19), date(2026, 11, 26)]
    result = _coverage(monkeypatch, "pchh", date(2026, 11, 27), missing, date(2026, 11, 30))

    assert result.status == "fail"
    assert any("pchh: 3 episodes in 21 days have no transcript while later ones arrived" in f
               for f in result.failures)


def test_curated_sources_get_no_publisher_excuse(monkeypatch) -> None:
    """save_item writes a curated post and its text together, so a missing one is a
    broken ingest whatever came after it: still a failure."""
    result = _coverage(monkeypatch, "openai-blog", date(2026, 11, 27), [date(2026, 11, 20)], date(2026, 11, 30))

    assert result.status == "fail"
    assert any("openai-blog: 1 episode(s) missing transcripts past the 2-day window" in f for f in result.failures)
def test_extraction_integrity_ignores_declared_empty_episodes(monkeypatch) -> None:
    """An episode the extractor ran on and kept nothing for is an answer, not a gap —
    otherwise the first legitimately-empty episode pins this check red forever."""
    result, calls = _extraction_check(monkeypatch, declared_empty=2)

    assert result.status == "pass"  # declared empties are informational
    missing_sql = next(s for s, _ in calls if "JOIN episode_transcripts" in s)
    assert "completed_empty" in missing_sql and "6 hours" in missing_sql
    assert any("declared empty" in d and "2" in d for d in result.details)


# --- zero-mention runs: scoped and windowed (4a, 2026-09-03) -----------------------


def test_extraction_integrity_flags_recent_zero_mention_runs(monkeypatch) -> None:
    """A completed run that loaded nothing is a real fault — it must still fail once
    the query is scoped and windowed, or 4a would have traded a false positive for a
    blind spot."""
    result, _ = _extraction_check(
        monkeypatch,
        zero_mention_rows=[{"id": 91, "batch_name": "incremental-7300-to-7304"}],
    )

    assert result.status == "fail"
    assert any("zero mentions" in d for d in result.details)


def test_zero_mention_runs_is_scoped_to_a_show_and_a_window(monkeypatch) -> None:
    """Unscoped and unwindowed, one anomaly from any show — or a legacy NULL-show_id
    row — pinned a check named for AI Daily permanently red.

    The shape is asserted through the PARAMS, not by grepping the SQL for the literals:
    the whole point of 4a is that both values are constants a reader can change in one
    line, so the test has to prove those constants reach the database.
    """
    from pipeline.data_health import (
        ZERO_MENTION_RUN_SHOWS,
        ZERO_MENTION_RUN_WINDOW_DAYS,
    )

    _, calls = _extraction_check(monkeypatch)
    sql, params = next(c for c in calls if "HAVING COUNT(m.id) = 0" in c[0])

    assert "JOIN shows s ON s.id = r.show_id" in sql
    assert "s.slug = ANY(%s)" in sql
    assert "r.created_at >= NOW() - make_interval(days => %s)" in sql
    assert params == [list(ZERO_MENTION_RUN_SHOWS), ZERO_MENTION_RUN_WINDOW_DAYS]
    assert ZERO_MENTION_RUN_SHOWS == ("ai-daily-brief",)  # Kevin's call, 2026-09-03


# --- every FAIL names rows, not just counts (4f, 2026-09-03) -----------------------


def test_extraction_integrity_failures_name_the_rows(monkeypatch) -> None:
    """Phase 4's acceptance line: every FAIL in the health run is actionable. These
    details go to Slack, where a bare count leaves nobody anywhere to look."""
    result, _ = _extraction_check(
        monkeypatch,
        missing_rows=[{"id": 7301, "publish_date": date(2026, 9, 1)}],
        orphan_rows=[{"id": 4242, "episode_id": 7261, "transcript_id": 99}],
        zero_mention_rows=[{"id": 91, "batch_name": "incremental-7300-to-7304"}],
    )

    assert result.status == "fail"
    joined = " | ".join(result.details)
    assert "ep 7301 (2026-09-01)" in joined
    assert "mention 4242 (ep 7261)" in joined
    assert "run 91 (incremental-7300-to-7304)" in joined
    assert "3 AI extraction integrity issue(s)" in result.summary


def test_extraction_integrity_caps_the_names_but_not_the_count(monkeypatch) -> None:
    """A systemic break — a schema edit, an importer that stopped writing mentions —
    must not dump hundreds of ids into a Slack message."""
    result, _ = _extraction_check(
        monkeypatch,
        missing_rows=[{"id": i, "publish_date": date(2026, 9, 1)} for i in range(200)],
    )

    detail = next(d for d in result.details if "without mentions" in d)
    assert "without mentions: 200" in detail  # the count is exact
    assert "+190 more" in detail              # the naming stops at 10
    assert "ep 11 " not in detail


def test_mention_field_failures_name_the_mentions(monkeypatch) -> None:
    """`bad_confidence=3` gives nobody a way to find those three mentions."""
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [
        {
            "id": 811, "missing_mention_text": False, "missing_canonical_name": True,
            "missing_context": False, "bad_confidence": False, "bad_mention_count": False,
        },
        {
            "id": 822, "missing_mention_text": False, "missing_canonical_name": False,
            "missing_context": False, "bad_confidence": True, "bad_mention_count": False,
        },
    ])

    result = dh.check_ai_mention_fields(conn=None)

    assert result.status == "fail"
    assert any("missing_canonical_name=1 — 811" in d for d in result.details)
    assert any("bad_confidence=1 — 822" in d for d in result.details)


def test_a_mention_with_two_problems_still_counts_twice(monkeypatch) -> None:
    """Unchanged from the aggregate version this replaced: issue_count sums per
    category, so one row with two faults contributes two issues. Pinned because
    switching from five COUNT(*) FILTERs to per-row flags could have quietly
    changed it."""
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [
        {
            "id": 900, "missing_mention_text": True, "missing_canonical_name": True,
            "missing_context": False, "bad_confidence": False, "bad_mention_count": False,
        },
    ])

    assert "2 AI mention field issue(s)" in dh.check_ai_mention_fields(conn=None).summary


def test_a_null_confidence_is_not_a_mention_field_fault(monkeypatch) -> None:
    """The extractor writes NULL when the model gives no confidence (this branch's
    first commit). Only a PRESENT value outside [0,1] is a fault — otherwise honest
    NULLs would redden the daily run."""
    import pipeline.data_health as dh

    captured: list[str] = []

    def fake_rows(conn, sql, params=None):
        captured.append(" ".join(sql.split()))
        return []

    monkeypatch.setattr(dh, "_rows", fake_rows)
    result = dh.check_ai_mention_fields(conn=None)

    assert result.status == "pass"
    assert "confidence IS NOT NULL AND (confidence < 0 OR confidence > 1)" in captured[0]


# --- the null map is reported, not alerted on (4b, 2026-09-03) ---------------------


def test_optional_null_map_is_not_in_the_alerting_list() -> None:
    """It hardcodes status='pass', so it can never reach the fail/warn reduction that
    drives the Slack alert or the pulse digest — it was only costing a per-show
    COUNT(*) over the whole episodes table on every daily and biweekly run."""
    import inspect

    from pipeline import data_health

    assert "check_optional_null_map" not in inspect.getsource(data_health.run_checks)


def test_optional_null_map_still_reaches_the_cli_report() -> None:
    """Dropped from run_checks but NOT from the human-readable output — the per-show
    null map is exactly what a person reads the CLI report for."""
    import inspect

    from pipeline import data_health

    assert "results.append(check_optional_null_map(conn))" in inspect.getsource(
        data_health.main
    )


def test_optional_null_map_can_only_ever_pass(monkeypatch) -> None:
    """The premise of both tests above. If this check ever grows a real verdict, it
    belongs back in run_checks and these tests should fail to say so."""
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [
        {"slug": "sop", "episodes": 10, "audio_url_nulls": 10},
    ])
    assert dh.check_optional_null_map(conn=None).status == "pass"


# --- sponsor share (ads as data, 2026-09-02) ---------------------------------------


def _sponsor_rows(monkeypatch, rows):
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: rows)


def test_sponsor_share_passes_at_observed_levels(monkeypatch) -> None:
    """Measured 2026-09-02 over the 30-day window this check scans, with the retag
    applied: AI Daily 5.8% (21/360), Hard Fork 0%, PCHH 0%. Normal must stay quiet."""
    from pipeline.data_health import check_sponsor_share

    _sponsor_rows(monkeypatch, [
        {"slug": "ai-daily-brief", "mentions": 500, "ads": 28},
        {"slug": "hard-fork", "mentions": 100, "ads": 4},
    ])
    result = check_sponsor_share(None)
    assert result.status == "pass"
    assert len(result.details) == 2


def test_sponsor_share_warns_when_the_detector_over_claims(monkeypatch) -> None:
    """A roster parse that starts matching prose shows up here — it quietly caps real
    entities out of the rankings."""
    from pipeline.data_health import check_sponsor_share

    _sponsor_rows(monkeypatch, [{"slug": "ai-daily-brief", "mentions": 100, "ads": 45}])
    result = check_sponsor_share(None)
    assert result.status == "warn"
    assert "45%" in result.details[0]


def test_sponsor_share_fails_only_when_nothing_editorial_got_through(monkeypatch) -> None:
    """100% is not a heavy ad week, it is the 2026-08-23 shape: a pipeline that stopped
    producing editorial content at all."""
    from pipeline.data_health import check_sponsor_share

    _sponsor_rows(monkeypatch, [{"slug": "ai-daily-brief", "mentions": 40, "ads": 40}])
    result = check_sponsor_share(None)
    assert result.status == "fail"
    assert "no editorial content" in result.details[0]


def test_sponsor_share_does_not_judge_a_quiet_window(monkeypatch) -> None:
    """Grace-window discipline: three mentions, two of them ads, is 67% and means
    nothing. A quiet week must never turn into a red run."""
    from pipeline.data_health import check_sponsor_share

    _sponsor_rows(monkeypatch, [{"slug": "hard-fork", "mentions": 3, "ads": 2}])
    result = check_sponsor_share(None)
    assert result.status == "pass"
    assert "too few to judge" in result.details[0]


def test_sponsor_share_is_a_pass_when_no_show_has_recent_episodes(monkeypatch) -> None:
    from pipeline.data_health import check_sponsor_share

    _sponsor_rows(monkeypatch, [])
    assert check_sponsor_share(None).status == "pass"


def test_sponsor_share_watches_podcasts_not_curated_sources() -> None:
    """Blogs carry no ad reads by construction; an ended show has no recent window.
    Both would report a permanent, meaningless 0%."""
    from pipeline.data_health import SPONSOR_SHARE_SHOWS

    assert "ai-daily-brief" in SPONSOR_SHARE_SHOWS
    assert "hard-fork" in SPONSOR_SHARE_SHOWS
    assert "pchh" in SPONSOR_SHARE_SHOWS
    assert "openai-blog" not in SPONSOR_SHARE_SHOWS
    assert "agentic-research" not in SPONSOR_SHARE_SHOWS
    assert "culture-gabfest" not in SPONSOR_SHARE_SHOWS  # ended 2026-07-01
    assert "sop" not in SPONSOR_SHARE_SHOWS  # song extraction, no entity mentions


def test_sponsor_share_is_in_the_standard_check_set() -> None:
    """A check nothing runs is a check that does not exist."""
    import inspect

    from pipeline import data_health

    assert "check_sponsor_share(conn)" in inspect.getsource(data_health.run_checks)


def test_held_episodes_by_show_keeps_max_publish_date_and_empty_shows(monkeypatch) -> None:
    """The two claims the rest of the check leans on: a show with no episodes still gets
    an entry (so the loop never KeyErrors), and a row with a NULL url still counts toward
    `latest` — that is the "(we have X)" date in the Slack line, and it must stay exactly
    the MAX(publish_date) the old aggregate query returned."""
    import pipeline.data_health as dh

    rows = [
        _held_row("tal", None, "No url row", date(2026, 9, 2)),  # NULL url, newest
        _held_row("tal", "u-1", "Held", date(2026, 8, 1)),
        _held_row("tal", "u-2", None, date(2026, 7, 1)),  # NULL title
        _held_row("empty-show", None, None, None),  # LEFT JOIN, show with no episodes
    ]
    monkeypatch.setattr(dh, "_rows", lambda *a, **k: rows)

    held = dh._held_episodes_by_show(conn=None)

    assert held["tal"].latest == date(2026, 9, 2)  # the NULL-url row still counts
    assert held["tal"].urls == {"u-1", "u-2"}  # ...but is not an identity
    # A NULL-url row is still an episode we hold, and title+date is the only way to
    # match it — so it belongs here. A NULL-title row can't be matched either way.
    assert held["tal"].title_dates == {
        ("no url row", date(2026, 9, 2)),
        ("held", date(2026, 8, 1)),
    }
    assert held["empty-show"].latest is None
    assert held["empty-show"].urls == set()


def test_held_episodes_by_show_reads_one_show_when_the_check_is_scoped(monkeypatch) -> None:
    """The music workflow checks one show. Bounding the query by SHOW is the safe
    optimisation; bounding it by DATE is the forbidden one — ended Culture Gabfest still
    serves 15 pre-July episodes, so a rolling window eventually calls them all missing."""
    import pipeline.data_health as dh

    seen: dict = {}

    def fake_rows(conn, sql, params=None):
        seen["sql"], seen["params"] = sql, params
        return []

    monkeypatch.setattr(dh, "_rows", fake_rows)
    dh._held_episodes_by_show(None, {"tal"})

    assert "s.slug = ANY(%s)" in seen["sql"]
    assert seen["params"] == (["tal"],)
    assert "CURRENT_DATE" not in seen["sql"] and "publish_date >" not in seen["sql"]


def test_feed_check_fails_loudly_on_an_unknown_show_slug(monkeypatch) -> None:
    """A typo'd or renamed slug checks nothing. Reporting "Every show's import is caught
    up" for it is a green nobody earned — and pipeline.yml runs this --strict to prove
    the run it just did actually discovered something."""
    result = _feed_check(monkeypatch, rows=[], today=date(2026, 9, 1), slugs=["taal"])

    assert result.status == "fail"
    assert any("unknown show slug(s) taal" in d for d in result.details), result.details

    # `--shows " "` parses to an empty scope — the same silent green by another route.
    empty = _feed_check(monkeypatch, rows=[], today=date(2026, 9, 1), slugs=[])
    assert empty.status == "fail"
    assert any("the scope given was empty" in d for d in empty.details), empty.details


def test_feed_check_names_the_oldest_missing_episodes_first(monkeypatch) -> None:
    """The message says "oldest missing <date>" and then lists episodes; the list has to
    start with that same episode, or the two halves of one sentence disagree."""
    feed = [
        FeedEpisode(f"taddy:{n}", date(2026, 8, day), f"Ep {n}")
        for n, day in [(1, 28), (2, 26), (3, 24), (4, 22)]
    ]
    result = _feed_check(
        monkeypatch,
        rows=[_held_row("pchh", "taddy:held", "Held", date(2026, 8, 29))],
        feed_episodes={"pchh": feed},
        today=date(2026, 9, 1),
        slugs=["pchh"],
    )

    detail = next(d for d in result.details if d.startswith("pchh: BEHIND"))
    assert "oldest missing 2026-08-22" in detail
    assert "missing: 2026-08-22 'Ep 4'; 2026-08-24 'Ep 3'; 2026-08-26 'Ep 2'; +1 more" in detail


# ---- an incomplete batch load is visible (2026-09-03) ----------------------------
#
# The loader now writes its run 'loading' first and flips it to 'completed' on the one
# commit that also lands every mention. These two checks read the two states that leaves
# behind: a completed run whose count disagrees with the CSV it declared, and a run that
# never got to flip.


def test_run_completeness_passes_when_every_run_matches_its_csv(monkeypatch) -> None:
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [])
    result = dh.check_ai_run_completeness(conn=None)
    assert result.status == "pass"


def test_run_completeness_fails_and_names_the_short_run(monkeypatch) -> None:
    """The alert has to be actionable: which run, which show, which batch, and by how
    much — a bare count would send someone hunting through 600+ runs."""
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [{
        "run_id": 641, "slug": "ai-daily-brief",
        "batch_name": "incremental-8430-to-8434",
        "expected_mentions": 20, "actual_mentions": 8,
    }])

    result = dh.check_ai_run_completeness(conn=None)
    assert result.status == "fail"
    assert result.details == [
        "ai-daily-brief run 641 (incremental-8430-to-8434): expected 20, has 8"
    ]


def test_run_completeness_does_not_silently_drop_a_null_expectation() -> None:
    """`WHERE actual <> expected` evaluates to NULL on a null expectation and drops the
    row — the silent skip this check exists to prevent. IS DISTINCT FROM keeps it."""
    import inspect

    import pipeline.data_health as dh

    source = inspect.getsource(dh.check_ai_run_completeness)
    assert "IS DISTINCT FROM" in source
    assert "actual_mentions <> expected_mentions" not in source


def test_run_completeness_skips_runs_written_before_expected_mentions_existed() -> None:
    """The one line between a clean rollout and every historical run flooding red: 628
    runs (2026-09-03) predate expected_mentions and have no honest number to compare."""
    import inspect

    import pipeline.data_health as dh

    source = inspect.getsource(dh.check_ai_run_completeness)
    assert "r.parameters ? 'expected_mentions'" in source


def test_run_completeness_explains_a_malformed_expectation(monkeypatch) -> None:
    """The SQL nulls a non-numeric expected_mentions rather than letting ::int take the
    whole health run down. The detail then has to say what happened — "expected None"
    would leave the reader guessing at the one case IS DISTINCT FROM exists to catch."""
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [{
        "run_id": 641, "slug": "ai-daily-brief", "batch_name": "b",
        "expected_mentions": None, "actual_mentions": 8,
    }])

    result = dh.check_ai_run_completeness(conn=None)
    assert result.status == "fail"
    assert any("not a number (malformed run row); has 8" in d for d in result.details)
    assert not any("expected None" in d for d in result.details)


def test_run_completeness_only_casts_what_is_a_number() -> None:
    """A bare ::int on a malformed jsonb value raises, and _rows has no try/except — one
    bad row would abort every remaining check, not just this one."""
    import inspect

    import pipeline.data_health as dh

    source = inspect.getsource(dh.check_ai_run_completeness)
    assert "jsonb_typeof(r.parameters->'expected_mentions') = 'number'" in source
    # Not redundant: 20.5 is a JSON 'number' and ::int still raises on it.
    assert "r.parameters->>'expected_mentions' ~ '^[0-9]{1,9}$'" in source


def test_run_stuck_loading_passes_when_nothing_is_loading(monkeypatch) -> None:
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [])
    result = dh.check_ai_run_stuck_loading(conn=None)
    assert result.status == "pass"


def test_run_stuck_loading_stays_quiet_for_a_batch_in_flight(monkeypatch) -> None:
    """A load running right now is the system working. Warning on it every time the
    pulse overlaps the entities run is how an alert stops meaning anything."""
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [{
        "run_id": 700, "slug": "ai-daily-brief", "batch_name": "b", "minutes_pending": 2,
    }])

    result = dh.check_ai_run_stuck_loading(conn=None)
    assert result.status == "pass"
    assert "in flight" in result.summary


def test_run_stuck_loading_warns_past_one_load_attempt(monkeypatch) -> None:
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [{
        "run_id": 700, "slug": "ai-daily-brief", "batch_name": "b", "minutes_pending": 15,
    }])

    result = dh.check_ai_run_stuck_loading(conn=None)
    assert result.status == "warn"
    assert dh.AI_RUN_LOADING_WARN_MINUTES < 15 <= dh.AI_RUN_LOADING_FAIL_MINUTES


def test_run_stuck_loading_fails_once_the_load_cannot_still_be_running(monkeypatch) -> None:
    """Each retry deletes and re-inserts the row, so a single 'loading' row can never
    legitimately outlive one attempt of the load step (600s). 45m is abandoned."""
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [{
        "run_id": 700, "slug": "ai-daily-brief",
        "batch_name": "incremental-8430-to-8434", "minutes_pending": 45,
    }])

    result = dh.check_ai_run_stuck_loading(conn=None)
    assert result.status == "fail"
    assert any("run 700 (incremental-8430-to-8434): 45m" in d for d in result.details)


def test_run_stuck_loading_ignores_a_batch_whose_work_is_already_done() -> None:
    """The bug this clause exists for, pinned in SQL.

    A retry deletes the previous attempt's row only when the batch name matches, and the
    name comes from the current unextracted set. Crash on Monday, a new episode on
    Tuesday, and Tuesday's load runs under a DIFFERENT name — it succeeds, Monday's row
    is stranded forever, and an age-only check fails every day from then on, telling
    Kevin to re-run episodes that already loaded. entities.yml runs --strict daily, so
    that is a permanent red and a daily Slack. The check must ask whether the work is
    still undone, not merely how old the row is.
    """
    import inspect

    import pipeline.data_health as dh

    source = inspect.getsource(dh.check_ai_run_stuck_loading)
    assert "NOT EXISTS" in source
    assert "jsonb_array_elements_text" in source
    assert "JOIN ai_mentions m" in source


def test_run_stuck_loading_cannot_be_aborted_by_one_malformed_run_row() -> None:
    """Both guards are load-bearing and neither is obvious, so pin them.

    jsonb_array_elements_text raises "cannot extract elements from a scalar" on a
    present-but-null 'episodes' key, and COALESCE does NOT catch that — `->` returns
    jsonb null, not SQL NULL (verified against Neon, 2026-09-03). _rows has no
    try/except, so one such row would abort every remaining check in the run, not just
    this one. Same for a non-integer element reaching ::int.
    """
    import inspect

    import pipeline.data_health as dh

    source = inspect.getsource(dh.check_ai_run_stuck_loading)
    assert "jsonb_typeof(r.parameters->'episodes') = 'array'" in source
    assert "COALESCE(r.parameters->'episodes'" not in source
    # Bounded, not '+': an 11-digit element overflows int and raises.
    assert "declared.episode_id ~ '^[0-9]{1,9}$'" in source


def test_run_stuck_loading_fail_summary_agrees_with_its_detail_list(monkeypatch) -> None:
    """Details list every loading row, so a bare count of the stuck ones would not add
    up — a reader seeing "1 batch load(s)" above two lines distrusts the whole report."""
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_rows", lambda *a, **k: [
        {"run_id": 700, "slug": "ai-daily-brief", "batch_name": "old", "minutes_pending": 45},
        {"run_id": 701, "slug": "ai-daily-brief", "batch_name": "new", "minutes_pending": 2},
    ])

    result = dh.check_ai_run_stuck_loading(conn=None)
    assert result.status == "fail"
    assert "1 of 2 batch load(s)" in result.summary
    assert len(result.details) == 2


def test_both_new_ai_run_checks_are_in_the_standard_check_set() -> None:
    """A check nothing runs is a check that does not exist."""
    import inspect

    from pipeline import data_health

    source = inspect.getsource(data_health.run_checks)
    assert "check_ai_run_completeness(conn)" in source
    assert "check_ai_run_stuck_loading(conn)" in source

# ---- feed identity: the one documented re-date exception -------------------------


def test_a_redated_legacy_row_is_reported_missing_on_purpose() -> None:
    """The re-date immunity has one documented exception, and it is a trade, not an
    oversight — pinned here so nobody "fixes" it into a title-only match.

    A row still held under a LEGACY url matches only by title+date, so a Taddy re-date
    makes it read as missing: a real FAIL on the daily unscoped --strict run. It clears
    at the show's next import (the title+date lookup misses, the INSERT writes a
    uuid-keyed row, identity takes over).

    Dropping the date would be worse. TAL reruns archival episodes under their ORIGINAL
    titles with NEW dates — 2 of its recent 15 feed rows are archival numbers — so a
    title-only match would call those held while we do not have them: a false PASS on a
    real gap, in the direction this check exists to prevent. A self-clearing false FAIL
    is the defensible side of the trade.
    """
    from pipeline.data_health import _feed_episode_is_held, split_missing_feed_episodes

    # A real one: held under its pre-migration url, so identity can never match it.
    held = _held(("https://www.thisamericanlife.org/anon", "A Big Announcement", date(2024, 10, 16)))
    same_date = FeedEpisode("taddy:uuid-not-in-db", date(2024, 10, 16), "A Big Announcement")
    redated = FeedEpisode("taddy:uuid-not-in-db", date(2024, 10, 17), "A Big Announcement")

    assert _feed_episode_is_held(same_date, held) is True
    assert _feed_episode_is_held(redated, held) is False  # the documented exception
    overdue, _ = split_missing_feed_episodes([redated], held, 2, today=date(2026, 9, 1))
    assert [ep.publish_date for ep in overdue] == [date(2024, 10, 17)]

    # The reason it stays date-keyed: an archival rerun is a DIFFERENT episode under the
    # same title, and it must not be reported as held when we don't have it.
    assert _feed_episode_is_held(
        FeedEpisode("taddy:rerun", date(2026, 8, 24), "A Big Announcement"), held
    ) is False

    # And an episode that carries the identity url is immune either way — that is the
    # asymmetry the docstring in _feed_episode_is_held spells out.
    identity_held = _held(("taddy:uuid-1", "A Big Announcement", date(2024, 10, 16)))
    assert _feed_episode_is_held(
        FeedEpisode("taddy:uuid-1", date(2024, 10, 17), "A Big Announcement"), identity_held
    ) is True


# --- music silence: a show that stops producing SONGS (Phase 5 PR 7, 2026-09-04) ------
#
# The outage this block pins: TAL's website scrape stopped producing song rows in
# January 2026, every Monday run reported success, and the health checks stayed green
# for eight months because they watch EPISODES, not songs.


def _music_check(monkeypatch, *, aggregate_rows, streak_rows, today, ended=frozenset()):
    """Drive check_music_songs_still_arriving with both of its queries stubbed.

    Dispatched by SQL content, not blanket-stubbed: the check makes TWO _rows calls (the
    per-show aggregate, then the episodes in the streak) and a blanket stub would hand
    the aggregate rows to the streak query — the test would keep passing while measuring
    nothing. `ended_show_slugs` is patched because neither music show has ended in real
    config, so that skip branch is otherwise unreachable.

    Returns (result, calls) where calls is [(flattened_sql, params), ...].
    """
    import pipeline.data_health as dh

    calls: list[tuple[str, object]] = []

    def fake_rows(conn, sql, params=None):
        flat = " ".join(sql.split())
        calls.append((flat, params))
        return streak_rows if "WITH anchor AS" in flat else aggregate_rows

    monkeypatch.setattr(dh, "_rows", fake_rows)
    monkeypatch.setattr(dh, "_today", lambda: today)
    monkeypatch.setattr(dh, "ended_show_slugs", lambda: set(ended))
    return dh.check_music_songs_still_arriving(conn=None), calls


def _agg(
    slug,
    *,
    newest_episode,
    newest_with_songs,
    oldest_episode=date(2011, 1, 1),
    last_song_written=None,
):
    """One row as the per-show aggregate query returns it."""
    return {
        "slug": slug,
        "newest_episode": newest_episode,
        "oldest_episode": oldest_episode,
        "newest_with_songs": newest_with_songs,
        "last_song_written": last_song_written,
    }


def _streak(slug, *episodes):
    """Rows as the streak query returns them, from (id, publish_date) pairs."""
    return [
        {"slug": slug, "id": ep_id, "publish_date": d, "title": f"Episode {ep_id}"}
        for ep_id, d in episodes
    ]


def test_music_silence_fails_when_a_show_stops_acquiring_songs(monkeypatch) -> None:
    """TAL as it actually stood on 2026-09-04: episodes arriving weekly, last song on
    2026-05-10, thirteen episodes since with none, and every run green."""
    result, _ = _music_check(
        monkeypatch,
        aggregate_rows=[
            _agg(
                "tal",
                newest_episode=date(2026, 8, 31),
                newest_with_songs=date(2026, 5, 10),
                last_song_written=date(2026, 1, 13),
            )
        ],
        streak_rows=_streak(
            "tal",
            (3040, date(2026, 5, 17)),
            (7845, date(2026, 5, 18)),
            (7421, date(2026, 6, 8)),
            (7420, date(2026, 6, 22)),
            (7419, date(2026, 7, 6)),
            (7418, date(2026, 7, 13)),
            (7417, date(2026, 7, 20)),
            (7416, date(2026, 7, 27)),
            (7526, date(2026, 8, 3)),
            (7837, date(2026, 8, 10)),
            (8168, date(2026, 8, 17)),
            (8532, date(2026, 8, 24)),
            (8843, date(2026, 8, 31)),
        ),
        today=date(2026, 9, 4),
    )

    assert result.status == "fail"
    detail = next(d for d in result.details if d.startswith("tal:"))
    assert "NO NEW SONGS in 117 days" in detail
    assert "newest episode with songs 2026-05-10" in detail
    # 13 ROWS, 12 distinct episodes: 3040 and 7845 are both "887: Two Is One, One
    # Is None!". The predicate counts rows on purpose; the sentence says so.
    assert "13 episode row(s) published since with none" in detail
    assert "duplicate titles counted" in detail
    # Ids, not just a count — the rule PR #44 set for every FAIL in this file.
    assert "ep 3040 (2026-05-17)" in detail
    # The diagnostic that separates "the scraper writes nothing" from "it writes, but
    # only for episodes we already had".
    assert "last song row written 2026-01-13" in detail
    # Slack only ever sees the summary, so the show has to be named there too.
    assert "tal" in result.summary


def test_music_silence_passes_for_a_show_that_is_current(monkeypatch) -> None:
    """SOP on 2026-09-04: the newest episode is also the newest one with songs."""
    result, _ = _music_check(
        monkeypatch,
        aggregate_rows=[
            _agg(
                "sop",
                newest_episode=date(2026, 9, 1),
                newest_with_songs=date(2026, 9, 1),
                last_song_written=date(2026, 9, 2),
            )
        ],
        streak_rows=[],
        today=date(2026, 9, 4),
    )

    assert result.status == "pass"
    assert any("sop: songs current" in d for d in result.details)


def test_music_silence_ignores_a_single_songless_rerun(monkeypatch) -> None:
    """TAL reruns archive episodes that genuinely carry no music credits. One of them
    must never turn the run red — that is why the episode count is a threshold and not
    a trigger."""
    result, _ = _music_check(
        monkeypatch,
        aggregate_rows=[
            _agg(
                "tal",
                newest_episode=date(2026, 8, 31),
                newest_with_songs=date(2026, 8, 24),
                last_song_written=date(2026, 8, 25),
            )
        ],
        streak_rows=_streak("tal", (8843, date(2026, 8, 31))),
        today=date(2026, 9, 30),  # 37 days: well past the day window, streak of 1
    )

    assert result.status == "pass"
    assert any("1 episode row(s) since with none" in d for d in result.details)


def test_music_silence_leaves_the_archive_alone(monkeypatch) -> None:
    """213 of TAL's episodes hold no songs and most are archive episodes with no music
    credits. They sit BEHIND the anchor, so they never enter the streak — and the SQL is
    what guarantees that, so pin the predicate as well as the behaviour."""
    result, calls = _music_check(
        monkeypatch,
        aggregate_rows=[
            _agg(
                "tal",
                newest_episode=date(2026, 8, 31),
                newest_with_songs=date(2026, 8, 31),
                oldest_episode=date(1995, 11, 17),
                last_song_written=date(2026, 8, 31),
            )
        ],
        streak_rows=[],
        today=date(2026, 9, 4),
    )

    assert result.status == "pass"
    streak_sql = next(s for s, _ in calls if "WITH anchor AS" in s)
    # Only episodes NEWER than the newest one with songs may enter the streak.
    assert "e.publish_date > a.newest_with_songs" in streak_sql


def test_music_silence_stays_quiet_inside_the_day_window(monkeypatch) -> None:
    """Three episodes in eleven days is a burst, not a drought — SOP published three in
    three days in June 2026. The day window is what stops the episode count firing."""
    result, _ = _music_check(
        monkeypatch,
        aggregate_rows=[
            _agg(
                "sop",
                newest_episode=date(2026, 6, 18),
                newest_with_songs=date(2026, 6, 7),
                last_song_written=date(2026, 6, 7),
            )
        ],
        streak_rows=_streak(
            "sop",
            (5186, date(2026, 6, 16)),
            (5185, date(2026, 6, 17)),
            (5342, date(2026, 6, 18)),
        ),
        today=date(2026, 6, 18),  # 11 days since the anchor: under both windows
    )

    assert result.status == "pass"


def test_music_silence_warns_one_tier_before_it_fails(monkeypatch) -> None:
    """SOP's worst measured LIVE run: three songless ROWS spanning 14 days, peaking
    2026-02-10 — two distinct episodes (1384 and 2871 share a title) plus 3019. Worth a
    glance, not worth a Slack: only failures Slack and only failures exit non-zero."""
    result, _ = _music_check(
        monkeypatch,
        aggregate_rows=[
            _agg(
                "sop",
                newest_episode=date(2026, 2, 10),
                newest_with_songs=date(2026, 1, 27),
                last_song_written=date(2026, 1, 27),
            )
        ],
        streak_rows=_streak(
            "sop",
            (1384, date(2026, 2, 3)),
            (2871, date(2026, 2, 6)),
            (3019, date(2026, 2, 10)),
        ),
        today=date(2026, 2, 10),  # 14 days: over the WARN window, under the FAIL one
    )

    assert result.status == "warn"
    assert any("no new songs in 14 days" in d for d in result.details)


def test_music_silence_thresholds_are_inclusive_on_both_axes(monkeypatch) -> None:
    """The exact boundary in both directions — the pair a mutation would move."""
    from pipeline.data_health import (
        MUSIC_SILENCE_FAIL_DAYS,
        MUSIC_SILENCE_FAIL_EPISODES,
        MUSIC_SILENCE_WARN_DAYS,
        MUSIC_SILENCE_WARN_EPISODES,
    )

    assert (MUSIC_SILENCE_FAIL_EPISODES, MUSIC_SILENCE_FAIL_DAYS) == (3, 21)
    assert (MUSIC_SILENCE_WARN_EPISODES, MUSIC_SILENCE_WARN_DAYS) == (2, 14)

    def run(streak_len, days):
        anchor = date(2026, 5, 10)
        return _music_check(
            monkeypatch,
            aggregate_rows=[
                _agg("tal", newest_episode=anchor, newest_with_songs=anchor)
            ],
            streak_rows=_streak(
                "tal", *[(9000 + i, date(2026, 5, 20)) for i in range(streak_len)]
            ),
            today=anchor + timedelta(days=days),
        )[0].status

    assert run(3, 21) == "fail"    # exactly on both FAIL thresholds
    assert run(3, 20) == "warn"    # one day short — the day axis holds it back
    assert run(2, 21) == "warn"    # one episode short — the episode axis does
    assert run(2, 14) == "warn"    # exactly on both WARN thresholds
    assert run(2, 13) == "pass"    # one day under the warn window
    assert run(1, 400) == "pass"   # one songless episode is never an alarm


def test_music_silence_fails_a_show_that_has_never_acquired_a_song(monkeypatch) -> None:
    """A music show whose scraper has never produced a row is broken, not new. With no
    anchor the show's own oldest episode is the only honest 'since'."""
    result, _ = _music_check(
        monkeypatch,
        aggregate_rows=[
            _agg(
                "sop",
                newest_episode=date(2026, 9, 1),
                newest_with_songs=None,
                oldest_episode=date(2026, 1, 1),
                last_song_written=None,
            )
        ],
        streak_rows=_streak(
            "sop",
            (1, date(2026, 1, 1)),
            (2, date(2026, 2, 1)),
            (3, date(2026, 3, 1)),
        ),
        today=date(2026, 9, 4),
    )

    assert result.status == "fail"
    detail = next(d for d in result.details if d.startswith("sop:"))
    assert "NO song has ever been acquired" in detail
    assert "no song rows at all" in detail


def test_music_silence_survives_a_show_with_no_dated_episodes(monkeypatch) -> None:
    """Two NULL shapes, neither of which may crash the daily run: a row with no dates to
    measure against, and a show absent from the aggregate entirely."""
    result, _ = _music_check(
        monkeypatch,
        aggregate_rows=[
            _agg("sop", newest_episode=None, newest_with_songs=None, oldest_episode=None)
        ],
        streak_rows=[],
        today=date(2026, 9, 4),
    )

    assert result.status == "pass"
    assert any("sop: no dated episodes to measure against" in d for d in result.details)
    # tal never appeared in the aggregate at all.
    assert any("tal: no dated episodes yet (skipped)" in d for d in result.details)


def test_music_silence_skips_a_show_that_has_ended(monkeypatch) -> None:
    """A concluded show can never acquire another song; failing forever is how an alert
    stops meaning anything (same reasoning as check_episode_freshness)."""
    result, _ = _music_check(
        monkeypatch,
        aggregate_rows=[
            _agg("tal", newest_episode=date(2026, 8, 31), newest_with_songs=date(2020, 1, 1))
        ],
        streak_rows=_streak("tal", *[(9000 + i, date(2026, 8, 1)) for i in range(9)]),
        today=date(2026, 9, 4),
        ended={"tal"},
    )

    assert result.status == "pass"
    assert any("tal: show ended" in d for d in result.details)


def test_music_silence_watches_the_spotify_shows_and_asks_neon_for_only_those() -> None:
    """Derived from show_config, never a hardcoded pair of playlist ids — so onboarding
    a third music show cannot silently leave it unwatched."""
    from pipeline.data_health import MUSIC_SILENCE_SHOWS
    from pipeline.show_config import shows_with_spotify

    assert MUSIC_SILENCE_SHOWS == ("sop", "tal")
    assert MUSIC_SILENCE_SHOWS == tuple(sorted(c.slug for c in shows_with_spotify()))
    for other in ("ai-daily-brief", "pchh", "hard-fork", "openai-blog", "culture-gabfest"):
        assert other not in MUSIC_SILENCE_SHOWS


def test_music_silence_scopes_both_queries_to_the_music_shows(monkeypatch) -> None:
    """Both queries must be scoped, not just one: an unscoped streak query would drag
    every entity show's episodes through a check about music."""
    _, calls = _music_check(
        monkeypatch,
        aggregate_rows=[],
        streak_rows=[],
        today=date(2026, 9, 4),
    )

    assert len(calls) == 2
    for sql, params in calls:
        assert "s.slug = ANY(%s)" in sql
        assert params == [["sop", "tal"]]


def test_music_silence_fail_caps_the_ids_it_lists(monkeypatch) -> None:
    """A show that has never scraped would otherwise dump hundreds of ids into Slack."""
    result, _ = _music_check(
        monkeypatch,
        aggregate_rows=[
            _agg("tal", newest_episode=date(2026, 9, 1), newest_with_songs=date(2026, 1, 1))
        ],
        streak_rows=_streak("tal", *[(9000 + i, date(2026, 2, 1)) for i in range(25)]),
        today=date(2026, 9, 4),
    )

    detail = next(d for d in result.details if d.startswith("tal:"))
    assert "25 episode row(s) published since with none" in detail  # count stays exact
    assert "+15 more" in detail                                  # only the naming is capped
    assert "ep 9010" not in detail


def test_music_silence_is_in_the_standard_check_set() -> None:
    """A check nothing runs is a check that does not exist — and this one only earns its
    keep by Slacking from the daily --strict run in entities.yml."""
    import inspect

    from pipeline import data_health

    assert "check_music_songs_still_arriving(conn)" in inspect.getsource(
        data_health.run_checks
    )


def test_r4_8_a_failed_create_the_sync_stopped_trying_does_not_fail_forever(monkeypatch) -> None:
    """If an entity loses every mention (a replaced batch), sync_notion never selects it
    again, so its 'failed' mark would fail this check forever. An entity with no mentions
    is explicitly ineligible and doesn't count (round 5 replaced the age gate with this)."""
    from datetime import date as _date

    _patch_notion_freshness(
        monkeypatch, transcript_rows=[], stale_entity_rows=[], failed_entities=1,
        failed_create_rows=[{"id": 5, "canonical_name": "Cursor", "last_try": _date(2026, 9, 12),
                             "has_mentions": False}],
    )
    assert check_notion_sync_freshness(conn=None).status != "fail"


def test_r5_4_a_failed_create_still_eligible_stays_a_failure_however_old(monkeypatch) -> None:
    from datetime import date as _date

    _patch_notion_freshness(
        monkeypatch, transcript_rows=[], stale_entity_rows=[], failed_entities=1,
        failed_create_rows=[{"id": 5, "canonical_name": "Cursor", "last_try": _date(2026, 9, 12),
                             "since_try": timedelta(days=10), "has_mentions": True}],
    )
    assert check_notion_sync_freshness(conn=None).status == "fail"


def test_a_show_no_longer_collected_is_neither_stale_nor_behind(monkeypatch) -> None:
    """Hard Fork keeps publishing after we stopped importing it (Kevin's choice of Machine
    Gods); failing its feed or staleness check every day would be noise nobody can clear."""
    result = _feed_check(
        monkeypatch,
        rows=[_held_row("hard-fork", "g-old", "Held", date(2026, 11, 20))],
        feed_episodes={"hard-fork": [FeedEpisode("g-new", date(2026, 12, 20), "New")]},
        today=date(2027, 1, 10),
        slugs=["hard-fork"],
    )
    assert result.status == "pass"
    assert any("not collected since" in d for d in result.details)


def test_the_feed_check_counts_held_what_the_importer_counts_held(monkeypatch) -> None:
    """A row held under a legacy url with a curly-quote title, a day off: the importer
    matches it (and so will never insert it), so the check must not call it missing."""
    result = _feed_check(
        monkeypatch,
        rows=[_held_row("tal", "https://www.thisamericanlife.org/902/x", "902: Jensen’s Fall", date(2026, 11, 22))],
        feed_episodes={"tal": [FeedEpisode("46259 at x", date(2026, 11, 23), "902: Jensen's Fall", "46259 at x")]},
        today=date(2026, 12, 10),
        slugs=["tal"],
    )
    assert result.status == "pass", result.details


def test_weekend_recaps_without_transcripts_do_not_read_as_a_lag(monkeypatch) -> None:
    """Friday has its transcript, Saturday's and Sunday's 5-minute recaps expect none, and
    Monday's is still inside the window. Nothing is late."""
    import pipeline.data_health as dh

    coverage_rows = [{
        "slug": "ai-daily-brief", "episodes": 1200, "transcripts": 1197, "missing_transcripts": 3,
        "latest_episode": date(2026, 11, 30), "latest_transcript": date(2026, 11, 27),
    }]
    missing_rows = [
        {"slug": "ai-daily-brief", "publish_date": date(2026, 11, 28), "duration_seconds": 356},
        {"slug": "ai-daily-brief", "publish_date": date(2026, 11, 29), "duration_seconds": 340},
        {"slug": "ai-daily-brief", "publish_date": date(2026, 11, 30), "duration_seconds": 1600},
    ]
    monkeypatch.setattr(dh, "_rows", lambda conn, sql, params=None: missing_rows if "et.id IS NULL AND s.slug = ANY" in sql else coverage_rows)
    monkeypatch.setattr(dh, "_today", lambda: date(2026, 11, 30))
    result = dh.check_transcript_coverage(conn=None)
    assert result.status == "pass", result.details


# --- the Spotify sign-in countdown: its own check, its own issue (#98 review) ----------


def test_the_sign_in_countdown_runs_only_where_the_music_run_left_a_date(monkeypatch, tmp_path) -> None:
    """Outside pipeline.yml's feed_check step nothing recorded a date: no check at all,
    rather than a made-up pass that would close a real issue."""
    from pipeline.data_health import check_spotify_signin

    monkeypatch.delenv("ALERT_DETAILS_DIR", raising=False)
    assert check_spotify_signin() is None
    monkeypatch.setenv("ALERT_DETAILS_DIR", str(tmp_path))
    assert check_spotify_signin() is None


def test_the_sign_in_countdown_fails_three_weeks_out_with_its_own_name(monkeypatch, tmp_path) -> None:
    """Its own check name is its own issue ("Spotify's sign-in ends soon"), not the
    import's "failed" one; the import step stays green while songs still arrive."""
    from pipeline.alert_guides import CHECK_GUIDES
    from pipeline.common import record_spotify_signin
    from pipeline.data_health import check_spotify_signin

    monkeypatch.setenv("ALERT_DETAILS_DIR", str(tmp_path))
    record_spotify_signin(date(2027, 6, 12))

    calm = check_spotify_signin(today=date(2027, 5, 1))
    assert (calm.name, calm.status) == ("spotify_signin_countdown", "pass")
    soon = check_spotify_signin(today=date(2027, 6, 2))
    assert soon.status == "fail" and "in 10 day(s), on 2027-06-12" in soon.summary
    assert soon.details == []  # the alert prints the summary and the details: said once
    assert "spotify_signin_countdown" in CHECK_GUIDES


def test_an_unstamped_sign_in_is_said_but_opens_no_issue(monkeypatch, tmp_path) -> None:
    from pipeline.common import record_spotify_signin
    from pipeline.data_health import check_spotify_signin

    monkeypatch.setenv("ALERT_DETAILS_DIR", str(tmp_path))
    record_spotify_signin(None)
    assert check_spotify_signin().status == "warn"


# --- the GitHub key that starts every run: its countdown, read live off the timer --------


def _timer_says(monkeypatch, github_key) -> None:
    import pipeline.data_health as dh

    monkeypatch.setattr(dh, "_trigger_health", lambda: {"worker": "list-maker-cron", "github_key": github_key})


# The two forms GitHub sends the date in (go-github's parseTokenExpiration reads both).
@pytest.mark.parametrize("ends_at", ["2027-01-20 06:00:00 UTC", "2027-01-19 23:00:00 -0600"])
def test_the_github_key_is_warned_about_at_21_days_and_not_at_22(monkeypatch, ends_at) -> None:
    from pipeline.data_health import check_github_key

    _timer_says(monkeypatch, {"read_at": "2026-12-29T20:30:02Z", "ends_at": ends_at})

    calm = check_github_key(today=date(2026, 12, 29))
    assert (calm.name, calm.status) == ("github_key_countdown", "pass")
    assert "22 days left" in calm.summary

    soon = check_github_key(today=date(2026, 12, 30))
    assert soon.status == "fail" and "in 21 day(s), on 2027-01-20" in soon.summary


def test_a_renewed_github_key_goes_quiet_by_itself(monkeypatch) -> None:
    """The date is GitHub's, off the key in use: nothing in this repo changes at a renewal."""
    from pipeline.data_health import check_github_key

    _timer_says(monkeypatch, {"read_at": "2026-12-31T20:30:02Z", "ends_at": "2027-12-31 18:00:00 UTC"})
    assert check_github_key(today=date(2026, 12, 31)).status == "pass"


def test_an_unreadable_github_key_date_is_said_out_loud(monkeypatch) -> None:
    """It fails, so it opens an issue: a warning reaches nobody, and the key would then
    end unannounced. Each case says which of them it is."""
    import requests

    import pipeline.data_health as dh

    def reason(github_key) -> str:
        _timer_says(monkeypatch, github_key)
        result = dh.check_github_key(today=date(2026, 12, 25))
        assert result.status == "fail"
        assert result.summary.startswith("Nobody would be warned before the GitHub key")
        return result.summary

    assert "no answer from GitHub on record" in reason(None)
    assert "had no end date" in reason({"read_at": "2026-12-25T20:30:02Z", "ends_at": None})
    assert "in a new form, 'next January'" in reason({"read_at": "2026-12-25T20:30:02Z", "ends_at": "next January"})

    monkeypatch.setattr(dh, "_trigger_health", lambda: {"worker": "list-maker-cron"})
    old_timer = dh.check_github_key()
    assert old_timer.status == "fail" and "needs a deploy" in old_timer.summary

    def unreachable():
        raise requests.ConnectionError("no route")

    monkeypatch.setattr(dh, "_trigger_health", unreachable)
    silent_timer = dh.check_github_key()
    assert silent_timer.status == "fail" and "didn't answer (no route)" in silent_timer.summary


def test_one_dropped_request_to_the_timer_is_not_news(monkeypatch) -> None:
    import requests

    import pipeline.data_health as dh

    class Answer:
        def raise_for_status(self) -> None: ...

        def json(self) -> dict:
            return {"github_key": {"ends_at": "2028-01-01 00:00:00 UTC"}}

    answers = [requests.ConnectionError("dropped"), Answer()]

    def fake_get(url, timeout):
        assert url == dh.TRIGGER_HEALTH_URL
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(dh.requests, "get", fake_get)
    monkeypatch.setattr(dh.time, "sleep", lambda seconds: None)
    assert dh.check_github_key(today=date(2026, 12, 25)).status == "pass"
    assert answers == []


def test_the_renewal_steps_the_warning_links_to_exist() -> None:
    """The warning's link is Kevin's one move: its heading must stay where it points."""
    from pathlib import Path

    from pipeline.data_health import GITHUB_KEY_HOWTO

    page, anchor = GITHUB_KEY_HOWTO.rsplit("/blob/main/", 1)[1].split("#")
    headings = [line.lstrip("# ").strip().lower().replace(" ", "-")
                for line in (Path(__file__).resolve().parents[1] / page).read_text().splitlines()
                if line.startswith("#")]
    assert anchor in headings
