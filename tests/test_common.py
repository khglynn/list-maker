"""Shared logging foundation (Workstream A5)."""

import logging

import pytest

from pipeline.common import ensure_spotify_token, get_logger, post_slack


def test_get_logger_is_idempotent_and_configured(monkeypatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    name = "pipeline.test.a5"
    logging.getLogger(name).handlers.clear()  # clean slate

    first = get_logger(name)
    assert first.level == logging.DEBUG
    assert len(first.handlers) == 1
    assert first.propagate is False

    # Repeated calls don't stack handlers (idempotent).
    second = get_logger(name)
    assert second is first
    assert len(second.handlers) == 1


def test_get_logger_defaults_to_info(monkeypatch) -> None:
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    name = "pipeline.test.a5_default"
    logging.getLogger(name).handlers.clear()
    assert get_logger(name).level == logging.INFO


def test_get_logger_falls_back_on_bogus_level(monkeypatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "NONSENSE")
    name = "pipeline.test.a5_bogus"
    logging.getLogger(name).handlers.clear()
    assert get_logger(name).level == logging.INFO


def test_with_no_address_slack_is_off_and_nothing_is_owed(monkeypatch) -> None:
    """2026-12-26: Kevin retired the channel. False would fail the pulse and the intake for a
    post nobody wants; a set address that doesn't answer still says False (below)."""
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    assert post_slack("hello") is True


def test_a_set_address_that_refuses_is_a_post_that_did_not_go(monkeypatch) -> None:
    import requests

    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.test/x")

    def refused(url, json=None, timeout=None):
        raise requests.ConnectionError("no")

    monkeypatch.setattr(requests, "post", refused)
    assert post_slack("hello") is False


def test_post_slack_posts_when_webhook_set(monkeypatch) -> None:
    import requests

    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.test/x")
    sent = {}

    class _Resp:
        def raise_for_status(self):
            return None

    def fake_post(url, json=None, timeout=None):
        sent["url"] = url
        sent["text"] = json["text"]
        return _Resp()

    monkeypatch.setattr(requests, "post", fake_post)
    assert post_slack("hello") is True
    assert sent == {"url": "https://hooks.slack.test/x", "text": "hello"}


# --- ensure_spotify_token (Workstream E — Spotify auth fail-fast hardening) ---


class _FakeStdin:
    """Stand-in for sys.stdin so tests control isatty() (CI vs real terminal)."""

    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class _FakeAuthManager:
    """Minimal SpotifyOAuth stand-in for ensure_spotify_token."""

    def __init__(self, *, token, expired: bool) -> None:
        self._token = token
        self._expired = expired
        self.refreshed_with = None

    def get_cached_token(self):
        return self._token

    def is_token_expired(self, token) -> bool:
        return self._expired

    def refresh_access_token(self, refresh_token):
        self.refreshed_with = refresh_token
        return {"access_token": "new", "refresh_token": refresh_token}


def test_ensure_spotify_token_valid_passes() -> None:
    am = _FakeAuthManager(token={"access_token": "a", "refresh_token": "r"}, expired=False)
    ensure_spotify_token(am)  # valid → no raise, no refresh
    assert am.refreshed_with is None


def test_ensure_spotify_token_expired_refreshes() -> None:
    am = _FakeAuthManager(token={"access_token": "a", "refresh_token": "r"}, expired=True)
    ensure_spotify_token(am)  # expired but refreshable → no raise
    assert am.refreshed_with == "r"


def test_ensure_spotify_token_refresh_returns_none_headless_raises(monkeypatch) -> None:
    # spotipy may return None/empty (not raise) on a failed refresh — still no usable token.
    monkeypatch.setattr("sys.stdin", _FakeStdin(tty=False))
    am = _FakeAuthManager(token={"access_token": "a", "refresh_token": "r"}, expired=True)
    am.refresh_access_token = lambda refresh_token: None
    with pytest.raises(RuntimeError, match="sign in again"):
        ensure_spotify_token(am)


def test_ensure_spotify_token_refresh_failure_headless_raises(monkeypatch) -> None:
    monkeypatch.setattr("sys.stdin", _FakeStdin(tty=False))
    am = _FakeAuthManager(token={"access_token": "a", "refresh_token": "r"}, expired=True)

    def _boom(refresh_token):
        raise RuntimeError("spotify refresh boom")

    am.refresh_access_token = _boom
    with pytest.raises(RuntimeError, match="sign in again"):
        ensure_spotify_token(am)


def test_ensure_spotify_token_missing_headless_raises(monkeypatch) -> None:
    monkeypatch.setattr("sys.stdin", _FakeStdin(tty=False))
    am = _FakeAuthManager(token=None, expired=True)
    with pytest.raises(RuntimeError, match="sign in again"):
        ensure_spotify_token(am)


def test_ensure_spotify_token_missing_interactive_passes(monkeypatch) -> None:
    # A real terminal → let spotipy run its interactive flow (local re-auth still works).
    monkeypatch.setattr("sys.stdin", _FakeStdin(tty=True))
    am = _FakeAuthManager(token=None, expired=True)
    ensure_spotify_token(am)  # no raise


def test_spotify_has_one_builder_with_the_canonical_scope(monkeypatch) -> None:
    """These scripts share ONE token cache; per-script scopes mint tokens the
    others reject (the 2026-06-11 incident: a user-library-read re-auth broke
    the playlist sync). Since 2026-12 there is one builder, common.spotify_auth_manager;
    a SpotifyOAuth( anywhere else in the pipeline is a second builder returning."""
    from pathlib import Path

    from pipeline import common

    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "secret")
    built = common.spotify_auth_manager("/tmp/x", open_browser=False)
    assert set(built.scope.split()) == set(common.SPOTIFY_SCOPE.split())
    # Anchored on the module, not the working directory: run from anywhere else, a
    # relative Path("pipeline") reads nothing and the guard passes without looking.
    pipeline_dir = Path(common.__file__).resolve().parent
    scanned = [p for p in pipeline_dir.rglob("*.py")
               if not any("venv" in part or part == "site-packages" for part in p.parts)]
    assert {"spotify_match.py", "sync_playlist.py"} <= {p.name for p in scanned}
    for path in scanned:
        if path.name != "common.py":
            assert "SpotifyOAuth(" not in path.read_text(), f"{path}: build through common.spotify_auth_manager"


