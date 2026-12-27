# list-maker - Agent Instructions

*Inherits from ~/DevKev/AGENTS.md*
*Last updated: 2026-12-26*

## ⚑ Resuming (especially after a compaction)

Read `NOW.md` first — its top block is the live state and the exact next step — then whatever plan it points at. The June-2026 "durable rebuild" this section used to route you to finished on 2026-06-07 (its docs live in `claude-plans/archive/2026/`); since then the repo runs on a daily cron with hardening PRs on top. Post-compaction sessions drift toward doing the minimum — still the #1 failure mode here; do the complete version.

## About This Project

Automated pipeline that extracts recommendations from podcasts and routes them to the right platforms.

**Source of truth:** Neon (Postgres) - all data lives here first, then syncs to other platforms.

**Destinations:**
- **Music** → Neon → Spotify playlists (one per show)
- **Movies/TV, books and other media** → Neon → Notion (the Media DB; Trakt is a backlog idea, not built)
- **Apps/Products** → Neon → Notion (the Tech DB)

**Data strategy:** Avoid transcription when possible. Many podcasts list songs/recommendations on their websites (FREE). Use cascading logic: website → free transcripts → transcript API → Whisper (last resort).

## Key Abbreviations

| Abbreviation | Full Name | Data Source |
|--------------|-----------|-------------|
| SOP | Switched On Pop | Website show notes |
| TAL | This American Life | Website song credits |
| AI Daily | AI Daily Brief | aidailybrief.ai transcript pages (Taddy until 2026-11-24) → LLM extraction |
| PCHH | Pop Culture Happy Hour | NPR transcript pages (Taddy until 2026-11-24) → media extraction (Media DB) |

## Tech Stack

- **Database:** Neon (Postgres) - source of truth
- **APIs:** Spotify (spotipy, in `pipeline/spotify_match.py` and `sync_playlist.py`), Notion, Firecrawl (first reader for blog posts, fallback for TAL, SOP and Anthropic's indexes, which are read straight from the site; either way the other reader takes over when one can't: `pipeline/web_page.py`)
- **Transcripts:** the publishers' own pages since 2026-11-24 (each show's `transcript_source` in `pipeline/show_config.py`). The Taddy code, keys and the lines below that still name it go at the Taddy teardown (`claude-plans/2026-11-23-off-taddy-plan.md`, Phase 4)
- **Extraction:** gpt-4.1-mini (AI Daily entity extraction from transcripts), through OpenRouter when the step has `OPENROUTER_API_KEY`, else OpenAI direct (OpenAI closed that account 2026-11-14, appeal pending)

## Spotify MCP

We have a custom Spotify MCP built for this exact use case!

**Location:** `~/DevKev/personal/spotify-bulk-actions-mcp/`
**Repo:** https://github.com/khglynn/spotify-bulk-actions-mcp

**Key tools:**
- `batch_search_tracks` - Search songs with confidence scoring (HIGH/MEDIUM/LOW)
- `import_and_create_playlist` - CSV → playlist workflow
- `create_playlist_from_search_results` - Create from batch search
- `add_reviewed_tracks` - Add human-reviewed uncertain matches

**Where to reach it:** the hosted "claude.ai Spotify Bulk" connector, on claude.ai and the phone. Helper's `cross-machine-sync/tool-catalog.json` hides it from terminal sessions (since 2026-10-28), and no local copy is registered there. The pipeline itself doesn't use the MCP; it talks to Spotify through spotipy.

## Folder Structure

