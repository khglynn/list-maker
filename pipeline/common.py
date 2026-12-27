"""Shared utilities for pod-lists pipeline scripts."""

from __future__ import annotations

import logging
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from dotenv import load_dotenv


_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def get_logger(name: str) -> logging.Logger:
    """Return a configured structured logger (timestamp + level + name).

    Idempotent — repeated calls don't stack handlers. Level comes from the
    LOG_LEVEL env var (default INFO), so autonomous/CI runs are diagnosable.
    """
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        logger.addHandler(handler)
        logger.propagate = False
    level = (os.getenv("LOG_LEVEL") or "INFO").upper()
    logger.setLevel(getattr(logging, level, logging.INFO))
    return logger


def post_slack(text: str) -> bool:
    """Post a message to Slack via the SLACK_WEBHOOK_URL env var.

    With no webhook set, Slack is off on purpose (Kevin retired the channel these
    went to on 2026-12-26): the message goes to the run's log and nothing is owed,
    so this returns True. False means a post that should have gone didn't. Never
    raises — alerting must not break a pipeline run.
    """
    url = os.getenv("SLACK_WEBHOOK_URL")
    logger = get_logger("pipeline.slack")
    if not url:
        logger.info("Slack is off (no SLACK_WEBHOOK_URL): %s", text)
        return True
    try:
        import requests

        resp = requests.post(url, json={"text": text}, timeout=10)
        resp.raise_for_status()
        return True
    except Exception as exc:  # alerting must never break the run
        logger.warning("Slack post failed: %s", exc)
        return False


@contextmanager
def one_transaction(conn):
    """Run a multi-row write as a single transaction, whatever mode the connection is in.

    The intake runs its connection in autocommit (so it is never left idle inside a
    transaction while it waits on Notion or a model — Neon ends those after 5 minutes).
    A few writes are only safe all-or-nothing: `upsert_candidates` feeds a newest-first
    date cursor, so a half-saved batch would move the cursor past posts that never got
    saved, and they would never be fetched again. This turns autocommit off for the
    block, commits at the end, rolls back on any error, and puts the mode back.
    """
    was_autocommit = bool(getattr(conn, "autocommit", False))
    if was_autocommit:
        conn.autocommit = False
    try:
        yield conn
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001 — a dead connection can't roll back; the error below matters
            pass
        raise
    finally:
        if was_autocommit:
            try:
                conn.autocommit = True
            except Exception:  # noqa: BLE001 — a dead connection keeps its old mode; nothing to restore
                pass


def alert_note(text: str) -> bool:
    """A mid-run warning (e.g. "Notion sync: 2/40 failed") for whoever speaks for the run.

    In a workflow with an announce step (ALERT_DETAILS_DIR set: entities.yml,
    pipeline.yml, blogs.yml), the note is appended to <dir>/notes.txt and rides along in
    that step's one message, if the run has something to say; otherwise it stays in the
    step summary. That keeps "one message per failure" true when the failing step also
    has its own complaint. Anywhere else (a local run) it falls back to post_slack.
    """
    details_dir = os.getenv("ALERT_DETAILS_DIR")
    if not details_dir:
        return post_slack(text)
    try:
        Path(details_dir).mkdir(parents=True, exist_ok=True)
        with open(Path(details_dir) / "notes.txt", "a", encoding="utf-8") as fh:
            fh.write(" ".join(text.split()) + "\n")
        return True
    except OSError as exc:  # alerting must never break the run
        get_logger("pipeline.slack").warning("could not record alert note: %s", exc)
        return post_slack(text)


def alert_detail(step_id: str, text: str) -> bool:
    """Why a failing step failed, for the announce step to quote in its message and issue.

    Writes <ALERT_DETAILS_DIR>/<step_id>.txt, where step_id is the workflow step's `id:`
    (announce reads that file only when that step failed). Returns False outside a
    workflow with an announce step, so the caller can speak for itself instead.
    """
    details_dir = os.getenv("ALERT_DETAILS_DIR")
    if not details_dir:
        return False
    try:
        Path(details_dir).mkdir(parents=True, exist_ok=True)
        (Path(details_dir) / f"{step_id}.txt").write_text(text, encoding="utf-8")
        return True
    except OSError as exc:  # alerting must never break the run
        get_logger("pipeline.slack").warning("could not record alert detail: %s", exc)
        return False


def get_repo_root() -> Path:
    """Return the repo root (parent of pipeline/)."""
    return Path(__file__).resolve().parent.parent