class _RefusedSignin(Exception):
    """What spotipy raises when Spotify refuses the refresh token (SpotifyOauthError)."""

    error = "invalid_grant"
    error_description = "Refresh token expired"


def test_a_sign_in_spotify_refused_says_how_to_fix_it_even_in_a_terminal(monkeypatch) -> None:
    """2026-12-09: spotipy refreshed inside get_cached_token, the refusal escaped as a bare
    SpotifyOauthError, and the issue said only "the music import failed". No flow in this
    process can fix a refused sign-in, so it raises everywhere, with the fix in the text."""
    from pipeline.common import SpotifySigninExpired

    monkeypatch.setattr("sys.stdin", _FakeStdin(tty=True))
    am = _FakeAuthManager(token=None, expired=True)

    def _refused():
        raise _RefusedSignin()

    am.get_cached_token = _refused
    with pytest.raises(SpotifySigninExpired, match=r"Refresh token expired.*180 days.*spotify_reauth\.py"):
        ensure_spotify_token(am)


def test_other_spotify_errors_are_not_dressed_up_as_an_ended_sign_in(monkeypatch) -> None:
    am = _FakeAuthManager(token=None, expired=True)

    def _network():
        raise ConnectionError("accounts.spotify.com unreachable")

    am.get_cached_token = _network
    with pytest.raises(ConnectionError):
        ensure_spotify_token(am)


# ---- the 180-day countdown (Spotify's refresh-token expiry, enforced 2026-07-20) ----

def _cache(tmp_path, **fields) -> str:
    import json

    path = tmp_path / ".cache"
    path.write_text(json.dumps({"access_token": "a", "refresh_token": "r", **fields}))
    return str(path)


def test_the_sign_in_runs_out_180_days_after_it_was_made(tmp_path) -> None:
    from datetime import date

    from pipeline.common import spotify_signin_due

    assert spotify_signin_due(_cache(tmp_path, authorized_at="2026-12-14T03:00:00+00:00")) == date(2027, 6, 12)


