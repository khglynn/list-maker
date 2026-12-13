"""TAL episode discovery in the music orchestrator.

TAL had no discovery step: its scraper starts from rows already in `episodes`, so
it could only fill songs for episodes something else had inserted. Nothing did, and
TAL drifted 6 episodes behind its feed while every Monday run reported success.
These tests pin the discovery call, and pin that a discovery failure is LOUD —
the original bug was silence, not a crash.
"""

import subprocess

import pytest

from pipeline import run_pipeline


class _Completed:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _patch_counts(monkeypatch, counts: list[int]) -> None:
    """count_tal_episodes is called before and after the import."""
    monkeypatch.setattr(run_pipeline, "count_tal_episodes", lambda: counts.pop(0))


def test_discovery_invokes_the_feed_importer_for_tal(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _Completed(stdout="[tal] done: imported=2")

    monkeypatch.setattr(subprocess, "run", fake_run)
    _patch_counts(monkeypatch, [889, 891])

    result = run_pipeline.discover_tal_episodes(dry_run=False)

    assert len(calls) == 1
    cmd = calls[0]
    assert "import_feed.py" in " ".join(cmd) and "taddy" not in " ".join(cmd)
    assert "--shows" in cmd and "tal" in cmd
    # Bounded: never sweep the whole archive on a routine run.
    assert "--limit" in cmd and "--backfill" not in cmd
    assert result["discovered"] == 2


def test_discovery_reports_zero_rather_than_staying_quiet(monkeypatch) -> None:
    """A week with no new episodes must still SAY so — 'discovered 0' every week is
    the signal that discovery itself has broken, which is what we missed for 10 weeks."""
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Completed(stdout=""))
    _patch_counts(monkeypatch, [889, 889])

    assert run_pipeline.discover_tal_episodes(dry_run=False)["discovered"] == 0


def test_discovery_is_skipped_on_dry_run(monkeypatch) -> None:
    def fail(*a, **k):  # a dry run must not touch the feed or the DB
        raise AssertionError("dry run must not shell out")

    monkeypatch.setattr(subprocess, "run", fail)

    assert run_pipeline.discover_tal_episodes(dry_run=True)["dry_run"] is True


def test_discovery_failure_raises_instead_of_passing_silently(monkeypatch) -> None:
    """The whole defect was a green run that discovered nothing. A non-zero exit
    must reach run_pipeline's handler, which marks the run failed and Slacks."""
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: _Completed(returncode=1, stderr="feed 500")
    )
    _patch_counts(monkeypatch, [889, 889])

    with pytest.raises(RuntimeError, match="TAL episode discovery failed"):
        run_pipeline.discover_tal_episodes(dry_run=False)


# ---------------------------------------------------------------------------
# Partial step failures redden the run without aborting it
#
# A Monday where Firecrawl failed on every page used to exit 0: the scrape returned a
# summary listing the failures, nothing raised, and pipeline.yml's Slack step is
# `if: failure()`. "Found no work" and "could not do the work" reported identically —
# the same shape as the outage this arc exists to close.
# ---------------------------------------------------------------------------

def _music_show(monkeypatch, scrape_result: dict, sync_result: dict | None = None,
                signin_warning: str | None = None) -> dict:
    """Run the orchestrator for TAL with every step faked. No network, no DB, and no
    reading of a real Spotify token cache on whatever machine runs the tests."""
    ran: list[str] = []
    monkeypatch.setattr(run_pipeline, "spotify_signin_warning", lambda cache_path=None: signin_warning)

    def _scrape(show_id, dry_run, yes):
        ran.append("scrape")
        return scrape_result

    def _match(show_id, dry_run, cache_path):
        ran.append("match")
        return {"high": 1, "medium": 0, "low": 0, "not_found": 0}

    def _sync(show_id, dry_run, cache_path):
        ran.append("sync")
        return {"added": 1} if sync_result is None else sync_result

    monkeypatch.setattr(run_pipeline, "run_scrape", _scrape)
    monkeypatch.setattr(run_pipeline, "run_match", _match)
    monkeypatch.setattr(run_pipeline, "run_sync", _sync)

    summary = run_pipeline.run_pipeline(show_id=2, dry_run=False, yes=True)
    summary["_ran"] = ran
    return summary


def test_a_scrape_with_fetch_failures_fails_the_run(monkeypatch) -> None:
    """Non-zero exit is what makes pipeline.yml's `if: failure()` Slack step fire."""
    summary = _music_show(monkeypatch, {"fetched": 0, "failures": 24, "errors": ["boom"]})

    assert summary["success"] is False
    assert summary["step_failures"] == [{"step": "scrape", "failures": 24}]
    assert "24" in summary["error"]