def load_environment(repo_root: Path | None = None) -> None:
    """Load env vars from standard pod-lists locations."""
    if repo_root is None:
        repo_root = get_repo_root()
    load_dotenv(os.path.expanduser("~/.env"))
    load_dotenv(repo_root / ".env.local")
    load_dotenv(repo_root / "pipeline" / ".env.local")


# A Neon connection that can't be made should fail in seconds, not minutes. libpq's
# default is NO connect timeout, and the pooler hostname resolves to six addresses
# (three IPv6 that GitHub runners can't route, three IPv4). On 2026-08-31 one GitHub
# runner VM lost its egress path to those three IPv4 addresses for the life of the job
# (SYN blackhole, no reset) — Neon itself was up: two sibling jobs dispatched the same
# minute connected to the same pooler and did real work. Every step rediscovered the
# hole on its own and waited ~135s per address × 3 before giving up: 41 minutes to
# report one fact. libpq applies connect_timeout PER ADDRESS, so one attempt here is
# bounded at ~3 × DB_CONNECT_TIMEOUT_SECONDS on a runner (the IPv6 ones fail at once);
# three attempts with short backoff still ride out a brief blip, and a dead path
# surfaces as one clear error in a few minutes. db_preflight.py runs first in every
# workflow with a single attempt so the job stops in about a minute, not per step.
DB_CONNECT_TIMEOUT_SECONDS = int(os.getenv("DB_CONNECT_TIMEOUT") or "20")
DB_CONNECT_ATTEMPTS = 3
DB_CONNECT_BACKOFF_SECONDS = (10, 30)
# TCP keepalives so a connection held across a long step (an LLM batch, a Notion
# sync) is noticed as dead in ~1 minute instead of hanging on a silent NAT drop.
DB_KEEPALIVE_KWARGS = {
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
}


def get_db_connection(attempts: int | None = None, cursor_factory: object = "dict"):
    """Connect to Neon with a connect timeout, keepalives, and a bounded retry.

    Rows come back as dicts (RealDictCursor) unless `cursor_factory=None`, which keeps
    psycopg2's default tuples — spotify_match.py indexes rows positionally and passes
    that. `attempts` overrides DB_CONNECT_ATTEMPTS — the preflight passes 1 so a dead
    network path fails the job in about a minute rather than after the full retry.

    This is the ONE place the pipeline connects to Neon. Every scheduled-path module
    delegates here (tests/test_common.py pins that with a grep); the retry and timeout
    story only holds if no file grows its own psycopg2.connect again.
    """
    try:
        import psycopg2
        from psycopg2.extras import RealDictCursor
    except ImportError as exc:
        raise RuntimeError("Missing dependency: psycopg2-binary") from exc
    if cursor_factory == "dict":
        cursor_factory = RealDictCursor

    db_url = os.getenv("DATABASE_URL") or os.getenv("NEON_DATABASE_URL")
    if not db_url:
        raise RuntimeError("DATABASE_URL (or NEON_DATABASE_URL) is required")

    total = attempts or DB_CONNECT_ATTEMPTS
    last_exc: Exception | None = None
    for attempt in range(1, total + 1):
        try:
            return psycopg2.connect(
                db_url,
                cursor_factory=cursor_factory,
                connect_timeout=DB_CONNECT_TIMEOUT_SECONDS,
                **DB_KEEPALIVE_KWARGS,
            )
        except psycopg2.OperationalError as exc:
            last_exc = exc
            if attempt == total:
                break
            wait = DB_CONNECT_BACKOFF_SECONDS[min(attempt, len(DB_CONNECT_BACKOFF_SECONDS)) - 1]
            first_line = (str(exc).strip().splitlines() or ["?"])[0][:200]
            get_logger("pipeline.common").warning(
                "db connect attempt %d/%d failed, retrying in %ds: %s",
                attempt, total, wait, first_line,
            )
            time.sleep(wait)
    raise RuntimeError(
        f"could not connect to Neon after {total} attempt(s) "
        f"({DB_CONNECT_TIMEOUT_SECONDS}s connect timeout per address): {last_exc}"
    ) from last_exc


