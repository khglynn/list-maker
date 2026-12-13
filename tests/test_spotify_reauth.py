"""spotify_reauth.py: the twice-a-year Spotify sign-in, in one command.

The sign-in itself is a person in a browser and is not exercised here; what is pinned is
what makes the next one arrive on time and land where the scheduled runs read it.
"""

import json
from datetime import datetime, timezone

from pipeline import spotify_reauth
from pipeline.common import SPOTIFY_AUTHORIZED_AT_KEY, spotify_signin_due


def test_the_sign_in_time_is_stamped_into_the_cache_the_secret_gets(tmp_path) -> None:
    """Spotify never says when a sign-in ends; this stamp is what every music run counts
    down from, so it has to be in the exact text that becomes the secret."""
    cache = tmp_path / ".cache"
    cache.write_text(json.dumps({"access_token": "a", "refresh_token": "r", "scope": "s"}))

    text = spotify_reauth.stamp_signin(str(cache), now=datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc))

    assert json.loads(text) == {"access_token": "a", "refresh_token": "r", "scope": "s",
                                SPOTIFY_AUTHORIZED_AT_KEY: "2026-12-14T03:00:00+00:00"}
    assert cache.read_text() == text
    assert str(spotify_signin_due(str(cache))) == "2027-06-12"


def test_the_secret_goes_in_on_stdin_never_on_the_command_line() -> None:
    calls = []
    spotify_reauth.publish_secret('{"refresh_token": "r"}', run=lambda cmd, **kw: calls.append((cmd, kw)))

    (cmd, kw), = calls
    assert cmd == ["gh", "secret", "set", "SPOTIFY_CACHE_JSON", "-R", "khglynn/list-maker"]
    assert kw["input"] == '{"refresh_token": "r"}' and kw["check"] is True
    assert not any("refresh_token" in part for part in cmd)


def test_both_music_shows_are_run_again_to_prove_it() -> None:
    calls = []
    spotify_reauth.start_music_runs(run=lambda cmd, **kw: calls.append(cmd))

    assert [c[-1] for c in calls] == ["show_id=2", "show_id=1"]
    assert all(c[:3] == ["gh", "workflow", "run"] and "pipeline.yml" in c for c in calls)


def test_missing_spotify_keys_stop_before_any_sign_in(monkeypatch, capsys) -> None:
    monkeypatch.setattr(spotify_reauth, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(spotify_reauth, "load_environment", lambda: None)
    monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
    monkeypatch.delenv("SPOTIFY_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(spotify_reauth, "sign_in", lambda *a: (_ for _ in ()).throw(AssertionError("signed in")))

    assert spotify_reauth.main([]) == 2
    assert "SPOTIFY_CLIENT_ID" in capsys.readouterr().err
