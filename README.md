# Forge

Discord-Bot für den Server **kenzxo.dev**. Zeigt, was in den Projekten passiert:

| Kanal | Inhalt |
|---|---|
| ÜBERSICHT / #feed | alles kurz in einer Zeile |
| ÜBERSICHT / #deploys | neuer Stand ist live (mit Commits seit dem letzten Deploy) |
| ÜBERSICHT / #alerts | Seite antwortet nicht, Backup fehlt, Speicher knapp |
| PROJEKT / #commits | jeder Push auf den Hauptzweig |
| PROJEKT / #github | Pull Requests und Issues |
| PROJEKT / #server | Status-Nachricht, alle 5 Minuten aktualisiert |
| BOT / #befehle | `/status`, `/commits`, `/deploys` |

Kanäle legt Forge beim Start selbst an. Er arbeitet nur auf dem Server `GUILD_NAME` (Standard `kenzxo.dev`)
bzw. `GUILD_ID`; auf anderen Servern legt er nichts an und schreibt nichts.

## Projekte

In `projects.json`. Pro Projekt: GitHub-Repo, Seite + Health-Adresse, Git-Ordner auf dem Server (für Deploys)
und Backup-Ordner. Die Ordner werden in `docker-compose.yml` nur lesend eingebunden.

## Server

```bash
cd ~/forge && git pull && docker compose up -d --build
docker compose logs -f --tail 50
```

`.env` (nie committen):

```
DISCORD_TOKEN=...
GITHUB_TOKEN=...   # fine-grained, nur lesen: Contents, Pull requests, Issues
```

## Lokal testen

```bash
python -m venv .venv && .venv/Scripts/pip install -r requirements.txt pytest
.venv/Scripts/python -m pytest -q
```