# THE canonical Spotify scope — the UNION of every script's needs. All three
# get_spotify_client builders share ONE cache file; if they request different
# scopes, whichever script authenticates last mints a token the others reject
# (spotipy refuses a cached token whose scope doesn't cover the request). That
# exact failure hit on 2026-06-11: a spotify_match re-auth wrote a
# user-library-read-only token and sync_playlist went dark. One scope, one cache.
SPOTIFY_SCOPE = (
    "user-library-read playlist-read-private "
    "playlist-modify-public playlist-modify-private"
)


# How early a run warns about something only a person can renew: the Spotify sign-in
# (three weekly TAL runs and six SOP runs of notice) and the timer's GitHub key.
RENEWAL_WARNING_DAYS = 21


def renewal_status(what: str, due, after: str, fix: str, today=None) -> tuple[str, str]:
    """(pass | fail, one sentence) for `what`, which stops working on the date `due`.

    Counted in UTC, the way both dates are kept: a local date would shift the count by a
    day every evening in Central time.
    """
    from datetime import datetime, timezone

    days_left = (due - (today or datetime.now(timezone.utc).date())).days
    if days_left > RENEWAL_WARNING_DAYS:
        return "pass", f"{what} ends on {due.isoformat()} ({days_left} days left)."
    when = f"in {days_left} day(s), on {due.isoformat()}" if days_left >= 0 else f"on {due.isoformat()}"
    return "fail", f"{what} ends {when}; after that {after}. Fix: {fix}"


# Where a local run keeps the token; CI writes the SPOTIFY_CACHE_JSON secret to its own
# path and passes --cache-path. Shared with spotify-bulk-actions-mcp on Kevin's Mac.
DEFAULT_SPOTIFY_CACHE_PATH = "~/DevKev/personal/spotify-bulk-actions-mcp/.spotify_cache/.cache"

# Since 2026-07-20 a Spotify sign-in lasts 180 days from the moment it was made, and
# refreshing the access token does not extend it
# (https://developer.spotify.com/blog/2026-06-18-refresh-token-expiration). The June
# 2026 sign-in ran out on 2026-12-08 and both music runs went red with "invalid_grant".
# Spotify exposes no expiry date, so spotify_reauth.py stamps the sign-in time into the
# cache as SPOTIFY_AUTHORIZED_AT_KEY and every music run counts down from it.
SPOTIFY_SIGNIN_LIFETIME_DAYS = 180
SPOTIFY_AUTHORIZED_AT_KEY = "authorized_at"
SPOTIFY_REAUTH_HOWTO = (
    "sign in again on a computer that has the Spotify keys (spotify-bulk-actions-mcp/.env) "
    "and gh signed in: "
    "cd pipeline && ./venv/bin/python spotify_reauth.py "
    "(it opens Spotify, then updates the SPOTIFY_CACHE_JSON secret itself)"
)


class SpotifySigninExpired(RuntimeError):
    """The stored Spotify sign-in no longer works; only a person signing in again fixes it."""


def _signin_expired(reason: str) -> SpotifySigninExpired:
    return SpotifySigninExpired(
        f"Spotify sign-in no longer works ({reason}). Spotify ends every sign-in "
        f"{SPOTIFY_SIGNIN_LIFETIME_DAYS} days after it was made. Fix: {SPOTIFY_REAUTH_HOWTO}"
    )


def spotify_auth_manager(cache_path: str | None = None, open_browser: bool | None = None):
    """The one SpotifyOAuth every script builds: same app, same scope, same cache."""
    from spotipy.oauth2 import CacheFileHandler, SpotifyOAuth

    return SpotifyOAuth(
        client_id=os.getenv("SPOTIFY_CLIENT_ID"),
        client_secret=os.getenv("SPOTIFY_CLIENT_SECRET"),
        redirect_uri=os.getenv("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8080/callback"),
        scope=SPOTIFY_SCOPE,  # the shared-cache union — never a per-script scope
        cache_handler=CacheFileHandler(
            cache_path=os.path.expanduser(cache_path or DEFAULT_SPOTIFY_CACHE_PATH)),
        # Browser only in a real terminal; CI never reaches the interactive path
        # (ensure_spotify_token raises first).
        open_browser=sys.stdin.isatty() if open_browser is None else open_browser,
    )


def get_spotify_client(cache_path: str | None = None):
    """A ready Spotify client, or a SpotifySigninExpired that says how to fix it."""
    import spotipy

    auth_manager = spotify_auth_manager(cache_path)
    ensure_spotify_token(auth_manager)
    return spotipy.Spotify(auth_manager=auth_manager)