def test_a_cache_without_a_sign_in_date_has_no_end_date(tmp_path) -> None:
    from datetime import date

    from pipeline.common import spotify_signin_due, spotify_signin_status

    assert spotify_signin_due(_cache(tmp_path)) is None
    assert spotify_signin_due(str(tmp_path / "missing")) is None
    status, sentence = spotify_signin_status(None, today=date(2027, 6, 1))
    assert status == "warn" and "spotify_reauth.py" in sentence  # said, but opens no issue


def test_the_countdown_fails_three_weeks_out_and_names_the_fix() -> None:
    from datetime import date

    from pipeline.common import spotify_signin_status

    due = date(2027, 6, 12)
    assert spotify_signin_status(due, today=date(2027, 5, 21)) == ("pass", "Spotify sign-in ends on 2027-06-12 (22 days left).")
    status, sentence = spotify_signin_status(due, today=date(2027, 5, 22))  # 21 days out
    assert status == "fail" and "in 21 day(s), on 2027-06-12" in sentence and "spotify_reauth.py" in sentence
    assert "ends on 2027-06-12" in spotify_signin_status(due, today=date(2027, 6, 20))[1]


def _frozen_clock(monkeypatch, utc_instant, local_date) -> None:
    """Freeze "now": datetime.now() at a UTC instant, date.today() at that instant's
    local date, as a computer in another time zone sees them."""
    import datetime as dt

    class FrozenDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return utc_instant if tz else utc_instant.replace(tzinfo=None)

    class FrozenDate(dt.date):
        @classmethod
        def today(cls):
            return local_date

    monkeypatch.setattr(dt, "datetime", FrozenDateTime)
    monkeypatch.setattr(dt, "date", FrozenDate)


@pytest.mark.parametrize("utc_instant, local_date, tz", [
    # 19:30 in Austin on Dec 13 is already Dec 14 in UTC (the review's case).
    ((2026, 12, 14, 1, 30), (2026, 12, 13), "America/Chicago"),
    # 07:00 in Tokyo on Dec 14 is still Dec 13 in UTC.
    ((2026, 12, 13, 22, 0), (2026, 12, 14), "Asia/Tokyo"),
])
def test_the_countdown_counts_in_utc_like_the_stamp(monkeypatch, utc_instant, local_date, tz) -> None:
    """Review of #98, round 1: the stamp is a UTC date, the count used the local date,
    and a test failed on the Air every evening. The UTC date decides, whatever the zone."""
    import datetime as dt

    from pipeline.common import spotify_signin_status

    instant = dt.datetime(*utc_instant, tzinfo=dt.timezone.utc)
    monkeypatch.setenv("TZ", tz)
    _frozen_clock(monkeypatch, instant, dt.date(*local_date))
    due = dt.date(2026, 12, 24)
    expected = (due - instant.date()).days
    assert spotify_signin_status(due)[1].startswith(f"Spotify sign-in ends in {expected} day(s)")


def test_the_end_date_crosses_steps_in_the_alert_folder(monkeypatch, tmp_path) -> None:
    from datetime import date

    from pipeline.common import record_spotify_signin, recorded_spotify_signin

    monkeypatch.delenv("ALERT_DETAILS_DIR", raising=False)
    assert record_spotify_signin(date(2027, 6, 12)) is False
    assert recorded_spotify_signin() == (False, None)
    monkeypatch.setenv("ALERT_DETAILS_DIR", str(tmp_path))
    assert record_spotify_signin(date(2027, 6, 12)) is True
    assert recorded_spotify_signin() == (True, date(2027, 6, 12))
    record_spotify_signin(None)
    assert recorded_spotify_signin() == (True, None)


def test_alert_detail_is_the_step_s_own_file_and_nothing_outside_a_workflow(monkeypatch, tmp_path) -> None:
    from pipeline.common import alert_detail

    monkeypatch.delenv("ALERT_DETAILS_DIR", raising=False)
    assert alert_detail("pipeline", "why") is False
    monkeypatch.setenv("ALERT_DETAILS_DIR", str(tmp_path / "d"))
    assert alert_detail("pipeline", "why") is True
    assert (tmp_path / "d" / "pipeline.txt").read_text() == "why"


# ---- Neon connection: connect timeout + bounded retry (the 2026-08-31 41-minute run) ----

