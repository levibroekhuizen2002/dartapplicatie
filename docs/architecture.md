# Architecture

Dartapp separates HTTP handling, tournament rules and persistence, and browser presentation. The application still exposes `app:app` for Uvicorn and `python app.py` for local startup.

```mermaid
flowchart LR
    Browser --> Controllers
    Controllers --> Services
    Services --> Models
    Controllers --> Views
    Models --> SQLite
    Views --> Browser
    Application --> Controllers
```

## Layers

- **Application — `dartapp/application.py`:** creates the FastAPI app, installs middleware and static routes, initializes the database, and includes the controller routers. Startup-only bracket repair is registered here.
- **Models — `dartapp/models/`:** `database.py` owns SQLite setup, migrations, request tournament scoping, and account persistence helpers. `tournament.py` owns round-robin schedules, standings, bracket construction and advancement, live state, and WebSocket broadcasts.
- **Services — `dartapp/services/`:** transactional tournament creation/deletion, manual match-result correction, and audit-event persistence. Controllers validate requests and translate service outcomes into HTTP responses.
- **Controllers — `dartapp/controllers/`:** FastAPI routers are grouped by responsibility: accounts, pages/reports, tournament setup, and match scoring/simulation. Multi-step writes should move here incrementally rather than expanding the controller SQL.
- **Views — `dartapp/views/` and `dartapp/static/`:** the HTML template and browser assets. `views/assets.py` contains local vendor-asset fallback paths and loading.
- **Compatibility — `app.py` and `dartapp/server.py`:** keep established startup and import paths working. New application code belongs in the MVC layers, not these compatibility entry points.

## Database and test isolation

The default SQLite file remains in the repository root. Set `DARTAPP_DB_PATH` before starting the app or importing it in a test to use a separate database. Production deploys symlink the shared database into the release; tests must use temporary files and must never clear or point at the production database.

`schema_migrations` records applied versions. Version 1 upgrades the legacy schema once; new schema changes belong in `models/migrations.py` as a new immutable migration. Before applying pending migrations, the app creates a SQLite online-backup snapshot. Operators can also run `python -m dartapp.models.backups`; use `DARTAPP_BACKUP_DIR` to place snapshots on a separate persistent volume. The helper retains the 14 newest snapshots.

Tournament mutation routes must authorize the selected tournament, not merely trust a request query or body ID. Manager sessions are limited to their owned active tournament. Board terminals authenticate using a per-tournament high-entropy token stored only as a SHA-256 digest; the token identifies its tournament even without a signed-in manager or a tournament already marked live. Tokens authorize `/api/action` only and are restricted to live-board actions. CORS is disabled unless exact origins are configured through `DARTAPP_CORS_ORIGINS`; session and board cookies are `HttpOnly`, `SameSite=Lax`, and secure by default.

Tablet pairing uses a five-minute, one-use claim whose secret is carried only in a URL fragment; the database stores its digest. After an authenticated owner selects a tournament and board, the tablet polls with a separate device credential and receives that credential in an `HttpOnly` cookie. Device credentials are stored as hashes and scoped to one tournament and board; a unique database constraint prevents two tablets taking the same board. The displayed board count and scheduling IDs come from current pairings, not the legacy settings field. Reassignment refuses to detach a started match; unstarted assignments can return to the queue.

Manual match-result overrides, score undos, draw changes, tournament resets/deletions, and board-token rotation/revocation write before/after details to `tournament_audit_log`. Owners can read the retained events through `/api/tournaments/{id}/audit`. Audit rows intentionally survive tournament deletion.

Fresh databases require `DARTAPP_BOOTSTRAP_ADMIN_NAME`, `DARTAPP_BOOTSTRAP_ADMIN_USERNAME`, and a unique `DARTAPP_BOOTSTRAP_ADMIN_PASSWORD` of at least 12 characters. These variables are only used to create the initial administrator; never commit them. For local HTTP development, explicitly set `DARTAPP_COOKIE_SECURE=false`.

## Full tournament regression

`test_full_16_player_poules_and_knockout_tournament` runs the application endpoints against the test database:

1. Adds 16 players and configures four boards and four groups.
2. Starts the poules, verifies four groups of four and all 24 round-robin fixtures.
3. Plays every poule match through match start, bull choice, alternating 501 scoring, confirmed checkouts, and next-match assignment.
4. Advances the top two from each group, builds winner and consolation brackets, and plays every knockout match through the same live scoring actions.
5. Verifies the 24 poule matches and 14 knockout matches finish, bracket winners advance correctly, and the final report contains a winner and group standings.

Run it together with the regression suite:

```powershell
python -m unittest discover -s tests -v
```

Simulation endpoints accept an optional `seed` query parameter to make generated results repeatable, for example `POST /api/simulate-tournament?seed=20261203`. Omitting the seed preserves random simulation.

For four-player poules, match order and writer assignments follow the printed score sheet:

| Match | Writer |
|---|---|
| A–B | C |
| C–D | A |
| B–C | D |
| D–A | B |
| B–D | C |
| A–C | D |

## Current improvement opportunities

Some poule and bracket orchestration remains in large controller/model modules. Continue extracting bounded tournament use cases and repositories, preserving the existing regression suite at each step. Browser smoke coverage should include manager sign-in from a tablet pairing claim, device pairing, match scoring, and tournament completion. Simulation is reproducible with a seed, but still chooses winners uniformly rather than modeling player strength or match history.
