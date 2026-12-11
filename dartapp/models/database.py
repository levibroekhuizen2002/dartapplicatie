"""SQLite persistence, request scoping, and account persistence helpers."""

import base64
import contextvars
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import threading
import time

from fastapi.responses import JSONResponse

from .backups import create_database_backup
from .migrations import (
    apply_pending_migrations,
    has_pending_migrations,
    initialize_migration_table,
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.environ.get(
    "DARTAPP_DB_PATH",
    os.path.join(BASE_DIR, "devil_darts_lopik.db")
)

TOURNAMENT_TABLES = ("settings", "players", "matches", "throws", "poule_formats")

request_tournament_id = contextvars.ContextVar("request_tournament_id", default=None)

mutation_lock = threading.RLock()

state_cache_lock = threading.RLock()

state_cache = {}

def invalidate_state_cache(tournament_id=None):
    with state_cache_lock:
        if tournament_id is None:
            state_cache.clear()
        else:
            state_cache.pop(int(tournament_id), None)

def get_cached_full_state(tournament_id):
    key = int(tournament_id)
    with state_cache_lock:
        cached = state_cache.get(key)
        if cached is not None:
            return cached
    token = request_tournament_id.set(key)
    try:
        from .tournament import get_full_state

        state = get_full_state()
    finally:
        request_tournament_id.reset(token)
    with state_cache_lock:
        state_cache[key] = state
    return state

def payload_int(payload, key, default=None, minimum=None, maximum=None):
    value = payload.get(key, default)
    if value is None:
        raise ValueError(f"{key} ontbreekt.")
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{key} moet een geldig geheel getal zijn.")
    if minimum is not None and value < minimum:
        raise ValueError(f"{key} is te klein.")
    if maximum is not None and value > maximum:
        raise ValueError(f"{key} is te groot.")
    return value

class ScopedCursor:
    def __init__(self, cursor, connection):
        self._cursor = cursor
        self._connection = connection

    def execute(self, sql, parameters=()):
        return self._connection._execute_scoped(self._cursor, sql, parameters)

    def executemany(self, sql, seq_of_parameters):
        if request_tournament_id.get() is None:
            return self._cursor.executemany(sql, seq_of_parameters)
        for parameters in seq_of_parameters:
            self._connection._execute_scoped(self._cursor, sql, parameters)
        return self._cursor

    def __getattr__(self, name):
        return getattr(self._cursor, name)

class ScopedConnection(sqlite3.Connection):
    def cursor(self, *args, **kwargs):
        return ScopedCursor(super().cursor(*args, **kwargs), self)

    def execute(self, sql, parameters=()):
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql, seq_of_parameters):
        return self.cursor().executemany(sql, seq_of_parameters)

    def _execute_scoped(self, cursor, sql, parameters=()):
        tournament_id = request_tournament_id.get()
        if tournament_id is None:
            return cursor.execute(sql, parameters)
        normalized = sql.lstrip().lower()
        if "sqlite_master" in normalized:
            return cursor.execute(sql, parameters)
        table = next((name for name in TOURNAMENT_TABLES if re.search(rf"\b{ name }\b", normalized)), None)
        if not table or normalized.startswith(("create ", "alter ", "pragma ")):
            return cursor.execute(sql, parameters)
        already_scoped = False
        if table == "settings":
            original_sql = sql
            sql = sql.replace("WHERE id = 1", "WHERE tournament_id = ?", 1).replace("WHERE id=1", "WHERE tournament_id = ?", 1)
            already_scoped = sql != original_sql
        if normalized.startswith(("select ", "update ", "delete ")):
            marker = " where "
            lower_sql = sql.lower()
            if marker in lower_sql and not already_scoped:
                position = lower_sql.index(marker) + len(marker)
                sql = sql[:position] + "tournament_id = ? AND " + sql[position:]
                parameters = tuple(parameters)
                if normalized.startswith("update "):
                    set_parameter_count = sql[:position].count("?")
                    parameters = (
                        parameters[:set_parameter_count]
                        + (tournament_id,)
                        + parameters[set_parameter_count:]
                    )
                else:
                    parameters = (tournament_id,) + parameters
            elif marker not in lower_sql:
                insert_at = len(sql)
                for keyword in (" order by ", " group by ", " limit "):
                    found = lower_sql.find(keyword)
                    if found >= 0:
                        insert_at = min(insert_at, found)
                sql = sql[:insert_at] + " WHERE tournament_id = ?" + sql[insert_at:]
                parameters = tuple(parameters) + (tournament_id,)
            elif already_scoped:
                position = lower_sql.index(marker) + len(marker)
                parameters = tuple(parameters)
                if normalized.startswith("update "):
                    set_parameter_count = sql[:position].count("?")
                    parameters = (
                        parameters[:set_parameter_count]
                        + (tournament_id,)
                        + parameters[set_parameter_count:]
                    )
                else:
                    parameters = (tournament_id,) + parameters
        result = cursor.execute(sql, parameters)
        if (normalized.startswith("insert ") or normalized.startswith("insert or ")) and "tournament_id" not in normalized:
            inserted_rowid = cursor.lastrowid
            cursor.execute(f"UPDATE {table} SET tournament_id = ? WHERE rowid = ?", (tournament_id, inserted_rowid))
        return result