def test_get_db_connection_passes_a_timeout_and_retries_transient_failures(monkeypatch) -> None:
    import psycopg2

    from pipeline import common

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/db")
    calls: list[dict] = []

    def fake_connect(url, **kwargs):
        calls.append(kwargs)
        if len(calls) < 3:
            raise psycopg2.OperationalError("connection to server at h, port 5432 failed: timed out")
        return "conn"

    sleeps: list[int] = []
    monkeypatch.setattr(psycopg2, "connect", fake_connect)
    monkeypatch.setattr(common.time, "sleep", lambda s: sleeps.append(s))

    assert common.get_db_connection() == "conn"
    assert len(calls) == 3
    assert all(kw["connect_timeout"] == common.DB_CONNECT_TIMEOUT_SECONDS for kw in calls)
    assert sleeps == list(common.DB_CONNECT_BACKOFF_SECONDS)


def test_get_db_connection_gives_up_with_one_clear_error(monkeypatch) -> None:
    import psycopg2

    from pipeline import common

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/db")

    def always_fail(url, **kwargs):
        raise psycopg2.OperationalError("Network is unreachable")

    monkeypatch.setattr(psycopg2, "connect", always_fail)
    monkeypatch.setattr(common.time, "sleep", lambda _s: None)

    with pytest.raises(RuntimeError, match=rf"after {common.DB_CONNECT_ATTEMPTS} attempt"):
        common.get_db_connection()


def test_get_db_connection_requires_a_url(monkeypatch) -> None:
    from pipeline import common

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("NEON_DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        common.get_db_connection()


def test_get_db_connection_can_keep_tuple_rows(monkeypatch) -> None:
    """spotify_match.py indexes rows positionally; cursor_factory=None must reach psycopg2."""
    import psycopg2

    from pipeline import common

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/db")
    seen: dict = {}

    def fake_connect(url, **kwargs):
        seen.update(kwargs)
        return "conn"

    monkeypatch.setattr(psycopg2, "connect", fake_connect)
    assert common.get_db_connection(cursor_factory=None) == "conn"
    assert seen["cursor_factory"] is None
    common.get_db_connection()
    assert seen["cursor_factory"].__name__ == "RealDictCursor"


SCHEDULED_PATH_MODULES = (
    # Everything a scheduled workflow runs that touches Neon. If one of these grows its own
    # psycopg2.connect again, the timeout/keepalive/retry story silently stops being true
    # for that step — which is exactly how 2026-08-31 cost 41 minutes.
    "pipeline/run_new_episodes.py",
    "pipeline/run_pipeline.py",
    "pipeline/data_health.py",
    "pipeline/pulse_report.py",
    "pipeline/db_preflight.py",
    "pipeline/sync_notion.py",
    "pipeline/sync_transcripts_notion.py",
    "pipeline/sync_playlist.py",
    "pipeline/spotify_match.py",
    "pipeline/run_intake.py",
    "pipeline/scrapers/intake/mentions.py",
    "pipeline/scrapers/intake/store.py",
    "pipeline/save_item.py",
    "pipeline/scrapers/taddy/import_transcripts.py",
    "pipeline/scrapers/ai_daily/load_entity_batch.py",
    "pipeline/scrapers/ai_daily/extract_entities.py",
    "pipeline/scrapers/ai_daily/normalize_aliases.py",
    "pipeline/scrapers/sop/scrape.py",
    "pipeline/scrapers/tal/scrape.py",
    "pipeline/scrapers/tal/fetch.py",
    "pipeline/scrapers/tal/fill_songs.py",
    "pipeline/scrapers/tal/repair_metadata.py",
    "pipeline/scrapers/gabfest/import_gabfest.py",
    "pipeline/scrapers/blog/import_blog.py",
    "pipeline/scrapers/rss/import_feed.py",
    "pipeline/scrapers/rss/backfill_transcripts.py",
    "pipeline/apply_sql.py",
)


def test_scheduled_path_modules_do_not_open_their_own_db_connections() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    offenders = [
        rel for rel in SCHEDULED_PATH_MODULES
        if "psycopg2.connect(" in (root / rel).read_text(encoding="utf-8")
    ]
    assert offenders == [], f"route these through common.get_db_connection: {offenders}"
