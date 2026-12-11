"""Versioned migrations added after the initial legacy-schema migration."""

import time


def _create_tournament_security_and_audit_tables(conn):
    conn.execute(
        """CREATE TABLE tournament_board_tokens (
               tournament_id INTEGER PRIMARY KEY,
               token_hash TEXT NOT NULL,
               created_at INTEGER NOT NULL,
               FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
           )"""
    )
    conn.execute(
        """CREATE TABLE tournament_audit_log (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               tournament_id INTEGER NOT NULL,
               actor_user_id INTEGER,
               action TEXT NOT NULL,
               entity_type TEXT NOT NULL,
               entity_id TEXT,
               before_json TEXT,
               after_json TEXT,
               created_at INTEGER NOT NULL
           )"""
    )
    conn.execute(
        "CREATE INDEX idx_tournament_audit_log_created "
        "ON tournament_audit_log (tournament_id, created_at DESC, id DESC)"
    )


def _backfill_unambiguous_match_tournament_ids(conn):
    conn.execute(
        """WITH candidates AS (
               SELECT m.id, MIN(p1.tournament_id) AS tournament_id
               FROM matches m
               JOIN players p1 ON p1.name = m.p1_name
               JOIN players p2 ON p2.name = m.p2_name
                            AND p2.tournament_id = p1.tournament_id
               WHERE m.tournament_id IS NULL
                 AND p1.tournament_id IS NOT NULL
               GROUP BY m.id
               HAVING COUNT(DISTINCT p1.tournament_id) = 1
           )
           UPDATE matches
           SET tournament_id = (
               SELECT candidates.tournament_id
               FROM candidates
               WHERE candidates.id = matches.id
           )
           WHERE id IN (SELECT id FROM candidates)"""
    )
    conn.execute(
        """UPDATE throws
           SET tournament_id = (
               SELECT matches.tournament_id
               FROM matches
               WHERE matches.id = throws.match_id
           )
           WHERE tournament_id IS NULL
             AND EXISTS (
                 SELECT 1
                 FROM matches
                 WHERE matches.id = throws.match_id
                   AND matches.tournament_id IS NOT NULL
             )"""
    )


def _create_tablet_pairing_tables(conn):
    conn.execute(
        """CREATE TABLE tablet_pairing_claims (
               claim_hash TEXT PRIMARY KEY,
               device_token_hash TEXT NOT NULL,
               created_at INTEGER NOT NULL,
               expires_at INTEGER NOT NULL,
               claimed_at INTEGER,
               tournament_id INTEGER,
               board INTEGER
           )"""
    )
    conn.execute(
        """CREATE TABLE tablet_pairings (
               device_token_hash TEXT PRIMARY KEY,
               tournament_id INTEGER NOT NULL,
               board INTEGER NOT NULL CHECK(board > 0),
               paired_at INTEGER NOT NULL,
               UNIQUE(tournament_id, board),
               FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
           )"""
    )
    conn.execute(
        "CREATE INDEX idx_tablet_pairings_tournament "
        "ON tablet_pairings (tournament_id, board)"
    )
    conn.execute(
        "CREATE INDEX idx_tablet_pairing_claims_expiry "
        "ON tablet_pairing_claims (expires_at)"
    )


MIGRATIONS = (
    (2, _create_tournament_security_and_audit_tables),
    (3, _backfill_unambiguous_match_tournament_ids),
    (4, _create_tablet_pairing_tables),
)


def initialize_migration_table(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS schema_migrations (
               version INTEGER PRIMARY KEY,
               applied_at INTEGER NOT NULL
           )"""
    )
    conn.commit()

def has_pending_migrations(conn):
    applied_versions = {
        row[0] for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
    }
    return any(version not in applied_versions for version, _ in MIGRATIONS)


def apply_pending_migrations(conn):
    initialize_migration_table(conn)
    applied_versions = {
        row[0] for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
    }

    for version, migration in MIGRATIONS:
        if version in applied_versions:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            migration(conn)
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, int(time.time())),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