def test_fetch_failures_do_not_throw_away_the_pages_that_worked(monkeypatch) -> None:
    """Red AND useful. Raising on the first failure would strand every page that did come
    back — unparsed, uninserted, unmatched, unsynced — until someone noticed by hand."""
    summary = _music_show(monkeypatch, {"fetched": 20, "failures": 4, "errors": ["boom"]})

    assert summary["_ran"] == ["scrape", "match", "sync"], "match and sync must still run"
    assert summary["steps"]["sync"] == {"added": 1}
    assert summary["success"] is False


def test_unresolved_only_does_not_redden_the_run(monkeypatch) -> None:
    """Row 7422 has no page url anywhere and never will. Counting it would fail the run
    every single Monday — an alert that can never be cleared is how a real one gets
    ignored. It is already printed and counted as `unresolved`."""
    summary = _music_show(
        monkeypatch,
        {"fetched": 23, "failures": 0, "unresolved": 1, "errors": ["No page URL for 7422"]},
    )

    assert summary["success"] is True
    assert "step_failures" not in summary


# --- a partial playlist sync is a failed run (Kevin's call, 2026-09-04) --------------


_CLEAN_SCRAPE = {"fetched": 23, "failures": 0}


def test_a_partial_playlist_sync_fails_the_run(monkeypatch) -> None:
    """250 tracks in, 150 added, exit 0 was the old behaviour — the music twin of the
    scrape case above. `failures` is the one key that turns a half-written sync into a
    non-zero exit, which is what makes pipeline.yml's `if: failure()` Slack step fire."""
    summary = _music_show(
        monkeypatch,
        _CLEAN_SCRAPE,
        {"db_tracks": 250, "added": 150, "failed_tracks": 100, "failures": 1},
    )

    assert summary["success"] is False
    assert summary["step_failures"] == [{"step": "sync", "failures": 1}]
    assert "sync" in summary["error"]


def test_a_truncated_playlist_read_fails_the_run(monkeypatch) -> None:
    """The sync refuses to add anything on a partial diff and reports one failure. A
    skipped sync that exits 0 would be the same silence in a new place."""
    summary = _music_show(
        monkeypatch,
        _CLEAN_SCRAPE,
        {"db_tracks": 102, "existing_tracks": 100, "added": 0, "failures": 1},
    )

    assert summary["success"] is False
    assert summary["step_failures"] == [{"step": "sync", "failures": 1}]


def test_a_clean_sync_still_passes(monkeypatch) -> None:
    """The control. A sync that reports zero failures must stay green — otherwise the
    alarm fires every Monday and stops meaning anything."""
    summary = _music_show(
        monkeypatch,
        _CLEAN_SCRAPE,
        {"db_tracks": 250, "added": 250, "failed_tracks": 0, "failures": 0},
    )

    assert summary["success"] is True
    assert "step_failures" not in summary


def test_a_failing_sync_does_not_throw_away_the_scrape_and_match(monkeypatch) -> None:
    """Red AND useful, the same discipline the scrape path follows: the songs that were
    scraped and matched are already in Neon, and the next run adds them to the playlist.
    Failing the run must not mean discarding that."""
    summary = _music_show(
        monkeypatch,
        _CLEAN_SCRAPE,
        {"db_tracks": 250, "added": 150, "failed_tracks": 100, "failures": 1},
    )

    assert summary["_ran"] == ["scrape", "match", "sync"]
    assert summary["steps"]["match"] == {"high": 1, "medium": 0, "low": 0, "not_found": 0}
    assert summary["steps"]["sync"]["added"] == 150  # the good work is still reported


def test_both_a_bad_scrape_and_a_bad_sync_are_each_recorded(monkeypatch) -> None:
    """Two failing steps must both appear — a run that only ever reports the first
    failure hides the second one behind it."""
    summary = _music_show(
        monkeypatch,
        {"fetched": 20, "failures": 4, "errors": ["boom"]},
        {"db_tracks": 250, "added": 150, "failed_tracks": 100, "failures": 1},
    )

    assert summary["success"] is False
    assert summary["step_failures"] == [
        {"step": "scrape", "failures": 4},
        {"step": "sync", "failures": 1},
    ]


