# list-maker-cron — durable pipeline trigger (Cloudflare Worker)

This Worker is the **durable control plane** for the whole pipeline. ONE cron
(`30 20 * * *`, ~3:30pm CT) fires daily; `dispatchesFor()` in `worker.js` decides
what that day dispatches via GitHub `workflow_dispatch` (pinned by `worker.test.js`):

| When (UTC 20:30)  | Workflow                    | What runs                                          |
|-------------------|-----------------------------|----------------------------------------------------|
| every day         | `entities.yml`              | AI Daily, Machine Gods, PCHH, Culture Gabfest → Notion |
| Mon               | `pipeline.yml` show_id=2    | This American Life (music → Spotify)               |
| Wed, Fri          | `pipeline.yml` show_id=1    | Switched on Pop (music → Spotify)                  |
| Mon               | `eval.yml`, `blogs.yml`     | extraction eval; curated intake (discover + judge)    |
| 1st + 15th        | `entities.yml` `pulse=true` | the biweekly Slack pulse, run AFTER that day's import |

**Why it exists:** GitHub auto-disables `schedule:` crons in public repos after 60
days of inactivity — silently. A Cloudflare Worker Cron has no such limit, so every
workflow's `schedule:` block is gone and this Worker is their only trigger. Why one
cron: the Workers Free plan caps cron triggers at 5 **per account** (verified
2026-08-26) and other projects need slots. The single cron string lives in two places
that must match: `triggers.crons` in `wrangler.jsonc` and `DAILY_CRON` in `worker.js` —
the Worker says so if they ever drift.

**Where its messages go:** Slack, but only once its own `SLACK_WEBHOOK_URL` secret is set.
It isn't (read 2026-12-24; why: `docs/alerts.md`), so today they reach its logs only.
`/health` adds how yesterday's started runs ended, but not a start GitHub refused: with a
dead key it can look fine. What does get told is a failing check in the daily run, which is
how the GitHub key's end is announced, while runs still start (next section).

## Renewing the GitHub key

Every run is started with one GitHub key, the Worker's `GH_PAT` secret. When it ends, no
podcast or music run starts. GitHub sends the key's end date with every answer, the Worker
keeps the last one, and three weeks ahead the daily run fails its `github_key_countdown`
check, which opens an issue while everything still works. A date it can't read fails the
same check. **No date is written down anywhere, so a renewal is only these steps**, about
two minutes on a phone:

1. **Make the key:** open
   [this filled-in GitHub form](https://github.com/settings/personal-access-tokens/new?name=list-maker+timer&description=Starts+list-maker%27s+daily+runs+from+its+Cloudflare+timer&target_name=khglynn&expires_in=366&actions=write),
   signed in as `khglynn`. The name, the end date (a year out) and the one permission
   (Actions: read and write) are filled in.
2. **The one thing the link can't fill in:** under **Repository access** pick **Only select
   repositories**, then `khglynn/list-maker`. Then **Generate token**, and copy it.
3. **Paste it into the timer:** open
   [its settings in Cloudflare](https://dash.cloudflare.com/759a850a3af3e2fbf1ab036e7eb2f231/workers/services/view/list-maker-cron/production/settings)
   (the personal trimm account). Under **Variables and Secrets** edit `GH_PAT`, paste the key
   as its value, keep its type **Secret**, and press **Deploy**.

The next daily run starts with the new key, `/health` shows its end date, and the issue
closes itself after two green runs. Leave the old key alone, since it ends by itself. The new
one is only for this timer, which starts runs and reads whether they passed, nothing else.

## Did the work actually run? (since 2026-09-03)

Dispatching is not the same as running, and until this landed the difference was
invisible: a *successful* dispatch was recorded nowhere, so success and forgetting
were the same code path. That is how 2026-08-06 (a run GitHub cancelled) and
2026-08-16 (no run at all) both passed in silence.

Now every successful dispatch writes a record to the `DISPATCH_LOG` KV namespace,
and the **next** day's fire reads yesterday's records back, asks GitHub what became
of each run, and posts to Slack anything that is not `success`. Three states, worded
apart on purpose — an alert that blurs them stops meaning anything:

| Slack line | Means |
|---|---|
| `cron trigger FAILED — the pipeline was NOT started` | the dispatch never left (expired PAT, GitHub down) |
| `<workflow> never started / failed / was cancelled` | the dispatch landed; the run did not succeed |
| `⚠️ … could not be checked` | the *verifier* failed. The run may be fine. Retried next fire |

Correlation is by time, not by run id: `workflow_dispatch` answers `204 No Content`
and GitHub's run objects carry no record of the inputs a dispatch supplied, so there
is nothing to match on but the clock. Scoping the lookup to one workflow file is
enough because all four workflows carry `concurrency: {group: github.workflow}`, so
at most one legitimate run is ever in flight. When two runs follow a dispatch (a
scheduled run plus a manual re-run — this really happened on 2026-09-02) the
**earliest** wins, so a re-run can never bury the failure the alarm exists to report.

**`GET /health`** — ungated, no secrets, starts no work:

```json
{ "worker": "list-maker-cron",
  "last_fire":   { "at": "…", "cron": "30 20 * * *" },
  "last_verify": { "at": "…", "results": [ { "workflow": "…", "verdict": "success" } ] },
  "github_key":  { "read_at": "…", "ends_at": "2027-01-20 06:00:00 UTC" } }
```

`github_key` is the key's end date exactly as GitHub's last answer gave it, `null` inside
when that answer had none.

`last_verify` distinguishes *checked and fine* from *never checked*: with no
`GH_PAT` it carries `"skipped"` instead of `"results"`, because an empty results
array would read as a clean bill of health nothing ever gave.

`last_fire` is written *before* every guard in `scheduled()`, so it survives an
expired PAT, a drifted cron string and a dead Slack. That is deliberate: it is the
one signal an outside watcher can use to tell "this Worker is alive" from "this
Worker is gone" — the single failure no code inside a Worker can ever report about
itself. `fleet-watchdog` (in `khglynn/self-hosted-mcps`) polls it and alerts when
`last_fire` is older than 26h.

## Deploy (personal **trimm** Cloudflare)

**A merge goes live by itself.** Gabby's nightly run deploys what merged to `main` with a
plain `wrangler deploy`. It takes only a Worker whose config is JSON and holds no database,
which is why this one is `wrangler.jsonc` and has no `deploy` script.

**By hand:** `npx wrangler whoami` must say `Kevin@trimm.co's Account` (if it names Tecovas,
stop), then `npx wrangler deploy` in this folder. Secrets stay on the Worker. `npx wrangler
rollback` puts the version before back, and a pasted secret is a version of its own: rolling
back past a key renewal can bring the old key back, so check `github_key` on `/health` after
the next run and paste the new key again if it did.

**Deploy before pasting a key,** when both wait: the nightly run takes a paste for the newest
version and skips the merge, so that merge then needs a deploy by hand.

What it needs to exist, all in place since September 2026:

- **`GH_PAT`** (secret): the GitHub key, above.
- **`DISPATCH_LOG`** (KV namespace, id in `wrangler.jsonc`): dispatch receipts with a 3-day
  life, and the `meta:*` keys `/health` returns.
- **`TRIGGER_TOKEN`** (secret, optional): turns on the manual trigger below.
- **`SLACK_WEBHOOK_URL`** (secret, optional, not set): see "Where its messages go".

## Endpoints

Live URL: `https://list-maker-cron.kevinhg.workers.dev` (verified 2026-09-03).

```
GET /health                                                           # ungated
GET /?token=<TRIGGER_TOKEN>                                           # entities.yml
GET /?token=<TRIGGER_TOKEN>&workflow=pipeline.yml&show_id=1
```

Without `TRIGGER_TOKEN` the manual trigger returns 403 (the cron is unaffected).
`/health` is answered before both the token gate and the `GH_PAT` check, because an
unset PAT is exactly the kind of outage it exists to stay legible through. A manual
trigger records itself like any other dispatch, so it gets verified too.

A field nothing has written yet is `null` until the next 20:30 UTC cron. That is expected,
not a failure.

## Local test
`env -u CLOUDFLARE_API_TOKEN wrangler dev`, then trigger a scheduled event.
