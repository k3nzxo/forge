# Forge

Kommandozentrale für den Discord-Server **kenzxo.dev**. Arbeitet nur auf diesem Server (`GUILD_NAME`, Standard
`kenzxo.dev`, oder `GUILD_ID`); auf anderen legt er nichts an und schreibt nichts.

## Kanäle

| Kanal | Inhalt |
|---|---|
| ÜBERSICHT / #dashboard | eine Live-Nachricht: Projekte, Server (CPU/RAM/Disk), Container, Backups, Werkstatt + Diagramm (Antwortzeit, Verfügbarkeit, CPU/RAM über 24 h) |
| ÜBERSICHT / #feed | alles kurz in einer Zeile, Montag 9 Uhr Wochenbericht |
| ÜBERSICHT / #deploys | „🔨 wird deployed …“ → „🚀 ist live nach 1:14“, live bearbeitet |
| ÜBERSICHT / #alerts | Seite down (zählt live mit), Container läuft nicht, Backup fehlt, Speicher knapp |
| PROJEKT / #commits | jeder Push mit `+/−` je Commit |
| PROJEKT / #github | Pull Requests und Issues |
| PROJEKT / #server | Projekt-Status mit Deploy-Verlauf, Containern und Commit-Heatmap |
| WERKSTATT / #auftraege | Aufträge an die Claude-Arbeiter, je Auftrag ein Thread |

Kanäle legt Forge beim Start selbst an.

## Werkstatt

- `/auftrag` – Claude Code setzt etwas um: eigener Zweig `forge/<nr>-…`, live im Thread (Plan, Schritte, Dauer),
  am Ende Pull Request mit Buttons **Mergen** / **Verwerfen**, danach **Deployen**.
- `/frage` – Frage zum Code, ändert nichts. `/review` – PR prüfen lassen.
- Im Thread weiterschreiben (oder `/weiter`): derselbe Arbeiter macht mit demselben Verlauf weiter.
- Immer nur ein Arbeiter gleichzeitig, höchstens `WORKER_MAX_MIN` (60) Minuten pro Durchgang.
- Nur der Server-Owner (oder `OWNER_ID`) darf Aufträge geben, mergen und deployen.
- Commits ohne KI-Hinweise: Claude ist so eingestellt, Forge entfernt Reste vor dem Push.

## Befehle

`/status` · `/commits` · `/deploys` · `/deploy` · `/auftrag` · `/frage` · `/review` · `/werkstatt` · `/weiter` · `/hilfe`

## Aufbau

- `forge` – der Bot (ohne Docker-Zugriff). Liest Git-Stand und Backups nur lesend.
- `docker-proxy` – Container-Liste für den Bot, nur lesen.
- `deployer` – führt nur die Deploy-Befehle aus `projects.json` aus, nur intern, nur mit `DEPLOY_SECRET`.

Projekte stehen in `projects.json` (Repo, Seite, Health, Git-Ordner, Backups, Compose-Projekt, Deploy-Befehl,
Regeln für die Arbeiter).

## .env (nie committen)

```
DISCORD_TOKEN=...
GITHUB_TOKEN=...              # fine-grained: Contents + Pull requests lesen/schreiben, Issues lesen
CLAUDE_CODE_OAUTH_TOKEN=...   # aus "claude setup-token" (oder ANTHROPIC_API_KEY)
DEPLOY_SECRET=...             # beliebig lang, zufällig
```

## Lokal testen

```bash
python -m venv .venv && .venv/Scripts/pip install -r requirements.txt pytest
.venv/Scripts/python -m pytest -q
```