def test_a_clean_scrape_stays_green(monkeypatch) -> None:
    summary = _music_show(monkeypatch, {"fetched": 3, "failures": 0, "errors": []})

    assert summary["success"] is True
    assert summary["error"] is None


def test_record_step_failures_is_generic_across_steps() -> None:
    """One key, any step. A sync PR that surfaces dropped playlist batches sets
    `failures` and needs no change in run_pipeline."""
    summary = {"success": True, "error": None}

    run_pipeline.record_step_failures(summary, "sync", {"added": 40, "failures": 60})

    assert summary["success"] is False
    assert summary["step_failures"] == [{"step": "sync", "failures": 60}]
    assert run_pipeline.STEP_FAILURE_KEY == "failures"


def test_record_step_failures_tolerates_a_step_that_returns_nothing() -> None:
    summary = {"success": True, "error": None}

    run_pipeline.record_step_failures(summary, "scrape", None)
    run_pipeline.record_step_failures(summary, "scrape", {})

    assert summary["success"] is True


# --- the Spotify sign-in: warned before it ends, explained when it has (2026-12) -------


def test_a_sign_in_that_ends_soon_reddens_a_working_run(monkeypatch) -> None:
    """Spotify ends a sign-in 180 days after it was made; the June one died on 12-08 with
    no warning and both music runs went red for a week. Red three weeks early, while the
    run still works, is the only signal that reaches a person before the playlists stop."""
    summary = _music_show(monkeypatch, _CLEAN_SCRAPE, signin_warning="Spotify sign-in ends in 5 day(s)")

    assert summary["_ran"] == ["scrape", "match", "sync"], "the warning must not cost the run its work"
    assert summary["success"] is False
    assert summary["error"] == "Spotify sign-in ends in 5 day(s)"


def test_the_sign_in_warning_keeps_another_failure_beside_it(monkeypatch) -> None:
    summary = _music_show(monkeypatch, {"fetched": 0, "failures": 2}, signin_warning="sign-in ends soon")

    assert summary["error"] == "scrape: 2 item(s) failed; sign-in ends soon"


def test_a_failed_run_leaves_its_reason_for_the_announce_step(monkeypatch, tmp_path) -> None:
    """Issue #96 said "the step failed" while the log said why. pipeline.txt is the why."""
    monkeypatch.setenv("ALERT_DETAILS_DIR", str(tmp_path))
    monkeypatch.setattr(run_pipeline, "load_env", lambda: None)
    monkeypatch.setattr("sys.argv", ["run_pipeline.py", "--show-id", "1", "--yes"])
    monkeypatch.setattr(run_pipeline, "run_pipeline", lambda **kw: {
        "show_id": 1, "show_name": "Switched On Pop", "success": False,
        "error": "Matching failed: Spotify sign-in no longer works (Refresh token revoked)"})

    with pytest.raises(SystemExit):
        run_pipeline.main()
    assert (tmp_path / "pipeline.txt").read_text() == (
        "Switched On Pop: Matching failed: Spotify sign-in no longer works (Refresh token revoked)")


def test_the_warning_survives_spotipy_rewriting_the_cache_mid_run(monkeypatch, tmp_path) -> None:
    """Review of #98: every scheduled run starts with an hour-old access token, so the
    first Spotify call refreshes it and spotipy saves Spotify's reply over the cache file,
    without the sign-in stamp. Read after the match, the countdown found nothing. No stub
    here: a real stamped cache, rewritten by the fake match the way spotipy does it."""
    import json
    from datetime import datetime, timedelta, timezone

    cache = tmp_path / ".cache"
    signed_in = datetime.now(timezone.utc) - timedelta(days=170)  # 10 days left
    cache.write_text(json.dumps({"refresh_token": "r", "authorized_at": signed_in.isoformat()}))

    def _match_that_refreshes(show_id, dry_run, cache_path):
        cache.write_text(json.dumps({"access_token": "new", "refresh_token": "r", "expires_at": 1}))
        return {"high": 0}

    monkeypatch.setattr(run_pipeline, "run_scrape", lambda show_id, dry_run, yes: dict(_CLEAN_SCRAPE))
    monkeypatch.setattr(run_pipeline, "run_match", _match_that_refreshes)
    monkeypatch.setattr(run_pipeline, "run_sync", lambda show_id, dry_run, cache_path: {"added": 0})

    summary = run_pipeline.run_pipeline(show_id=2, dry_run=False, yes=True, cache_path=str(cache))

    assert summary["success"] is False
    assert "Spotify sign-in ends in 10 day(s)" in summary["error"]