```
list-maker/
├── pipeline/                # The pipeline (Python). Run scripts from inside pipeline/ with ./venv/bin/python
│   ├── common.py            # DB connection (the ONE place: timeout + keepalives + retry), env, Slack, logging
│   ├── show_config.py       # Single source of truth for every show/source (grace windows, importers, destinations)
│   ├── run_new_episodes.py  # Orchestrator: import → self-heal → extract → normalize → Notion sync (entity/media shows)
│   ├── run_pipeline.py      # Orchestrator: scrape → match → sync (SOP/TAL → Spotify)
│   ├── db_preflight.py      # First step of every workflow: fail in ~1 min if Neon is unreachable
│   ├── data_health.py       # Health checks (staleness, integrity, feed second-source); --strict in CI
│   ├── announce.py          # Last step of entities/pipeline/blogs: the one voice: self-closing issues, + Slack when it's on (§ Alerts)
│   ├── alert_guides.py      # The plain words for every alert: what failed, usual cause, what to check first
│   ├── pulse_report.py      # Biweekly digest (runs after the import on the 1st/15th)
│   ├── feed_check.py        # The independent second source: what each show's real feed says is latest
│   ├── sync_notion.py / sync_transcripts_notion.py / sync_playlist.py / spotify_match.py
│   ├── run_intake.py         # Weekly curated intake: discover → pre-check → judge → ingest saves → Notion log
│   ├── save_item.py / save_episode.py / highlight_clips.py / search_transcripts.py
│   ├── scrapers/            # sop/, tal/ (music) · taddy/ (transcript import) · ai_daily/ (LLM extraction + sql/ migrations)
│   │                        # blog/, gabfest/, research/ (curated + RSS sources)
│   │                        # intake/ (sources · mentions · links · judge · store · notion_log)
│   └── _cache/              # Cached episode data (gitignored)
├── tests/                   # pytest (hermetic — no DB, no network); CI runs it on every PR and push
├── evals/extraction/        # The extraction eval harness (frozen set + aggregate gates)
├── cloudflare-trigger/      # The Worker cron that starts everything (worker.js + worker.test.js)
├── .github/workflows/       # entities / pipeline / eval / blogs dispatched by the Worker; pulse runs inside entities
│                            # on the 1st/15th; test on PRs and main; claude (comment-triggered); dependabot-automerge
├── docs/                    # principles.md (the engineering rules) · curation-runbook.md · intake-rubric.md · alerts.md
├── codex-notes/             # Historical AI Daily design notes + one kept example batch; CI also writes extraction
│                            # output here (codex-notes/ai-daily-entity-extraction/incremental-*, gitignored)
├── marketing/               # Playlist artwork (mosaic generator; its own AGENTS.md)
└── claude-plans/            # Live plans at the top; archive/YYYY/ for finished ones (+ early ideation, guides, prompts)
```

## What's live (no counts here — run `pipeline/data_health.py` or open the Notion hub for numbers)

Twelve sources (one ended, one no longer collected), three destinations. **Podcasts** (since 2026-11-24 new episodes come from each show's own RSS feed and transcripts from the publisher's pages, unless noted; Taddy before that): AI Daily Brief + Machine Gods (NPR; it took Hard Fork's place, and Hard Fork is no longer collected since 2026-11-24) → the shared **Tech DB**; Pop Culture Happy Hour + Culture Gabfest (show notes only; the show ended 2026-07-01) → the shared **Media DB**; Switched On Pop + This American Life (website song lists) → one **Spotify playlist** each. **Curated sources** (no feed, no cadence): openai-blog, anthropic-blog, saved-articles, agentic-research → Tech DB, full texts mirrored to the Blog Posts DB; saved-episodes → the Transcripts DB. Entities are global across shows, deduped, tagged with a "Shows" multi-select (Option A, 2026-06-07). Design and data flow: `ARCHITECTURE.md`. History: `DEVLOG.md`.

## Automation

The pipeline runs automatically. The **durable trigger** is the Cloudflare Worker (`cloudflare-trigger/`) calling `workflow_dispatch` — NOT GitHub's own `schedule:` (which silently disables after 60 idle days). Workflows: `pipeline.yml` (music → Spotify), `entities.yml` (tech + media → Notion), `blogs.yml` (the weekly curated intake), `eval.yml` (weekly extraction eval), `pulse.yml` (the 1st/15th digest, called by `entities.yml`'s `pulse` job, or run by hand), plus `test.yml` (pytest on every PR and push to main).

**Schedule:** one Cloudflare cron fans out by day — entities daily; SOP Wed+Fri, TAL Mon; eval + blogs Mon; pulse 1st/15th (after the import). The time and the day logic live in `cloudflare-trigger/worker.js` (`dispatchesFor`, tested) — read it there rather than trusting a restated copy.

