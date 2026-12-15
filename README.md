# Forge

The workstation on the Discord server **kenzxo.dev**. Only works on this server (`GUILD_NAME`, default
`kenzxo.dev`, or `GUILD_ID`); on any other server it creates nothing and writes nothing.

## Channels

| Channel | What is in it |
|---|---|
| ⚒ HQ / 📊・dashboard | one live message: status headline and the status board image (projects, server gauges, 24 h response time, availability, CPU/RAM, containers, workshop), redrawn every minute |
| ⚒ HQ / 🎛・control | control panel: per project **Job**, **Ask**, **Review PR**, **Deploy**, **Containers** (logs + restart) |
| ⚒ HQ / 📰・feed | everything in one line each, weekly report on Mondays at 9:00 |
| ⚒ HQ / 🚀・deploys | "🔨 Deploying …" → "🚀 is live after 1m 14s", edited live |
| ⚒ HQ / 🚨・alerts | site down (counts up live), container down, backup missing, disk almost full, with a ping |
| PROJECT / 📝・commits | every push with `+/−` per commit |
| PROJECT / 🔀・pull-requests | pull requests and issues |
| PROJECT / 📈・status | project status with deploy history, containers and commit heatmap |
| 🛠 WORKSHOP / 🛠・jobs | one thread per Claude job |
| 🛠 WORKSHOP / 📋・board | task board: collect work, **Open** → **Run as job** |
| 🤖 SYSTEM / ⌨・commands | slash commands |
| 🤖 SYSTEM / 🧾・audit | everything Forge did on your behalf (deploys and restarts with full output, merges, jobs) |

Forge creates (and renames) the channels itself on start. Bot-only channels are read-only for everyone else.

## Workshop

- **Job** (`/job`): Claude Code builds something on its own branch `forge/<nr>-…`, live in the thread (plan, steps,
  time), then a pull request with **Merge** / **Discard**, after that **Deploy**.
- **Ask** (`/ask`): question about the code, changes nothing. **Review PR** (`/review`): review a pull request.
- Keep writing in the thread (or `/continue`): the same worker carries on with the same conversation.
- One worker at a time, at most `WORKER_MAX_MIN` (60) minutes per run.
- Only the server owner (or `OWNER_ID`) can start jobs, merge, deploy and restart.
- Commits without AI hints: Claude is configured that way, Forge removes leftovers before pushing.

## Commands

`/status` · `/commits` · `/deploys` · `/deploy` · `/logs` · `/job` · `/ask` · `/review` · `/jobs` · `/continue` ·
`/task` · `/tasks` · `/help`

## Services

- `forge` – the bot (no Docker access). Reads git state and backups read-only.
- `docker-proxy` – container list and logs for the bot, read-only.
- `deployer` – only runs the deploy commands from `projects.json` and `docker compose restart <service>` for
  services of those projects; internal only, only with `DEPLOY_SECRET`.

Projects live in `projects.json` (repo, site, health check, git folder, backups, compose project, deploy command,
rules for the workers, title and emoji).

## .env (never commit)

```
DISCORD_TOKEN=...
GITHUB_TOKEN=...              # fine-grained: Contents + Pull requests read/write, Issues read
CLAUDE_CODE_OAUTH_TOKEN=...   # from "claude setup-token" (or ANTHROPIC_API_KEY)
DEPLOY_SECRET=...             # long and random
```

## Local tests

```bash
python -m venv .venv && .venv/Scripts/pip install -r requirements.txt pytest
.venv/Scripts/python -m pytest -q
```

## Operations (Forge 4)

| What | Where |
|---|---|
| **Worker container** | Claude runs in `worker` (`forge.runner`): only the Claude access and `/work`. No Discord, GitHub or deploy keys, no Docker. |
| **Previews** | Every job with a pull request on a project with `preview` gets its own stack (`previews/<key>.yml`) with a database restored from the newest backup. `preview-gate` lets only the owner in (secret link, 12 h). |
| **Rollback** | *Roll back* on the newest deploy in #deploys: commits the previous files as a new commit and deploys it. |
| **Smoke check** | After every deploy the `pages` of the project are fetched; failures go to #alerts. |
| **Error watcher** | Container logs are scanned every minute for tracebacks, ERROR lines and 5xx. Each error is one alert with *Fix with worker* and *Mute*. `/errors` |
| **Routines** | ⏰ routines: jobs on a schedule (`daily 06:00`, `mon 09:00`, `monthly 1 09:00`). Templates: dependency updates, security review, code health. |
| **Morning brief** | 08:00 in #feed: status, commits, deploys, uptime, errors, open PRs, routines, usage. |
| **Backup test** | Sundays 05:00 (and `/backuptest`): restores the newest dump into a throwaway Postgres without network. |
| **Projects** | `/project new` or ➕ in #control: channels, status, commits, workshop; creates the repo if missing. Deploy runs `git pull --ff-only && docker compose up -d --build` in `~/<folder>`. |
| **Roles** | Hoisted *Owner* and *Bots* roles for a clean member list. |