def ensure_spotify_token(auth_manager) -> None:
    """Fail fast on a missing/expired Spotify token instead of hanging on spotipy's
    interactive auth flow.

    spotipy's SpotifyOAuth, given no usable cached token, calls input() to read the
    redirect URL — which blocks forever in a headless/CI runner with no stdin. That
    silently broke SOP/TAL: the music pipeline hung 30 min on every scheduled run with
    real work, got cancelled, and never synced the playlists.

    Validate the cached token up front (refreshing if expired). If there's still no
    usable token, raise a clear error *only when headless* — in a real terminal we let
    spotipy run its normal interactive flow so local re-auth still works. A sign-in
    Spotify refuses outright (invalid_grant: ended, revoked or replaced) raises
    everywhere: no flow inside this process can fix it.
    """
    try:
        # spotipy refreshes an expired token inside this call, so a refused sign-in
        # surfaces here as SpotifyOauthError(error="invalid_grant").
        cached = auth_manager.get_cached_token()
    except Exception as exc:  # noqa: BLE001 — re-raised unless it's the refused sign-in
        if getattr(exc, "error", None) == "invalid_grant":
            raise _signin_expired(getattr(exc, "error_description", None) or "invalid_grant") from exc
        raise
    if cached and not auth_manager.is_token_expired(cached):
        return
    if cached:  # present but expired — try a silent refresh
        refresh_token = cached.get("refresh_token")
        if refresh_token:
            try:
                if auth_manager.refresh_access_token(refresh_token):
                    return  # refreshed to a usable token
                # spotipy can return None/empty instead of raising — treat as no token.
            except Exception:  # noqa: BLE001 — fall through to the no-token handling
                pass
    # No usable token. Headless → fail loudly + fast; interactive → allow re-auth.
    if not sys.stdin.isatty():
        raise _signin_expired("no usable token in the cache")


def spotify_signin_due(cache_path: str | None = None):
    """The date the cached sign-in runs out, or None when the cache doesn't say.

    None for a cache spotify_reauth.py didn't write (no SPOTIFY_AUTHORIZED_AT_KEY) and
    for an unreadable one.
    """
    import json
    from datetime import date, timedelta

    try:
        with open(os.path.expanduser(cache_path or DEFAULT_SPOTIFY_CACHE_PATH), encoding="utf-8") as fh:
            stamped = json.load(fh).get(SPOTIFY_AUTHORIZED_AT_KEY)
        return date.fromisoformat(str(stamped)[:10]) + timedelta(days=SPOTIFY_SIGNIN_LIFETIME_DAYS)
    except (OSError, ValueError, AttributeError, TypeError):
        return None


# How the countdown crosses steps in pipeline.yml: the pipeline step reads the stamp
# before its first token refresh drops it from the cache file (run_pipeline.main) and
# leaves the date here; the feed_check step's data_health turns it into its own check,
# with its own issue (data_health.check_spotify_signin).
SPOTIFY_SIGNIN_RECORD = "spotify_signin.json"


def spotify_signin_status(due, today=None) -> tuple[str, str]:
    """(pass | warn | fail, one sentence) for a sign-in that runs out on `due`."""
    if due is None:
        return "warn", ("The Spotify sign-in's date isn't known (the token wasn't saved by "
                        f"spotify_reauth.py), so it can't be warned about early. Fix: {SPOTIFY_REAUTH_HOWTO}")
    return renewal_status("Spotify sign-in", due, "no songs reach the playlists", SPOTIFY_REAUTH_HOWTO, today)


def record_spotify_signin(due) -> bool:
    """Leave the sign-in's end date for this run's feed_check step. False outside a workflow."""
    import json

    details_dir = os.getenv("ALERT_DETAILS_DIR")
    if not details_dir:
        return False
    Path(details_dir).mkdir(parents=True, exist_ok=True)
    (Path(details_dir) / SPOTIFY_SIGNIN_RECORD).write_text(
        json.dumps({"due": due.isoformat() if due else None}), encoding="utf-8")
    return True


def recorded_spotify_signin():
    """(found, due) as record_spotify_signin left them; (False, None) when nothing was left."""
    import json
    from datetime import date

    details_dir = os.getenv("ALERT_DETAILS_DIR")
    path = Path(details_dir) / SPOTIFY_SIGNIN_RECORD if details_dir else None
    if not path or not path.exists():
        return False, None
    due = json.loads(path.read_text(encoding="utf-8")).get("due")
    return True, date.fromisoformat(due) if due else None
