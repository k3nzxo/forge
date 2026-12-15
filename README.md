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
