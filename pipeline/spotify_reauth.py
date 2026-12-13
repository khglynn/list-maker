#!/usr/bin/env python3
"""Sign in to Spotify again and hand the new sign-in to the scheduled music runs.

Spotify ends every sign-in 180 days after it was made (common.SPOTIFY_SIGNIN_LIFETIME_DAYS),
so twice a year someone has to sign in again. This is that whole job in one command:

    cd pipeline && ./venv/bin/python spotify_reauth.py

1. opens Spotify's sign-in page (Spotify usually goes straight through: the app was
   approved before) and catches the answer on http://127.0.0.1:8080/callback;
   with --paste, prints the link instead and asks for the address you landed on,
   for when the browser is on another device;
2. stamps the sign-in time into the token cache, which is what lets every music run warn
   three weeks before the next expiry (data_health.check_spotify_signin);
3. checks the new sign-in can read your account and playlists;
4. updates the SPOTIFY_CACHE_JSON GitHub secret (with the gh command line, signed in);
5. starts the TAL and SOP music runs, which re-check the playlists end to end.

Needs SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET, which live in spotify-bulk-actions-mcp/.env
(list-maker's own .env.local files are read too), and gh signed in to an account that can
write the repo's secrets.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dotenv import load_dotenv  # noqa: E402

from common import (  # noqa: E402
    DEFAULT_SPOTIFY_CACHE_PATH,
    SPOTIFY_AUTHORIZED_AT_KEY,
    load_environment,
    spotify_auth_manager,
    spotify_signin_due,
)

REPO = "khglynn/list-maker"
SECRET_NAME = "SPOTIFY_CACHE_JSON"
MUSIC_SHOW_IDS = ("2", "1")  # TAL, SOP: the shows pipeline.yml runs on the Worker's clock


def stamp_signin(cache_path: str, now: datetime | None = None) -> str:
    """Write the sign-in time into the cache; return the cache's new text."""
    path = Path(os.path.expanduser(cache_path))
    token = json.loads(path.read_text(encoding="utf-8"))
    token[SPOTIFY_AUTHORIZED_AT_KEY] = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    text = json.dumps(token)
    path.write_text(text, encoding="utf-8")
    return text


def publish_secret(cache_text: str, repo: str = REPO, run=subprocess.run) -> None:
    """Set the GitHub secret from stdin, so the token never appears in a command line."""
    run(["gh", "secret", "set", SECRET_NAME, "-R", repo], input=cache_text, text=True, check=True)


def start_music_runs(repo: str = REPO, run=subprocess.run) -> None:
    for show_id in MUSIC_SHOW_IDS:
        run(["gh", "workflow", "run", "pipeline.yml", "-R", repo, "-f", f"show_id={show_id}"], check=True)


def sign_in(cache_path: str, paste: bool) -> None:
    """Run Spotify's sign-in and save the new token to cache_path."""
    auth = spotify_auth_manager(cache_path, open_browser=not paste)
    if paste:
        print("\nOpen the link below on any device and agree. Spotify then sends you to a "
              "127.0.0.1 address that won't load: that's expected. Copy the whole address "
              "from the address bar and paste it here.\n")
    # spotipy prints the link and reads the pasted address itself (paste), or catches the
    # answer on the redirect URI's local port (browser on this computer).
    code = auth.get_auth_response(open_browser=not paste)
    auth.get_access_token(code, as_dict=False, check_cache=False)  # saves to cache_path


def verify(cache_path: str) -> str:
    """Prove the new sign-in works the way the music runs use it; return the account name."""
    from common import get_spotify_client

    sp = get_spotify_client(cache_path)
    me = sp.current_user()
    sp.current_user_playlists(limit=1)
    return me.get("display_name") or me.get("id") or "your account"


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--paste", action="store_true",
                        help="print the sign-in link and paste back the address you land on")
    parser.add_argument("--cache-path", default=DEFAULT_SPOTIFY_CACHE_PATH,
                        help="token cache to write (default: the one local runs share)")
    parser.add_argument("--no-secret", action="store_true", help="don't update the GitHub secret")
    parser.add_argument("--no-run", action="store_true", help="don't start the music runs")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    load_dotenv(os.path.expanduser("~/DevKev/personal/spotify-bulk-actions-mcp/.env"))
    load_environment()
    missing = [k for k in ("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET") if not os.getenv(k)]
    if missing:
        print(f"Missing {', '.join(missing)}: run this on the computer whose "
              "~/DevKev/personal/spotify-bulk-actions-mcp/.env holds the Spotify keys.", file=sys.stderr)
        return 2
    if not (args.no_secret and args.no_run) and not shutil.which("gh"):
        print("The gh command line isn't installed here; add --no-secret --no-run, then paste "
              f"{args.cache_path} into the {SECRET_NAME} secret by hand.", file=sys.stderr)
        return 2

    Path(os.path.expanduser(args.cache_path)).parent.mkdir(parents=True, exist_ok=True)
    sign_in(args.cache_path, args.paste)
    cache_text = stamp_signin(args.cache_path)
    print(f"Signed in to Spotify as {verify(args.cache_path)}.")

    if not args.no_secret:
        publish_secret(cache_text)
        print(f"Updated the {SECRET_NAME} secret on {REPO}.")
    if not args.no_run:
        start_music_runs()
        print("Started the TAL and SOP music runs: "
              f"https://github.com/{REPO}/actions/workflows/pipeline.yml")
    print(f"This sign-in lasts until {spotify_signin_due(args.cache_path)}; "
          "the music runs start warning three weeks before.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