def set_request_tournament(request):
    if hasattr(request, "query_params"):
        requested = request.query_params.get("tournament_id") or request.query_params.get("tournament")
        if requested and str(requested).isdigit():
            raw = sqlite3.connect(DB_PATH)
            exists = raw.execute("SELECT 1 FROM tournaments WHERE id = ?", (int(requested),)).fetchone()
            raw.close()
            if exists:
                return int(requested)
    cookies = getattr(request, "cookies", {})
    token = cookies.get("darts_session") if cookies else None
    if token:
        raw = sqlite3.connect(DB_PATH)
        row = raw.execute(
            "SELECT u.active_tournament_id FROM auth_sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token = ? AND s.expires_at > ?", (token, int(time.time()))
        ).fetchone()
        raw.close()
        if row and row[0]:
            return row[0]
    raw = sqlite3.connect(DB_PATH)
    active_row = raw.execute(
        "SELECT t.id FROM tournaments t JOIN settings s ON s.tournament_id = t.id "
        "WHERE s.status IN ('poules', 'knockout') ORDER BY t.id DESC LIMIT 1"
    ).fetchone()
    if not active_row:
        active_row = raw.execute("SELECT id FROM tournaments ORDER BY id DESC LIMIT 1").fetchone()
    raw.close()
    if active_row:
        return active_row[0]
    return 1

def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=20.0, factory=ScopedConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA cache_size=-8192;")
    return conn

SESSION_TTL_SECONDS = 60 * 60 * 12
BOARD_TOKEN_COOKIE = "darts_board_token"
BOARD_DEVICE_COOKIE = "darts_board_device"
COOKIE_SECURE = os.environ.get("DARTAPP_COOKIE_SECURE", "true").strip().lower() not in {
    "0", "false", "no", "off",
}

def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 240000)
    return base64.b64encode(salt).decode(), base64.b64encode(digest).decode()

def verify_password(password, salt_b64, digest_b64):
    salt = base64.b64decode(salt_b64)
    expected = base64.b64decode(digest_b64)
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 240000)
    return hmac.compare_digest(actual, expected)

def create_session(conn, user_id):
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO auth_sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
        (token, user_id, int(time.time()) + SESSION_TTL_SECONDS),
    )
    return token

def current_user(request, conn):
    token = request.cookies.get("darts_session")
    if not token:
        return None
    row = conn.execute(
        """SELECT u.* FROM auth_sessions s
           JOIN users u ON u.id = s.user_id
           WHERE s.token = ? AND s.expires_at > ?""",
        (token, int(time.time())),
    ).fetchone()
    return dict(row) if row else None