Server needs `RUNNER_SECRET` in `.env`, a DNS record for the preview host and a Caddy block `preview.juiced.team { reverse_proxy forge-preview-gate:8097 }`.

## Forge 5

| What | Where |
|---|---|
| **Snapshots** | Before every deploy of a project with `db`, the database is dumped to `data/predeploy` (12 kept). *Restore data* on the newest deploy, `/snapshots`, `/snapshot`. Restoring first saves the current data and runs in one transaction. |
| **Expiry** | Every morning: SSL certificates, domains (RDAP), server disk and storage box with a growth forecast. |
| **Server** | `/server`: pending OS updates and reboots (read from the host, read only). Weekly in #feed with the console commands. |
| **Offsite backup** | Daily restic backup of the backup folders when `RESTIC_REPOSITORY` and `RESTIC_PASSWORD` (plus the provider keys) are in `.env`. |
| **Restart loops** | A container that starts 3 times in 10 minutes pings you with its last log lines. |
| **Budget** | `/budget`: monthly limit for the workers. 80 % warns, 100 % pauses routines and new jobs ask first. |
| **Chat** | 💡・chat: every message that is not about a project gets its own thread with a worker (questions, texts, research, scripts). Files the worker makes in its folder are attached to the thread. |
| **Browser for workers** | Projects with `dev` in projects.json: `look up` starts the project inside the worker (own SQLite database with demo data), `look shot` screenshots pages after clicks/typing and prints JS errors. Workers reproduce visual bugs first and post `before-*`/`after-*` screenshots in the thread. |
| **Token usage** | Jobs count tokens (input + output) instead of dollars; `/budget` sets a monthly limit in million tokens. |
| **Self-check** | After a preview is up, a throwaway Chromium screenshots the `shots` pages on live and preview (desktop and mobile), posts the comparison and sends problems (HTTP errors, new JavaScript errors) back to the worker once. |
| **Phone** | DM Forge text, a voice message (needs `GROQ_API_KEY` or `OPENAI_API_KEY`) or screenshots: it asks which project and starts a job, a question or a task. |
| **Memory** | `/remember`, `!remember`: notes every future worker on that project gets. `/memory` lists and removes them. |
| **Chains** | `/job after:<n>` or `!next …`: starts when the pull request of job n is merged. |
| **Thread commands** | `!merge` `!drop` `!stop` `!preview` `!links` `!next` `!remember` `!status` `!help` |
| **Quick jobs** | ⚡ *Quick* in #control: templates for bugs, texts, pages, design, small features, speed. `/job screenshot:` attaches a file. |
| **Lighthouse** | Google PageSpeed (mobile) 90 s after every deploy and weekly; a drop of 10 points warns. `/lighthouse` |
| **Status page** | `status.kenzxo.dev` (served by `preview-gate`): uptime per day for 90 days, incidents. |
| **Slow queries** | `/slowqueries` and weekly: top queries from `pg_stat_statements`, *Optimize with worker*. |
| **Visitors** | `/visitors`: page views and visitors from the web server's access log (IP shortened, no cookies). |
| **Monthly report** | On the 1st in #feed as an image, `/report` any time. |
| **Quiet hours** | `/quiet`: 23–8 by default, only outages, stuck deploys and restart loops ping. |
| **Full rebuild** | `/rebuild`: rebuilds all of Forge, the deployer included, from Discord. A throwaway helper container does it (the deployer cannot replace itself), Forge reports the result in #audit when it is back. The 🚀 Deploy button of Forge only rebuilds bot, worker and status page. |
| **Archive** | Every night at 4:30 yesterday's messages of the busy channels become one log file per channel in #archive (and `data/logs`), then the channels are cleared. `/tidy` does it now. Finished job threads are archived after a day without messages and deleted after 30 days; the whole thread goes to #archive and `data/logs/jobs` first. Open pull requests are never touched. |
| **General questions** | `/ask` with *General* or the *General question* button in DMs: answered without a repository, web search allowed. |
| **Watch-only projects** | Projects without `repo` (kenzxo.dev) get status, uptime, containers, errors and backups, but no workshop. |
