# Dartapp

Dartapp is a FastAPI application for running local darts tournaments. It uses a Model-View-Controller structure and keeps the existing `app:app` ASGI import and `python app.py` startup command.

## Project layout

```text
app.py                      Compatibility entry point
dartapp/
  application.py            FastAPI setup, middleware, startup, and router wiring
  server.py                 Compatibility facade for former app.py imports
  models/
    database.py             SQLite schema, request scoping, and account persistence
    tournament.py           Schedules, standings, brackets, and live tournament state
  controllers/
    accounts.py             Authentication, users, and tournament directory endpoints
    matches.py              Match actions, scoring, simulation, and WebSockets
    pages.py                Page, static compatibility, and report endpoints
    tournaments.py          Tournament setup, poules, players, and bracket endpoints
  views/
    page.py                 HTML template loader
    templates/index.html    Main application page
  static/
    css/app.css             Application styles
    js/app.js               Vue application
    vendor/                 Vue and Tailwind dependencies
    images/                 Application images
tests/
  test_tournament_regressions.py
```

See [docs/architecture.md](docs/architecture.md) for the module boundaries and the full 16-player test flow.

## Run locally

Install the dependencies from `requirements.txt`, then start the app with:

```powershell
python app.py
```

The server listens on port 8000. Existing deployments can continue to use `uvicorn app:app`.

By default, the SQLite database is stored as `devil_darts_lopik.db` in the repository root. Set `DARTAPP_DB_PATH` to use a different database file; tournament data is not part of the application source or static assets.

On the first run against an empty database, configure the initial administrator through environment variables before starting the server:

```powershell
$env:DARTAPP_BOOTSTRAP_ADMIN_NAME = "Tournament Administrator"
$env:DARTAPP_BOOTSTRAP_ADMIN_USERNAME = "choose-a-username"
$env:DARTAPP_BOOTSTRAP_ADMIN_PASSWORD = "<unique password of at least 12 characters>"
python app.py
```

These values are used only to create the first administrator and are not written to configuration files. Existing databases with a tournament administrator do not need bootstrap variables. Session cookies are secure by default; for local plain-HTTP development only, set `DARTAPP_COOKIE_SECURE=false`. Cross-origin access is disabled by default; if it is required, set `DARTAPP_CORS_ORIGINS` to a comma-separated list of exact trusted origins.

To pair a board terminal, open **Baanbeheer (Tablet)** on the tablet and scan its temporary pairing QR with a signed-in tournament manager's device. The manager selects the tournament and board number; the tablet receives its own tournament-and-board-scoped credential automatically. Pair boards before starting a tournament. The board count is derived from these pairings, and schedules use the paired board numbers (which may be non-contiguous). Pairings can be changed during play, but changing a board with a match already started is refused so its live score cannot be orphaned. Older tournament board tokens remain supported for existing terminals.

Database schema changes are versioned and applied once. Existing databases are backed up before a pending migration. To make an operator-initiated SQLite snapshot, run:

```powershell
python -m dartapp.models.backups
```

Backups are written to `DARTAPP_BACKUP_DIR`, or to a `.backups` directory beside the database, and the 14 newest snapshots are retained. For ongoing protection, schedule the command daily and store backups outside the application checkout. Tournament owners can inspect correction and lifecycle events at `/api/tournaments/{id}/audit`.

## Tests

```powershell
python -m unittest discover -s tests -v
```

The regression suite includes a complete isolated 16-player poules-and-knockout tournament, tenant-isolation and score-terminal authorization checks, migration/backup checks, and match-correction audit assertions.