def require_permission(request, permission):
    conn = get_db()
    user = current_user(request, conn)
    if user and permission in ("can_tournament", "can_settings"):
        active_tournament_id = user.get("active_tournament_id")
        requested_tournament_id = request_tournament_id.get() or active_tournament_id
        owns_active = conn.execute(
            "SELECT 1 FROM tournaments WHERE id = ? AND owner_id = ?",
            (active_tournament_id, user["id"]),
        ).fetchone()
        if not owns_active or requested_tournament_id != active_tournament_id:
            user = None
    conn.close()
    if not user or not user[permission]:
        return None
    return user

def has_board_access(request, tournament_id=None):
    cookies = getattr(request, "cookies", {})
    device_token = cookies.get(BOARD_DEVICE_COOKIE) if cookies else None
    pairing = get_tablet_pairing(device_token)
    tournament_id = tournament_id or request_tournament_id.get()
    if pairing and (
        tournament_id is None or int(pairing["tournament_id"]) == int(tournament_id)
    ):
        return True
    token = cookies.get(BOARD_TOKEN_COOKIE) if cookies else None
    return verify_board_token(tournament_id, token)


def get_tablet_pairing(device_token):
    if not device_token:
        return None
    digest = hashlib.sha256(device_token.encode("utf-8")).hexdigest()
    conn = sqlite3.connect(DB_PATH, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT tournament_id, board FROM tablet_pairings WHERE device_token_hash = ?",
            (digest,),
        ).fetchone()
    except sqlite3.OperationalError as error:
        if "no such table" not in str(error).lower():
            raise
        return None
    finally:
        conn.close()
    return dict(row) if row else None


def get_tablet_pairing_for_request(request):
    cookies = getattr(request, "cookies", {})
    return get_tablet_pairing(cookies.get(BOARD_DEVICE_COOKIE) if cookies else None)


def get_paired_boards(conn, tournament_id=None):
    tournament_id = tournament_id or request_tournament_id.get()
    if not tournament_id:
        return []
    try:
        return [
            row["board"] for row in conn.execute(
                "SELECT board FROM tablet_pairings WHERE tournament_id = ? ORDER BY board",
                (int(tournament_id),),
            ).fetchall()
        ]
    except sqlite3.OperationalError as error:
        if "no such table" not in str(error).lower():
            raise
        return []

def verify_board_token(tournament_id, token):
    if not token or not tournament_id:
        return False
    try:
        tournament_id = int(tournament_id)
    except (TypeError, ValueError):
        return False
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    conn = sqlite3.connect(DB_PATH, timeout=5.0)
    try:
        row = conn.execute(
            "SELECT token_hash FROM tournament_board_tokens WHERE tournament_id = ?",
            (tournament_id,),
        ).fetchone()
    except sqlite3.OperationalError as error:
        if "no such table" not in str(error).lower():
            raise
        return False
    finally:
        conn.close()
    return bool(row and hmac.compare_digest(row[0], digest))

def board_token_tournament_id(token):
    if not token:
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    conn = sqlite3.connect(DB_PATH, timeout=5.0)
    try:
        row = conn.execute(
            "SELECT tournament_id FROM tournament_board_tokens WHERE token_hash = ?",
            (digest,),
        ).fetchone()
    except sqlite3.OperationalError as error:
        if "no such table" not in str(error).lower():
            raise
        return None
    finally:
        conn.close()
    return row[0] if row else None

def get_owned_tournament(request, conn, tournament_id=None):
    """Return the requested tournament only when it belongs to the session user."""
    user = current_user(request, conn)
    if not user:
        return None, None
    requested = tournament_id or user.get("active_tournament_id")
    if requested is None:
        return user, None
    tournament = conn.execute(
        "SELECT * FROM tournaments WHERE id = ? AND owner_id = ?",
        (int(requested), user["id"]),
    ).fetchone()
    return user, dict(tournament) if tournament else None

def tournament_error(message="Log in om een toernooi te beheren."):
    return JSONResponse({"error": message}, status_code=403)