**Manual trigger:** Actions tab → the workflow → Run workflow (or the Worker's `/?token=…` endpoint).

**Secrets:** `SPOTIFY_CLIENT_ID/SECRET/REDIRECT_URI/CACHE_JSON`, `NEON_DATABASE_URL`, `FIRECRAWL_API_KEY`, `SLACK_WEBHOOK_URL` (optional: "Alerts", below), `OPENROUTER_API_KEY` (the two intake judge models, and entity extraction in any step whose env carries it: `extract_entities.resolve_route` prefers it), `OPENAI_API_KEY` (the fallback extraction route and Whisper; OpenAI closed that account 2026-11-14, so a step with only this key fails extraction), `NOTION_TOKEN`, `TADDY_USER_ID/API_KEY`. `claude.yml` has its own (`ANTHROPIC_API_KEY`, `HELPER_REPO_PAT`). Cloudflare Worker secret: `GH_PAT` (+ optional `SLACK_WEBHOOK_URL`, `TRIGGER_TOKEN`).

**Spotify sign-in (every 6 months):** Spotify ends a sign-in 180 days after it is made (since 2026-07-20; refreshing doesn't extend it). On a computer with the Spotify keys (`~/DevKev/personal/spotify-bulk-actions-mcp/.env`) and `gh` signed in, `cd pipeline && ./venv/bin/python spotify_reauth.py` signs in, updates the `SPOTIFY_CACHE_JSON` secret and starts both music runs. Three weeks before the next end, each music run's feed check fails `spotify_signin_countdown` (`data_health.check_spotify_signin`), which opens its own issue while the playlists still work.

**GitHub key (once a year):** the timer starts every run with one GitHub key (`GH_PAT`). Its end date is GitHub's own, read by the timer each day and shown on its `/health`; three weeks before it, or whenever it can't be read, the daily run fails `github_key_countdown` (`data_health.check_github_key`). Making and pasting the new key is Kevin's, two minutes from a phone: `cloudflare-trigger/README.md`, "Renewing the GitHub key".

See `pipeline/README.md` for orchestrator docs, `evals/README.md` for the eval harness, `cloudflare-trigger/README.md` for the trigger.

## Alerts

**The rule for failures:** say it when a check starts failing (or the set of failing checks changes), again **every 7 days** while it is still unfixed, and **once on recovery**. Never daily. Kevin's standard: a check that talks every day trains its reader to ignore it; one that talks only once can't tell him a problem was never fixed. `pipeline/announce.py` carries it, and each failing check keeps one GitHub issue (label `pipeline-failure`) that closes itself on recovery.

Slack is optional since 2026-12-26, when Kevin retired #gaberts, the channel these go to ("Retire it"): with no `SLACK_WEBHOOK_URL` it is off on purpose, the issues keep every word above, and nothing fails for want of a post. What each message means, the first move for each, the known trade-offs and where to change a threshold or its words: `docs/alerts.md`. Read it before touching `announce.py`, `data_health.py` or `alert_guides.py`, or when a message needs explaining.

## Gabby owns this (watching since 2026-11-06, owning since 2026-11-24)

**Since 2026-11-24 Gabby owns list-maker day to day:** watching, fixing, and the follow-up builds of the move off Taddy. As owner she re-runs a workflow herself when that is how a fix gets checked; a run costs cents of OpenRouter and Firecrawl credit, inside her own spend rules. Kevin, closing the off-Taddy session: "they're supposed to monitor and fix things on an ongoing basis now". Her handoff brief is `claude-plans/2026-11-24-list-maker-yours-now/BRIEF.md` in the private `khglynn/gabby` repo (gabby#648); this repo's live record is `claude-plans/2026-11-23-off-taddy-STATUS.md`. A session of Kevin's working here should leave a line for her there, or on her list, when it changes what she watches.

Kevin, 2026-11-06, in his Slack DM with Gabby: "That list automation should live here too", and that the always-on Air should "keep an eye on all our automated pipes". The jobs stay where they are (the Cloudflare cron, GitHub Actions, Neon, Notion); Gabby on the Air is the one who knows whether they ran, runs them and fixes them. Why: from 2026-09-29 the daily entities run was red on one check (issue #68) and its only word went to `#list-maker`, which nobody read.

- **How she hears.** Her 06:30 morning check reads this repo's open `pipeline-failure` issues (one per check that keeps failing, as above), each dispatched workflow's newest run against the rhythm the Worker gives it (`cloudflare-trigger/worker.js` is the one source for that), since a cron that stops firing files no issue, and whether that run failed, the only word of one that files no issue (the evals, the pulse). What's broken is one quiet line from her the morning it changes, one line on her own work list, which her morning roundup picks up, and a fixer: a worker the check starts by itself from that line, a few a night, longest broken first (`audit/fixers.py` in khglynn/gabby). When two fixers haven't mended it, it becomes a step on Kevin's list; he hears only what needs him. Once khglynn/gabby#1235 is live, her site also shows a job that stopped, and one that works again, with this project.
- **Checking by hand.** `gh issue list -R khglynn/list-maker --label pipeline-failure --state open` and `gh run list -R khglynn/list-maker --limit 10`; a failed run's checks: `gh run view <id> -R khglynn/list-maker --log | grep -E '\[(FAIL|WARN)\]' -A3`, or read the "Data health check" step.
- **Running one.** On his ask, or to check her own fix: `gh workflow run entities.yml -R khglynn/list-maker` (or `pipeline.yml` with `-f show_id=...`, `blogs.yml`). A real run can spend a little OpenAI, OpenRouter and Firecrawl credit as well as Actions minutes. `pipeline.yml` and `blogs.yml` take `-f dry_run=true`, a preview that writes nothing; `entities.yml`'s `dry_run` previews extraction, but its Notion transcript sync step still runs for real.
- **Fixing.** A worktree and a PR, as any change here; a data fix is a numbered file in `pipeline/scrapers/ai_daily/sql/` that Kevin pastes, into Neon's SQL editor or through `pipeline/apply_sql.py` on a computer with the keys (her Neon connector only reads).
- **His lists.** The Notion side (Pod Lists: Blog Posts, Transcripts, the Tech DB, Blog Intake) through her Notion connector; edits there are hers to make on his ask. The Spotify playlists through his `spotify-bulk-actions-mcp`, once it is one of the Air's connectors.

## AI Daily Pipeline

Extracts app/tool/platform mentions from transcripts using LLM extraction.

**Neon schema:** 3 tables — `ai_runs`, `ai_entities`, `ai_mentions` (plus `notion_page_id` / `notion_synced_at` on entities)
**Extraction model:** gpt-4.1-mini via OpenRouter (`openai/gpt-4.1-mini`, same price), or the OpenAI API when only its key is set; the route is written to `ai_runs.provider`
**Transcripts:** since 2026-11-24 new episodes come from the show's own RSS feed and their transcripts from aidailybrief.ai (`pipeline/scrapers/transcripts/aidailybrief.py`); before that, Taddy (originally RSS + Firecrawl)
**Extraction status:** new episodes are extracted automatically. About 141 old episodes (pre-Dec 2025) are intentionally skipped — they failed quality gates on lighter episodes and aren't worth re-processing; the orchestrator's recent-only window (`RECENT_EPISODE_WINDOW_DAYS = 90` in `run_new_episodes.py`) leaves them out. Counts: `pipeline/data_health.py`.
**Notion destination:** the Tech DB (🛠️ Tech Tools & Mentions, which began as "AI Daily Brief — Tools & Mentions"; DB ID: `982dafa0ad374d618e25207e67860e33`, MCP data source: `a72f8f82-1ca0-4973-9dc2-3757aa729c6e`). Sync via `pipeline/sync_notion.py`.
**Orchestrator:** `pipeline/run_new_episodes.py` — chains Taddy import → entity extraction → alias normalization → Notion sync → Spotify sync. Run with `--shows ai-daily-brief` or `--all`.

**Required env vars** (in `.env.local`):
- `DATABASE_URL` — Neon connection string (`common.py` also takes `NEON_DATABASE_URL`, the repo secret's name; the workflows pass that secret in as `DATABASE_URL`)
- `OPENROUTER_API_KEY` (or `OPENAI_API_KEY`) — for entity extraction
- `NOTION_TOKEN` — for Notion sync
- `TADDY_USER_ID` / `TADDY_API_KEY` — for Taddy transcript import

See `pipeline/scrapers/ai_daily/README.md` for full pipeline docs.

### Running Pipeline Scripts

The pipeline uses a Python venv and two `.env.local` files (repo root and `pipeline/`) that don't use `export`. `run_new_episodes.py` and `import_transcripts.py` load `~/.env` and both files themselves (`load_environment()`). The music orchestrator, `run_pipeline.py`, loads only the root `.env.local`, `~/.env` and the Spotify MCP's `.env` (`~/DevKev/personal/spotify-bulk-actions-mcp/.env`; `load_env()`), never `pipeline/.env.local`. A few helper modules (`announce.py`, `feed_check.py`, the intake judge) load nothing. When in doubt, export both files first:

**Working command pattern** (works for any script):
```bash
cd ~/DevKev/personal/list-maker && set -a && source .env.local && source pipeline/.env.local && set +a && cd pipeline && ./venv/bin/python3 <script>
```

- `set -a` / `set +a` — exports all sourced vars to child processes
- Must use `./venv/bin/python3` — system python3 doesn't have deps (psycopg2, etc.)
- The orchestrator (`run_new_episodes.py`) uses `common.py`'s `load_environment()` so it handles env loading itself, but still needs the venv

## Project-Specific Notes

- **SOP and TAL automated** - Both shows backfilled, playlists updated automatically via GitHub Actions
- **Scrape before transcribe** - SOP and TAL have song data on their websites
- **Mosaic artwork done** - See `marketing/` for playlist cover generators
- **Off Taddy since 2026-11-24** - every podcast still collected, except SOP, is imported from its own RSS feed; transcripts come from the publishers' pages (each show's `transcript_source` in `pipeline/show_config.py`); Culture Gabfest stays show notes only

## Notion surface — the Pod Lists hub

**Hub page (all DBs live under it):** https://app.notion.com/p/Pod-Lists-31c0501ef95080d1a3fde8fa8d5ce907 — **when you add/rename a DB or change what flows where, update the hub page's prose too** (Kevin browses from there; a DB he doesn't know exists might as well not).

| DB | ID | What |
|---|---|---|
| 🛠️ Tech Tools & Mentions | `982dafa0…` | Entities/mentions: podcasts + blogs + research (Sources/Items/URL columns; "Vetted sources" view) |
| 🍿 Media Recommendations | `3780501e…94657` | PCHH + Gabfest media entities |
| 📝 Tech Show Transcripts | `3780501e…62c9d` | Podcast full texts + Saved Episodes one-offs; **Clips** column = Kevin's highlights |
| 📰 Blog Posts | `37c0501e…93f5` | Curated article full texts (URL + Links Out) |
| 📥 Blog Intake | `37c0501e…1f53` | Every judged candidate + verdict/reason; **Pull anyway** ☑ is the override door |

## Relevant Docs & Links

- **Engineering principles:** `docs/principles.md` — distilled from Kevin's four research guides (legibility, automation planes, data provenance, dependency hygiene). Read before substantive pipeline changes; the full-reasoning canonical guides live in his Obsidian vault.
- **Plans:** the live arc is the move off Taddy (cut over 2026-11-24; Gabby owns its follow-ups): `claude-plans/2026-11-23-off-taddy-STATUS.md`, with its plan beside it. The earlier ones, all shipped, sit at the top of `claude-plans/`: `2026-09-02-curated-intake-v2/` (judged intake + ads as data), `2026-09-03-phase-4/`, `2026-09-04-phase-5/`, and `2026-09-01-ground-it-cleanup-plan.md` (the cleanup pass and Kevin's decisions)
- **Origins:** `claude-plans/archive/2025/2025-12-12-initial-plan.md` and `…-project-context.md` (the original research chats, summarized)
- **Original research chats:**
  - `~/Documents/HG Main/0.0 Daily Notes + Projects/2025/Q4/11 Nov/Projects/Notes organizer workflow - agent/AI chats on this topic/Unknown - CSV Playlist Creation Guide_67e70c24.md`
  - `~/Documents/HG Main/0.0 Daily Notes + Projects/2025/Q4/11 Nov/Projects/Notes organizer workflow - agent/AI chats on this topic/Unknown - Workflow and transcript strategy_68eaedfe.md`