def ensure_user_tournament(conn, user):
    if user and not isinstance(user, dict):
        user = dict(user)
    if not user or not user["can_tournament"] or user["active_tournament_id"]:
        return user
    now = int(time.time())
    cursor = conn.execute(
        """INSERT INTO tournaments
           (owner_id, name, main_name, season, status, created_at, updated_at)
           VALUES (?, ?, ?, ?, 'setup', ?, ?)""",
        (user["id"], f"{user['name']} Toernooi", user["name"], None, now, now),
    )
    tournament_id = cursor.lastrowid
    conn.execute(
        """INSERT INTO settings
           (id, tournament_id, name, num_boards, num_poules, legs_poule,
            legs_r16, legs_r8, legs_qf, legs_sf, legs_final, start_score, status)
           VALUES (?, ?, ?, 0, 8, 3, 3, 5, 5, 7, 7, 501, 'setup')""",
        (tournament_id, tournament_id, f"{user['name']} Toernooi"),
    )
    conn.execute("UPDATE users SET active_tournament_id = ? WHERE id = ?", (tournament_id, user["id"]))
    conn.commit()
    user["active_tournament_id"] = tournament_id
    return user

def init_db():
    conn = sqlite3.connect(DB_PATH, timeout=20.0)
    conn.row_factory = sqlite3.Row
    applied_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone()
    applied_baseline = (
        conn.execute("SELECT 1 FROM schema_migrations WHERE version = 1").fetchone()
        if applied_table else None
    )
    existing_schema = conn.execute(
        """SELECT 1 FROM sqlite_master
           WHERE type = 'table' AND name IN ('settings', 'players', 'matches', 'users')
           LIMIT 1"""
    ).fetchone()
    if not applied_baseline and existing_schema:
        create_database_backup(DB_PATH)

    initialize_migration_table(conn)
    if applied_baseline:
        if has_pending_migrations(conn):
            create_database_backup(DB_PATH)
        conn.close()
        migration_conn = sqlite3.connect(DB_PATH, timeout=20.0)
        try:
            apply_pending_migrations(migration_conn)
        finally:
            migration_conn.close()
        return

    conn.execute("BEGIN IMMEDIATE")
    c = conn.cursor()
    
    c.execute('''CREATE TABLE IF NOT EXISTS settings 
                 (id INTEGER PRIMARY KEY, name TEXT, num_boards INTEGER DEFAULT 0,
                  num_poules INTEGER DEFAULT 8, legs_poule INTEGER DEFAULT 3, 
                  legs_r32 INTEGER DEFAULT 3,
                  legs_r16 INTEGER DEFAULT 3, legs_r8 INTEGER DEFAULT 5, 
                  legs_qf INTEGER DEFAULT 5, legs_sf INTEGER DEFAULT 7, legs_final INTEGER DEFAULT 7,
                  start_score INTEGER DEFAULT 501, status TEXT DEFAULT 'setup',
                  tournament_mode TEXT DEFAULT 'poules_knockout',
                  site_theme TEXT DEFAULT 'professional')''')
    settings_columns = {row["name"] for row in c.execute("PRAGMA table_info(settings)").fetchall()}
    if "legs_r32" not in settings_columns:
        c.execute("ALTER TABLE settings ADD COLUMN legs_r32 INTEGER DEFAULT 3")
    if "site_theme" not in settings_columns:
        c.execute("ALTER TABLE settings ADD COLUMN site_theme TEXT DEFAULT 'professional'")
    c.execute("UPDATE settings SET legs_final = 7 WHERE legs_final IS NULL OR legs_final > 7")
    if not c.execute("SELECT * FROM settings WHERE id=1").fetchone():
        c.execute("INSERT INTO settings (id, name, num_boards, num_poules, status, legs_r16, legs_r8, legs_qf, legs_sf, legs_final) VALUES (1, 'Devil Darts Lopik', 0, 8, 'setup', 3, 5, 5, 7, 7)")
    
    c.execute('''CREATE TABLE IF NOT EXISTS players 
                 (id INTEGER PRIMARY KEY, name TEXT UNIQUE, poule TEXT, seed INTEGER NULL,
                  total_180s INTEGER DEFAULT 0, highest_finish INTEGER DEFAULT 0)''')
    c.execute('''CREATE TABLE IF NOT EXISTS player_directory
                 (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL,
                  updated_at INTEGER NOT NULL)''')
    
    c.execute('''CREATE TABLE IF NOT EXISTS matches 
                 (id INTEGER PRIMARY KEY, stage TEXT, poule TEXT, board INTEGER, 
                  p1_name TEXT, p2_name TEXT, p1_score INTEGER DEFAULT 501, p2_score INTEGER DEFAULT 501, 
                  p1_legs INTEGER DEFAULT 0, p2_legs INTEGER DEFAULT 0, 
                  best_of INTEGER DEFAULT 3, current_turn INTEGER DEFAULT 1,
                  match_started INTEGER DEFAULT 0, bull_winner INTEGER NULL,
                  leg_starter INTEGER NULL,
                  pending_checkout_player INTEGER NULL,
                  pending_checkout_throw_id INTEGER NULL,
                  status TEXT DEFAULT 'queued', winner TEXT,
                  next_match_id INTEGER NULL, loser_next_match_id INTEGER NULL,
                  round_num INTEGER DEFAULT 1, bracket_type TEXT NULL,
                  p1_avg REAL DEFAULT 0.0, p2_avg REAL DEFAULT 0.0,
                  p1_180s INTEGER DEFAULT 0, p2_180s INTEGER DEFAULT 0,
                  p1_hf INTEGER DEFAULT 0, p2_hf INTEGER DEFAULT 0,
                  is_manual INTEGER DEFAULT 0, queue_order INTEGER DEFAULT 0,
                  planned_board INTEGER NULL, writer_name TEXT NULL,
                  writer_manual INTEGER DEFAULT 0)''')
                  
    c.execute('''CREATE TABLE IF NOT EXISTS throws 
                 (id INTEGER PRIMARY KEY, match_id INTEGER, board INTEGER, player_num INTEGER, 
                  score INTEGER, old_p1_score INTEGER, old_p2_score INTEGER, 
                  old_p1_legs INTEGER, old_p2_legs INTEGER, old_turn INTEGER,
                  old_leg_starter INTEGER, old_status TEXT, old_winner TEXT,
                  darts_used INTEGER DEFAULT 3)''')
    poule_format_columns = {row["name"]: row for row in c.execute("PRAGMA table_info(poule_formats)").fetchall()}
    if poule_format_columns and "tournament_id" not in poule_format_columns:
        c.execute("ALTER TABLE poule_formats ADD COLUMN tournament_id INTEGER")
        c.execute("UPDATE poule_formats SET tournament_id = 1 WHERE tournament_id IS NULL")
        c.execute("DROP TABLE IF EXISTS _poule_formats_migration")
        c.execute('''CREATE TABLE _poule_formats_migration
                     (tournament_id INTEGER NOT NULL,
                      poule TEXT NOT NULL,
                      best_of INTEGER NOT NULL,
                      PRIMARY KEY (tournament_id, poule))''')
        c.execute('''INSERT INTO _poule_formats_migration (tournament_id, poule, best_of)
                     SELECT tournament_id, poule, best_of FROM poule_formats''')
        c.execute("DROP TABLE poule_formats")
        c.execute("ALTER TABLE _poule_formats_migration RENAME TO poule_formats")
    elif not poule_format_columns:
        c.execute('''CREATE TABLE poule_formats
                     (tournament_id INTEGER NOT NULL,
                      poule TEXT NOT NULL,
                      best_of INTEGER NOT NULL,
                      PRIMARY KEY (tournament_id, poule))''')

    c.execute('''CREATE TABLE IF NOT EXISTS users
                 (id INTEGER PRIMARY KEY, name TEXT NOT NULL, username TEXT UNIQUE NOT NULL,
                  password_salt TEXT NOT NULL, password_hash TEXT NOT NULL,
                  can_settings INTEGER DEFAULT 0, can_tournament INTEGER DEFAULT 0,
                  can_manage_users INTEGER DEFAULT 0, is_active INTEGER DEFAULT 1,
                  created_at INTEGER NOT NULL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS auth_sessions
                 (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
                  expires_at INTEGER NOT NULL,
                  FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE)''')
    admin = c.execute(
        "SELECT id FROM users WHERE can_tournament = 1 ORDER BY id LIMIT 1"
    ).fetchone()
    if not admin:
        bootstrap_username = os.environ.get("DARTAPP_BOOTSTRAP_ADMIN_USERNAME", "").strip().lower()
        bootstrap_password = os.environ.get("DARTAPP_BOOTSTRAP_ADMIN_PASSWORD", "")
        bootstrap_name = os.environ.get("DARTAPP_BOOTSTRAP_ADMIN_NAME", "").strip()
        if not bootstrap_username or len(bootstrap_password) < 12 or not bootstrap_name:
            conn.close()
            raise RuntimeError(
                "Configure DARTAPP_BOOTSTRAP_ADMIN_NAME, "
                "DARTAPP_BOOTSTRAP_ADMIN_USERNAME, and a 12+ character "
                "DARTAPP_BOOTSTRAP_ADMIN_PASSWORD before initializing an empty database."
            )
        salt, password_hash = hash_password(bootstrap_password)
        c.execute(
            """INSERT INTO users
               (name, username, password_salt, password_hash, can_settings,
                can_tournament, can_manage_users, created_at)
               VALUES (?, ?, ?, ?, 1, 1, 1, ?)""",
            (bootstrap_name[:120], bootstrap_username[:80], salt, password_hash, int(time.time())),
        )
        admin = c.execute(
            "SELECT id FROM users WHERE username = ?", (bootstrap_username[:80],)
        ).fetchone()

    # Tournament ownership is deliberately additive.  The original tables and
    # ids remain intact so existing installations and links keep working.
    c.execute("""CREATE TABLE IF NOT EXISTS tournaments (
        id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL, name TEXT NOT NULL,
        main_name TEXT, season TEXT,
        status TEXT DEFAULT 'setup', created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL, FOREIGN KEY(owner_id) REFERENCES users(id)
    )""")
    for column_definition in ("main_name TEXT", "season TEXT"):
        try:
            c.execute(f"ALTER TABLE tournaments ADD COLUMN {column_definition}")
        except sqlite3.OperationalError as error:
            if "duplicate column name" not in str(error).lower():
                raise
    try:
        c.execute("ALTER TABLE settings ADD COLUMN tournament_mode TEXT DEFAULT 'poules_knockout'")
    except sqlite3.OperationalError as error:
        if "duplicate column name" not in str(error).lower():
            raise
    for column_definition in (
        "qualified_per_poule INTEGER DEFAULT NULL",
        "qualified_by_poule TEXT DEFAULT NULL",
        "send_losers_to_bracket INTEGER DEFAULT 1",
    ):
        try:
            c.execute(f"ALTER TABLE settings ADD COLUMN {column_definition}")
        except sqlite3.OperationalError as error:
            if "duplicate column name" not in str(error).lower():
                raise
    admin_id = admin["id"]
    default_tournament = c.execute("SELECT id FROM tournaments ORDER BY id LIMIT 1").fetchone()
    if not default_tournament:
        now = int(time.time())
        c.execute(
            "INSERT INTO tournaments (owner_id, name, status, created_at, updated_at) VALUES (?, ?, 'setup', ?, ?)",
            (admin_id, "Devil Darts Lopik", now, now),
        )
        default_tournament = c.execute("SELECT id FROM tournaments ORDER BY id LIMIT 1").fetchone()
    default_id = default_tournament["id"]
    try:
        c.execute("ALTER TABLE users ADD COLUMN active_tournament_id INTEGER")
    except sqlite3.OperationalError as error:
        if "duplicate column name" not in str(error).lower():
            raise
    for table in ("settings", "players", "matches", "throws"):
        try:
            c.execute(f"ALTER TABLE {table} ADD COLUMN tournament_id INTEGER")
        except sqlite3.OperationalError as error:
            if "duplicate column name" not in str(error).lower():
                raise
        c.execute(f"UPDATE {table} SET tournament_id = ? WHERE tournament_id IS NULL", (default_id,))
    player_schema = c.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'players'"
    ).fetchone()
    if player_schema and "name TEXT UNIQUE" in (player_schema["sql"] or ""):
        c.execute("ALTER TABLE players RENAME TO players_legacy")
        c.execute("""CREATE TABLE players
                     (id INTEGER PRIMARY KEY, name TEXT, poule TEXT, seed INTEGER NULL,
                      total_180s INTEGER DEFAULT 0, highest_finish INTEGER DEFAULT 0,
                      tournament_id INTEGER)""")
        c.execute("""INSERT INTO players
                     (id, name, poule, seed, total_180s, highest_finish, tournament_id)
                     SELECT id, name, poule, NULL, total_180s, highest_finish, tournament_id
                     FROM players_legacy""")
        c.execute("DROP TABLE players_legacy")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_players_tournament_name ON players (tournament_id, name)")
    try:
        c.execute("ALTER TABLE players ADD COLUMN seed INTEGER NULL")
    except sqlite3.OperationalError as error:
        if "duplicate column name" not in str(error).lower():
            raise
    c.execute(
        "UPDATE users SET active_tournament_id = ? "
        "WHERE id = ? AND active_tournament_id IS NULL",
        (default_id, admin_id),
    )
    now = int(time.time())
    c.execute(
        """INSERT OR IGNORE INTO player_directory (name, created_at, updated_at)
           SELECT name, ?, ? FROM players WHERE name IS NOT NULL""",
        (now, now),
    )
                  
    for column_definition in (
        "old_leg_starter INTEGER NULL",
        "darts_used INTEGER DEFAULT 3",
    ):
        try:
            c.execute(f"ALTER TABLE throws ADD COLUMN {column_definition}")
        except sqlite3.OperationalError as error:
            if "duplicate column name" not in str(error).lower():
                raise

    for column_definition in (
        "match_started INTEGER DEFAULT 0",
        "bull_winner INTEGER NULL",
        "leg_starter INTEGER NULL",
        "pending_checkout_player INTEGER NULL",
        "pending_checkout_throw_id INTEGER NULL",
        "p1_avg REAL DEFAULT 0.0",
        "p2_avg REAL DEFAULT 0.0",
        "p1_180s INTEGER DEFAULT 0",
        "p2_180s INTEGER DEFAULT 0",
        "p1_hf INTEGER DEFAULT 0",
        "p2_hf INTEGER DEFAULT 0",
        "is_manual INTEGER DEFAULT 0",
        "queue_order INTEGER DEFAULT 0",
        "planned_board INTEGER NULL",
        "writer_name TEXT NULL",
        "writer_manual INTEGER DEFAULT 0",
        "loser_next_match_id INTEGER NULL",
    ):
        try:
            c.execute(f"ALTER TABLE matches ADD COLUMN {column_definition}")
        except sqlite3.OperationalError as error:
            if "duplicate column name" not in str(error).lower():
                raise

    c.execute(
        "UPDATE matches SET current_turn = 0 WHERE status = 'active' AND COALESCE(match_started, 0) = 0"
    )
    c.execute("CREATE INDEX IF NOT EXISTS idx_matches_tournament_status ON matches (tournament_id, status)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_matches_tournament_board ON matches (tournament_id, board, status)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_matches_tournament_poule ON matches (tournament_id, stage, poule, queue_order)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_throws_tournament_match ON throws (tournament_id, match_id)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_throws_match_id ON throws (match_id, id DESC)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_players_tournament_poule ON players (tournament_id, poule)")

    c.execute(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (1, ?)",
        (int(time.time()),),
    )
    conn.commit()
    conn.close()
    migration_conn = sqlite3.connect(DB_PATH, timeout=20.0)
    try:
        apply_pending_migrations(migration_conn)
    finally:
        migration_conn.close()

