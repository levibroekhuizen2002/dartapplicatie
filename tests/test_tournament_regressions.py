import asyncio
import hashlib
import json
import os
import sqlite3
import socket
import tempfile
import threading
import time
import unittest
from html.parser import HTMLParser
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request as URLRequest
from urllib.request import urlopen

import uvicorn

_test_db = tempfile.NamedTemporaryFile(prefix="dartapp-tests-", suffix=".db", delete=False)
_test_db_path = _test_db.name
_test_db.close()
_previous_db_path = os.environ.get("DARTAPP_DB_PATH")
_bootstrap_environment = {
    name: os.environ.get(name)
    for name in (
        "DARTAPP_BOOTSTRAP_ADMIN_NAME",
        "DARTAPP_BOOTSTRAP_ADMIN_USERNAME",
        "DARTAPP_BOOTSTRAP_ADMIN_PASSWORD",
        "DARTAPP_COOKIE_SECURE",
    )
}
os.environ["DARTAPP_DB_PATH"] = _test_db_path
os.environ["DARTAPP_BOOTSTRAP_ADMIN_NAME"] = "Test Administrator"
os.environ["DARTAPP_BOOTSTRAP_ADMIN_USERNAME"] = "test-admin"
os.environ["DARTAPP_BOOTSTRAP_ADMIN_PASSWORD"] = "test-only-password-456"
os.environ["DARTAPP_COOKIE_SECURE"] = "false"

from dartapp import server as app
from dartapp.controllers import accounts as account_routes
from dartapp.controllers import matches as match_routes
from dartapp.controllers import tournaments as tournament_routes
from dartapp.application import app as http_app
from dartapp.models import backups as database_backups
from dartapp.models import migrations as database_migrations


class TournamentRegressionTests(unittest.TestCase):
    def test_hall_of_fame_stays_inside_vue_app_root(self):
        class AppRootParser(HTMLParser):
            void_tags = {
                "area", "base", "br", "col", "embed", "hr", "img", "input",
                "link", "meta", "param", "source", "track", "wbr",
            }

            def __init__(self):
                super().__init__()
                self.stack = []
                self.hall_of_fame_inside_app = False

            def handle_starttag(self, tag, attrs):
                attributes = dict(attrs)
                if attributes.get("id") == "hof-by-avg":
                    self.hall_of_fame_inside_app = any(
                        parent_tag == "div" and parent_id == "app"
                        for parent_tag, parent_id in self.stack
                    )
                if tag not in self.void_tags:
                    self.stack.append((tag, attributes.get("id")))

            def handle_endtag(self, tag):
                for index in range(len(self.stack) - 1, -1, -1):
                    if self.stack[index][0] == tag:
                        del self.stack[index:]
                        break

        parser = AppRootParser()
        parser.feed(app.HTML_TEMPLATE)
        self.assertTrue(parser.hall_of_fame_inside_app)

    def test_poule_qualification_helper_is_exposed_to_vue(self):
        app_script_path = os.path.join(app.STATIC_DIR, "js", "app.js")
        with open(app_script_path, encoding="utf-8") as app_script_file:
            app_script = app_script_file.read()
        self.assertIn("const getPouleQualifiedCount =", app_script)
        self.assertRegex(
            app_script,
            r"return \{[^\n]*\bgetPouleQualifiedCount\b",
        )

    def test_settings_save_handler_is_exposed_to_vue(self):
        app_script_path = os.path.join(app.STATIC_DIR, "js", "app.js")
        with open(app_script_path, encoding="utf-8") as app_script_file:
            app_script = app_script_file.read()
        self.assertRegex(app_script, r"return \{[^\n]*\bsaveSettings\b")

    def test_tablet_reconnect_refreshes_state_and_blocks_offline_scoring(self):
        app_script_path = os.path.join(app.STATIC_DIR, "js", "app.js")
        with open(app_script_path, encoding="utf-8") as app_script_file:
            app_script = app_script_file.read()
        self.assertIn("connectionStatus.value = 'offline'", app_script)
        self.assertIn("connectionStatus.value = 'syncing';\n                            loadState();", app_script)
        self.assertIn("ws.send('PING')", app_script)
        self.assertIn("window.setInterval(() => loadState(), 5000)", app_script)
        self.assertIn(
            "const canOperate = computed(() => connectionStatus.value === 'live' || connectionStatus.value === 'polling')",
            app_script,
        )
        self.assertIn(":disabled=\"!canOperate\"", app.HTML_TEMPLATE)

    def test_active_tablet_match_locks_navigation_and_pairing_controls(self):
        app_script_path = os.path.join(app.STATIC_DIR, "js", "app.js")
        with open(app_script_path, encoding="utf-8") as app_script_file:
            app_script = app_script_file.read()
        self.assertIn("const hasActiveBoardMatch = () => Boolean(", app_script)
        self.assertIn("if (nextTab !== 'tablet' && hasActiveBoardMatch())", app_script)
        self.assertIn(
            "(!navigation || !navigation.app || navigation.tab !== 'tablet')",
            app_script,
        )
        self.assertIn(
            'pairedDeviceAccess && !(isLockedBoard && matchOnBoard && matchOnBoard.status === \'active\')',
            app.HTML_TEMPLATE,
        )
        self.assertIn(
            '!pairedDeviceAccess && !(isLockedBoard && matchOnBoard && matchOnBoard.status === \'active\')',
            app.HTML_TEMPLATE,
        )

    def test_tablet_keypad_exposes_backspace_and_removes_clear_button(self):
        app_script_path = os.path.join(app.STATIC_DIR, "js", "app.js")
        with open(app_script_path, encoding="utf-8") as app_script_file:
            app_script = app_script_file.read()
        self.assertRegex(app_script, r"return \{[^\n]*\bbackspaceInput\b")
        self.assertIn('@click="backspaceInput"', app.HTML_TEMPLATE)
        self.assertNotIn('@click="clearInput"', app.HTML_TEMPLATE)
        self.assertIn('aria-label="Laatste cijfer verwijderen"', app.HTML_TEMPLATE)
        self.assertIn('class="tablet-submit', app.HTML_TEMPLATE)

    def test_websocket_answers_client_heartbeat(self):
        from starlette.websockets import WebSocketDisconnect

        class HeartbeatSocket:
            query_params = {"tournament_id": "1"}
            cookies = {}

            def __init__(self):
                self.messages = []
                self.ping_received = False

            async def accept(self):
                return None

            async def receive_text(self):
                if not self.ping_received:
                    self.ping_received = True
                    return "PING"
                raise WebSocketDisconnect()

            async def send_text(self, message):
                self.messages.append(message)

        websocket = HeartbeatSocket()
        asyncio.run(match_routes.websocket_endpoint(websocket))
        self.assertEqual(websocket.messages, ['{"type": "PONG"}'])

    def test_typed_new_player_replaces_directory_selection(self):
        app_script_path = os.path.join(app.STATIC_DIR, "js", "app.js")
        with open(app_script_path, encoding="utf-8") as app_script_file:
            app_script = app_script_file.read()
        self.assertIn(
            "newPlayer.value.trim() || selectedDirectoryPlayer.value.trim()",
            app_script,
        )
        self.assertIn('@input="selectedDirectoryPlayer = \'\'"', app.HTML_TEMPLATE)

    def test_player_entry_row_has_non_collapsing_desktop_columns(self):
        stylesheet_path = os.path.join(app.STATIC_DIR, "css", "app.css")
        with open(stylesheet_path, encoding="utf-8") as stylesheet_file:
            stylesheet = stylesheet_file.read()
        self.assertIn(
            "grid-template-columns: minmax(0, 42%) minmax(0, 1fr) auto;",
            stylesheet,
        )

    def test_frontend_assets_use_content_versioned_urls(self):
        for asset_path, attribute in (
            ("css/app.css", "href"),
            ("js/app.js", "src"),
        ):
            asset = os.path.join(app.STATIC_DIR, *asset_path.split("/"))
            with open(asset, "rb") as asset_file:
                digest = hashlib.sha256(asset_file.read()).hexdigest()[:12]
            self.assertIn(
                f'{attribute}="/static/{asset_path}?v={digest}"',
                app.HTML_TEMPLATE,
            )

    @classmethod
    def tearDownClass(cls):
        if _previous_db_path is None:
            os.environ.pop("DARTAPP_DB_PATH", None)
        else:
            os.environ["DARTAPP_DB_PATH"] = _previous_db_path
        for name, value in _bootstrap_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(_test_db_path + suffix)
            except FileNotFoundError:
                pass

    def setUp(self):
        self.connections = []
        self.tournament_token = app.request_tournament_id.set(1)
        conn = self.get_db()
        conn.execute("DELETE FROM throws")
        conn.execute("DELETE FROM matches")
        conn.execute("DELETE FROM players")
        conn.execute("DELETE FROM tournament_audit_log WHERE tournament_id = 1")
        conn.execute("DELETE FROM tournament_board_tokens WHERE tournament_id = 1")
        conn.execute("DELETE FROM tablet_pairings WHERE tournament_id = 1")
        conn.execute("DELETE FROM tablet_pairing_claims")
        conn.execute("DELETE FROM poule_formats WHERE tournament_id = 1")
        conn.execute(
            "UPDATE settings SET status = 'setup', num_boards = 3, start_score = 501, "
            "site_theme = 'professional' "
            "WHERE id = 1"
        )
        for board in (1, 2, 3):
            conn.execute(
                """INSERT INTO tablet_pairings
                   (device_token_hash, tournament_id, board, paired_at)
                   VALUES (?, 1, ?, ?)""",
                (
                    hashlib.sha256(f"paired-test-device-{board}".encode()).hexdigest(),
                    board,
                    int(time.time()),
                ),
            )
        conn.commit()
        self.close_db(conn)

    def test_database_migrations_use_configured_bootstrap_account(self):
        conn = self.get_db()
        versions = [
            row["version"] for row in conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
        administrator = conn.execute(
            "SELECT username FROM users WHERE can_tournament = 1 ORDER BY id LIMIT 1"
        ).fetchone()
        self.assertEqual(versions, [1, 2, 3, 4])
        self.assertEqual(administrator["username"], "test-admin")
        self.close_db(conn)

    def test_tenant_backfill_only_assigns_matches_with_one_shared_player_tenant(self):
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """CREATE TABLE players (name TEXT, tournament_id INTEGER);
               CREATE TABLE matches (
                   id INTEGER PRIMARY KEY, p1_name TEXT, p2_name TEXT,
                   tournament_id INTEGER
               );
               CREATE TABLE throws (
                   id INTEGER PRIMARY KEY, match_id INTEGER, tournament_id INTEGER
               );
               INSERT INTO players VALUES
                   ('Alpha', 2), ('Beta', 2),
                   ('Gamma', 3), ('Delta', 3),
                   ('Gamma', 4), ('Delta', 4),
                   ('Epsilon', 5);
               INSERT INTO matches VALUES
                   (1, 'Alpha', 'Beta', NULL),
                   (2, 'Gamma', 'Delta', NULL),
                   (3, 'Epsilon', 'Missing', NULL);
               INSERT INTO throws VALUES
                   (1, 1, NULL), (2, 2, NULL), (3, 3, NULL);"""
        )

        database_migrations._backfill_unambiguous_match_tournament_ids(conn)

        self.assertEqual(
            conn.execute("SELECT id, tournament_id FROM matches ORDER BY id").fetchall(),
            [(1, 2), (2, None), (3, None)],
        )
        self.assertEqual(
            conn.execute("SELECT id, tournament_id FROM throws ORDER BY id").fetchall(),
            [(1, 2), (2, None), (3, None)],
        )
        conn.close()

    def test_legacy_schema_upgrade_creates_a_pre_migration_backup(self):
        with tempfile.TemporaryDirectory(prefix="dartapp-migration-test-") as directory:
            legacy_path = os.path.join(directory, "legacy.sqlite3")
            legacy = sqlite3.connect(legacy_path)
            try:
                legacy.execute(
                    """CREATE TABLE settings (
                           id INTEGER PRIMARY KEY, name TEXT, num_boards INTEGER,
                           num_poules INTEGER, legs_poule INTEGER, legs_r32 INTEGER,
                           legs_r16 INTEGER, legs_r8 INTEGER, legs_qf INTEGER,
                           legs_sf INTEGER, legs_final INTEGER, start_score INTEGER,
                           status TEXT, tournament_mode TEXT, site_theme TEXT
                       )"""
                )
                legacy.execute(
                    "INSERT INTO settings (id, name, legs_final, status) "
                    "VALUES (1, 'Legacy', 7, 'setup')"
                )
            finally:
                legacy.close()

            backup_directory = os.path.join(directory, "backups")
            with (
                patch.object(app._database, "DB_PATH", legacy_path),
                patch.dict(os.environ, {"DARTAPP_BACKUP_DIR": backup_directory}),
            ):
                app.init_db()

            backup_names = os.listdir(backup_directory)
            self.assertEqual(len(backup_names), 1)
            backup_path = os.path.join(backup_directory, backup_names[0])
            backup = sqlite3.connect(backup_path)
            try:
                tables = {
                    row[0] for row in backup.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
            finally:
                backup.close()
            self.assertEqual(tables, {"settings"})
            migrated = sqlite3.connect(legacy_path)
            try:
                versions = migrated.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                ).fetchall()
            finally:
                migrated.close()
            self.assertEqual([row[0] for row in versions], [1, 2, 3, 4])

    def test_database_backup_contains_a_consistent_snapshot(self):
        with tempfile.TemporaryDirectory(prefix="dartapp-backup-test-") as directory:
            source_path = os.path.join(directory, "source.sqlite3")
            source = sqlite3.connect(source_path)
            try:
                source.execute("CREATE TABLE sample (value TEXT NOT NULL)")
                source.execute("INSERT INTO sample (value) VALUES ('before')")
                source.commit()
            finally:
                source.close()
            resolved_source_path = os.path.join(directory, "shared", "source.sqlite3")
            os.makedirs(os.path.dirname(resolved_source_path))
            with patch.object(
                database_backups.os.path, "realpath", return_value=resolved_source_path
            ):
                backup_path = database_backups.create_database_backup(source_path)
            backup = sqlite3.connect(backup_path)
            try:
                value = backup.execute("SELECT value FROM sample").fetchone()[0]
            finally:
                backup.close()
            self.assertEqual(value, "before")
            self.assertTrue(backup_path.startswith(resolved_source_path + ".backups"))

    def test_manager_cannot_mutate_an_unselected_tournament(self):
        conn = self.get_db()
        admin_id = conn.execute(
                "SELECT id FROM users WHERE username = 'test-admin'"
        ).fetchone()["id"]
        session_token = app.create_session(conn, admin_id)
        conn.commit()
        self.close_db(conn)

        class Request:
                cookies = {"darts_session": session_token}

        scope_token = app.request_tournament_id.set(2)
        try:
                self.assertIsNone(app.require_permission(Request(), "can_tournament"))
        finally:
                app.request_tournament_id.reset(scope_token)

    def test_board_token_is_tournament_scoped_and_action_limited(self):
        self.add_players([("Board One", "A"), ("Board Two", "A")])
        conn = self.get_db()
        conn.execute(
                """INSERT INTO matches
                   (stage, poule, board, p1_name, p2_name, p1_score, p2_score,
                    status, match_started, current_turn)
                   VALUES ('Poule', 'A', 1, 'Board One', 'Board Two', 501, 501,
                           'active', 1, 1)"""
        )
        match_id = conn.execute(
                "SELECT id FROM matches WHERE p1_name = 'Board One'"
        ).fetchone()["id"]
        board_token = "test-board-token-for-one-tournament"
        conn.execute(
                """INSERT INTO tournament_board_tokens
                   (tournament_id, token_hash, created_at) VALUES (1, ?, ?)""",
                (hashlib.sha256(board_token.encode()).hexdigest(), int(time.time())),
        )
        conn.commit()
        self.close_db(conn)

        class Request:
                def __init__(self, payload, token=None, tournament_id=1):
                    self.payload = payload
                    self.cookies = {app.BOARD_TOKEN_COOKIE: token} if token else {}
                    self.query_params = {"tournament_id": str(tournament_id)}

                async def json(self):
                    return self.payload

        denied = asyncio.run(match_routes.process_action(Request({
                "action": "SCORE", "match_id": match_id, "player": 1, "score": 100,
                "tournament_id": 1,
        })))
        self.assertEqual(denied.status_code, 403)

        with patch.object(app.manager, "schedule_broadcast", new=lambda: None):
                accepted = asyncio.run(match_routes.process_action(Request({
                    "action": "SCORE", "match_id": match_id, "player": 1, "score": 100,
                    "tournament_id": 1,
                }, board_token)))
        self.assertEqual(accepted, {"status": "ok", "action": "SCORE"})

        limited = asyncio.run(match_routes.process_action(Request({
                "action": "SET_WRITER", "match_id": match_id, "writer_name": "Board One",
                "tournament_id": 1,
        }, board_token)))
        self.assertEqual(limited.status_code, 403)

        foreign = asyncio.run(match_routes.process_action(Request({
                "action": "SCORE", "match_id": match_id, "player": 2, "score": 60,
                "tournament_id": 2,
        }, board_token, tournament_id=2)))
        self.assertEqual(foreign.status_code, 403)

        conn = self.get_db()
        saved = conn.execute(
                "SELECT p1_score FROM matches WHERE id = ?", (match_id,)
        ).fetchone()["p1_score"]
        self.assertEqual(saved, 401)
        self.close_db(conn)

    def test_tablet_rejects_misclicks_and_protects_the_next_board_match(self):
        self.add_players([
            ("Tablet One", "A"),
            ("Tablet Two", "A"),
            ("Tablet Three", "A"),
            ("Tablet Four", "A"),
        ])
        board_token = "test-tablet-token-for-misclick-regression"
        conn = self.get_db()
        conn.execute("UPDATE settings SET num_boards = 2 WHERE id = 1")
        conn.execute(
            """INSERT INTO tournament_board_tokens
               (tournament_id, token_hash, created_at) VALUES (1, ?, ?)""",
            (hashlib.sha256(board_token.encode()).hexdigest(), int(time.time())),
        )
        conn.execute(
            """INSERT INTO matches
               (stage, poule, board, planned_board, queue_order, p1_name, p2_name,
                p1_score, p2_score, best_of, status)
               VALUES ('Poule', 'A', 1, 1, 1, 'Tablet One', 'Tablet Two',
                       501, 501, 3, 'active')"""
        )
        first_match_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            """INSERT INTO matches
               (stage, poule, planned_board, queue_order, p1_name, p2_name,
                p1_score, p2_score, best_of, status)
               VALUES ('Poule', 'A', 1, 2, 'Tablet Three', 'Tablet Four',
                       501, 501, 3, 'queued')"""
        )
        second_match_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()
        self.close_db(conn)

        class Request:
            query_params = {"tournament_id": "1"}

            def __init__(self, payload, board_token=board_token):
                self.payload = payload
                self.cookies = {app.BOARD_TOKEN_COOKIE: board_token}

            async def json(self):
                return self.payload

        async def no_op():
            return None

        async def run_misclick_scenario():
            async def action(payload, expected_status=200):
                result = await match_routes.process_action(Request(payload))
                if expected_status != 200:
                    self.assertEqual(
                        result.status_code,
                        expected_status,
                        f"Unexpected response for {payload}: {result.body.decode()}",
                    )
                elif hasattr(result, "status_code"):
                    self.assertEqual(
                        result.status_code,
                        expected_status,
                        f"Unexpected response for {payload}: {result.body.decode()}",
                    )
                return result

            await action({
                "action": "SCORE", "match_id": first_match_id, "player": 1,
                "score": 181, "tournament_id": 1,
            }, 400)
            await action({
                "action": "START_MATCH", "match_id": 9999, "tournament_id": 1,
            }, 404)
            await action({
                "action": "START_MATCH", "match_id": first_match_id, "tournament_id": 1,
            })
            await action({
                "action": "START_MATCH", "match_id": first_match_id, "tournament_id": 1,
            }, 409)
            await action({
                "action": "SET_BULL_WINNER", "match_id": first_match_id,
                "player": 1, "tournament_id": 1,
            })
            await action({
                "action": "SET_BULL_WINNER", "match_id": first_match_id,
                "player": 1, "tournament_id": 1,
            }, 409)
            await action({
                "action": "CONFIRM_CHECKOUT", "match_id": first_match_id,
                "darts_used": 3, "tournament_id": 1,
            }, 409)
            await action({
                "action": "SWITCH_TURN", "match_id": first_match_id,
                "tournament_id": 1,
            })
            await action({
                "action": "SCORE", "match_id": first_match_id, "player": 1,
                "score": 60, "tournament_id": 1,
            }, 409)
            await action({
                "action": "SWITCH_TURN", "match_id": first_match_id,
                "tournament_id": 1,
            })
            await action({
                "action": "SCORE", "match_id": first_match_id, "player": 1,
                "score": 180, "tournament_id": 1,
            })
            await action({"action": "UNDO", "board": 1, "tournament_id": 1})

            conn = self.get_db()
            restored = conn.execute(
                "SELECT p1_score, p2_score, current_turn FROM matches WHERE id = ?",
                (first_match_id,),
            ).fetchone()
            self.assertEqual(tuple(restored), (501, 501, 1))
            self.close_db(conn)
            await action({"action": "UNDO", "board": 2, "tournament_id": 1}, 409)
            await action({
                "action": "SET_WRITER", "match_id": first_match_id,
                "writer_name": "Tablet Three", "tournament_id": 1,
            }, 403)

            for _ in range(2):
                conn = self.get_db()
                match = conn.execute(
                    "SELECT best_of, leg_starter, status FROM matches WHERE id = ?",
                    (first_match_id,),
                ).fetchone()
                self.close_db(conn)
                self.assertEqual(match["status"], "active")
                winner = 1
                loser = 2
                if match["leg_starter"] != winner:
                    await action({
                        "action": "SWITCH_TURN", "match_id": first_match_id,
                        "tournament_id": 1,
                    })
                for score in (180, 180, 141):
                    await action({
                        "action": "SCORE", "match_id": first_match_id,
                        "player": winner, "score": score, "tournament_id": 1,
                    })
                    if score != 141:
                        await action({
                            "action": "SCORE", "match_id": first_match_id,
                            "player": loser, "score": 0, "tournament_id": 1,
                        })
                await action({
                    "action": "CONFIRM_CHECKOUT", "match_id": first_match_id,
                    "darts_used": 3, "tournament_id": 1,
                })

            await action({
                "action": "NEXT_MATCH", "board": 1, "match_id": first_match_id,
                "tournament_id": 1,
            })
            await action({"action": "UNDO", "board": 1, "tournament_id": 1}, 409)

        with (
            patch.object(app.manager, "broadcast", new=no_op),
            patch.object(app.manager, "schedule_broadcast", new=lambda: None),
            patch.object(match_routes, "require_permission", return_value=None),
        ):
            asyncio.run(run_misclick_scenario())

        conn = self.get_db()
        first = conn.execute(
            "SELECT status, board FROM matches WHERE id = ?", (first_match_id,)
        ).fetchone()
        second = conn.execute(
            "SELECT status, board FROM matches WHERE id = ?", (second_match_id,)
        ).fetchone()
        active_on_board = conn.execute(
            "SELECT COUNT(*) FROM matches WHERE board = 1 AND status = 'active'"
        ).fetchone()[0]
        self.assertEqual((first["status"], first["board"]), ("finished", None))
        self.assertEqual((second["status"], second["board"]), ("active", 1))
        self.assertEqual(active_on_board, 1)
        self.close_db(conn)

    def test_owner_can_issue_and_revoke_a_non_retrievable_board_token(self):
        conn = self.get_db()
        admin_id = conn.execute(
            "SELECT id FROM users WHERE username = 'test-admin'"
        ).fetchone()["id"]
        session_token = app.create_session(conn, admin_id)
        conn.commit()
        self.close_db(conn)

        class Request:
            cookies = {"darts_session": session_token}

            def __init__(self, token=None):
                self.cookies = (
                    {app.BOARD_TOKEN_COOKIE: token} if token else {}
                )
                self.query_params = {"tournament_id": "1"}

            async def json(self):
                return {"tournament_id": 1, "token": board_token}

        owner_request = Request()
        owner_request.cookies = {"darts_session": session_token}
        issued = asyncio.run(account_routes.rotate_board_token(1, owner_request))
        board_token = issued["board_token"]
        self.assertGreaterEqual(issued["num_boards"], 1)

        conn = self.get_db()
        saved_hash = conn.execute(
            "SELECT token_hash FROM tournament_board_tokens WHERE tournament_id = 1"
        ).fetchone()["token_hash"]
        self.assertEqual(saved_hash, hashlib.sha256(board_token.encode()).hexdigest())
        self.assertNotEqual(saved_hash, board_token)
        self.close_db(conn)

        board_request = Request(board_token)
        auth_status = asyncio.run(account_routes.board_auth_status(board_request))
        self.assertTrue(auth_status["authenticated"])
        login_response = asyncio.run(account_routes.board_authenticate(board_request))
        self.assertEqual(login_response.status_code, 200)
        self.assertIn("httponly", login_response.headers["set-cookie"].lower())

        class QrRequest:
            cookies = owner_request.cookies
            headers = {"origin": "https://example.test", "host": "example.test"}
            base_url = "https://example.test/"

            def __init__(self, board, token):
                self.board = board
                self.token = token

            async def json(self):
                return {"board": self.board, "token": self.token}

        with patch.object(account_routes.segno, "make", wraps=account_routes.segno.make) as make_qr:
            qr_response = asyncio.run(
                account_routes.create_board_qr(1, QrRequest(1, board_token))
            )
        self.assertEqual(qr_response.status_code, 200)
        self.assertEqual(qr_response.media_type, "image/svg+xml")
        self.assertIn(b"<svg", qr_response.body)
        self.assertEqual(qr_response.headers["cache-control"], "no-store")
        self.assertIn(
            f"/?tab=tablet&board=1#board-token={board_token}",
            make_qr.call_args.args[0],
        )
        self.assertEqual(
            asyncio.run(account_routes.create_board_qr(1, QrRequest(0, board_token))).status_code,
            400,
        )
        self.assertEqual(
            asyncio.run(
                account_routes.create_board_qr(
                    1, QrRequest(issued["num_boards"] + 1, board_token)
                )
            ).status_code,
            400,
        )
        self.assertEqual(
            asyncio.run(account_routes.create_board_qr(1, QrRequest(1, "wrong-token"))).status_code,
            401,
        )
        external_origin = QrRequest(1, board_token)
        external_origin.headers = {"origin": "https://attacker.test", "host": "example.test"}
        self.assertEqual(
            asyncio.run(account_routes.create_board_qr(1, external_origin)).status_code,
            400,
        )

        revoked = asyncio.run(account_routes.revoke_board_token(1, owner_request))
        self.assertEqual(revoked, {"status": "ok"})
        self.assertFalse(asyncio.run(account_routes.board_auth_status(board_request))["authenticated"])

    def test_board_auth_resolves_tournament_from_token(self):
        board_token = "test-board-token-without-tournament-id"
        conn = self.get_db()
        conn.execute(
            """INSERT INTO tournament_board_tokens
               (tournament_id, token_hash, created_at) VALUES (1, ?, ?)""",
            (hashlib.sha256(board_token.encode()).hexdigest(), int(time.time())),
        )
        conn.commit()
        self.close_db(conn)

        class Request:
            cookies = {}
            query_params = {}

            async def json(self):
                return {"token": board_token}

        response = asyncio.run(account_routes.board_authenticate(Request()))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            json.loads(response.body),
            {"status": "ok", "tournament_id": 1},
        )

    def test_tablet_pairing_claim_auth_expiry_and_replay_protection(self):
        conn = self.get_db()
        admin_id = conn.execute(
            "SELECT id FROM users WHERE username = 'test-admin'"
        ).fetchone()["id"]
        session_token = app.create_session(conn, admin_id)
        other_salt, other_password_hash = app.hash_password("other-test-password-789")
        other_user_id = conn.execute(
            """INSERT INTO users
               (name, username, password_salt, password_hash, can_tournament,
                can_settings, created_at)
               VALUES ('Other Owner', 'other-owner', ?, ?, 1, 1, ?)""",
            (other_salt, other_password_hash, int(time.time())),
        ).lastrowid
        other_session_token = app.create_session(conn, other_user_id)
        conn.commit()
        conn.close()

        class TabletRequest:
            cookies = {}
            base_url = "https://example.test/"

        class ManagerRequest:
            query_params = {"tournament_id": "1"}

            def __init__(self, payload, authenticated=True, session=None):
                self.payload = payload
                token = session or session_token
                self.cookies = {"darts_session": token} if authenticated else {}

            async def json(self):
                return self.payload

        captured_urls = []
        original_qr = account_routes.segno.make

        def capture_qr(url, **kwargs):
            captured_urls.append(url)
            return original_qr(url, **kwargs)

        with patch.object(account_routes.segno, "make", side_effect=capture_qr):
            issued = asyncio.run(
                account_routes.create_tablet_pairing_claim(TabletRequest())
            )
        claim, device_token = issued["claim"], issued["device_token"]
        self.assertIn(f"#pair={claim}", captured_urls[0])
        self.assertNotIn(f"?pair={claim}", captured_urls[0])
        self.assertIn("<svg", issued["qr_svg"])

        conn = self.get_db()
        claim_row = conn.execute(
            "SELECT claim_hash, device_token_hash, expires_at FROM tablet_pairing_claims"
        ).fetchone()
        self.assertEqual(claim_row["claim_hash"], hashlib.sha256(claim.encode()).hexdigest())
        self.assertEqual(
            claim_row["device_token_hash"],
            hashlib.sha256(device_token.encode()).hexdigest(),
        )
        self.assertGreater(claim_row["expires_at"], int(time.time()))
        conn.close()

        unauthorized = asyncio.run(account_routes.pair_tablet(ManagerRequest({
            "claim": claim, "tournament_id": 1, "board": 8,
        }, authenticated=False)))
        self.assertIn(unauthorized.status_code, (401, 403))
        wrong_owner = asyncio.run(account_routes.pair_tablet(ManagerRequest({
            "claim": claim, "tournament_id": 1, "board": 8,
        }, session=other_session_token)))
        self.assertIn(wrong_owner.status_code, (401, 403))

        with patch.object(account_routes.manager, "broadcast", new=lambda: asyncio.sleep(0)):
            paired = asyncio.run(account_routes.pair_tablet(ManagerRequest({
                "claim": claim, "tournament_id": 1, "board": 8,
            })))
        self.assertEqual(paired, {"status": "ok", "tournament_id": 1, "board": 8})
        replay = asyncio.run(account_routes.pair_tablet(ManagerRequest({
            "claim": claim, "tournament_id": 1, "board": 8,
        })))
        self.assertEqual(replay.status_code, 409)

        status = asyncio.run(account_routes.tablet_pairing_status(ManagerRequest({
            "claim": claim, "device_token": device_token,
        })))
        self.assertEqual(status.status_code, 200)
        self.assertIn("darts_board_device", status.headers["set-cookie"])

        class PairedTabletRequest:
            cookies = {"darts_board_device": device_token}
            query_params = {}

        auth_status = asyncio.run(account_routes.board_auth_status(PairedTabletRequest()))
        self.assertTrue(auth_status["authenticated"])
        self.assertEqual(auth_status["tournament_id"], 1)
        self.assertEqual(auth_status["board"], 8)

        expired = asyncio.run(
            account_routes.create_tablet_pairing_claim(TabletRequest())
        )
        expired_hash = hashlib.sha256(expired["claim"].encode()).hexdigest()
        conn = self.get_db()
        conn.execute(
            "UPDATE tablet_pairing_claims SET expires_at = 1 WHERE claim_hash = ?",
            (expired_hash,),
        )
        conn.commit()
        conn.close()
        expired_result = asyncio.run(account_routes.pair_tablet(ManagerRequest({
            "claim": expired["claim"], "tournament_id": 1, "board": 9,
        })))
        self.assertEqual(expired_result.status_code, 410)
        conn = self.get_db()
        conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (other_user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (other_user_id,))
        conn.commit()
        conn.close()

    def test_pairing_uniqueness_and_active_match_reassignment_safety(self):
        conn = self.get_db()
        admin_id = conn.execute(
            "SELECT id FROM users WHERE username = 'test-admin'"
        ).fetchone()["id"]
        session_token = app.create_session(conn, admin_id)
        conn.commit()
        conn.close()

        class ManagerRequest:
            query_params = {"tournament_id": "1"}
            cookies = {"darts_session": session_token}

            def __init__(self, payload, cookies=None):
                self.payload = payload
                self.cookies = cookies if cookies is not None else ManagerRequest.cookies

            async def json(self):
                return self.payload

        class TabletRequest:
            base_url = "https://example.test/"

            def __init__(self, cookies=None):
                self.cookies = cookies or {}

        claim = asyncio.run(
            account_routes.create_tablet_pairing_claim(TabletRequest())
        )
        duplicate = asyncio.run(account_routes.pair_tablet(ManagerRequest({
            "claim": claim["claim"], "tournament_id": 1, "board": 1,
        })))
        self.assertEqual(duplicate.status_code, 409)

        replacement_claim = asyncio.run(
            account_routes.create_tablet_pairing_claim(TabletRequest())
        )
        with patch.object(account_routes.manager, "broadcast", new=lambda: asyncio.sleep(0)):
            replaced = asyncio.run(account_routes.pair_tablet(ManagerRequest({
                "claim": replacement_claim["claim"],
                "tournament_id": 1,
                "board": 1,
                "replace_existing": True,
            })))
        self.assertEqual(replaced["status"], "ok")
        self.assertEqual(
            app.get_tablet_pairing(replacement_claim["device_token"]),
            {"tournament_id": 1, "board": 1},
        )

        with patch.object(account_routes.manager, "broadcast", new=lambda: asyncio.sleep(0)):
            paired = asyncio.run(account_routes.pair_tablet(ManagerRequest({
                "claim": claim["claim"], "tournament_id": 1, "board": 8,
            })))
        self.assertEqual(paired["status"], "ok")
        self.add_players([("Pairing One", "A"), ("Pairing Two", "A")])
        conn = self.get_db()
        conn.execute(
            """INSERT INTO matches
               (stage, poule, board, p1_name, p2_name, p1_score, p2_score,
                status, match_started)
               VALUES ('Poule', 'A', 8, 'Pairing One', 'Pairing Two', 401, 501,
                       'active', 1)"""
        )
        conn.commit()
        conn.close()

        next_claim = asyncio.run(account_routes.create_tablet_pairing_claim(
            TabletRequest({"darts_board_device": claim["device_token"]})
        ))
        with patch.object(account_routes.manager, "broadcast", new=lambda: asyncio.sleep(0)):
            reassigned = asyncio.run(account_routes.pair_tablet(ManagerRequest({
                "claim": next_claim["claim"], "tournament_id": 1, "board": 9,
            })))
        self.assertEqual(reassigned["status"], "ok")
        self.assertEqual(
            app.get_tablet_pairing(next_claim["device_token"]),
            {"tournament_id": 1, "board": 9},
        )
        conn = self.get_db()
        owner_id = conn.execute(
            "SELECT owner_id FROM tournaments WHERE id = 1"
        ).fetchone()["owner_id"]
        now = int(time.time())
        conn.execute(
            """INSERT INTO tournaments
               (id, owner_id, name, status, created_at, updated_at)
               VALUES (2, ?, 'Second owned tournament', 'setup', ?, ?)""",
            (owner_id, now, now),
        )
        conn.commit()
        conn.close()
        cross_tournament_claim = asyncio.run(account_routes.create_tablet_pairing_claim(
            TabletRequest({"darts_board_device": claim["device_token"]})
        ))
        cross_tournament_refused = asyncio.run(account_routes.pair_tablet(ManagerRequest({
            "claim": cross_tournament_claim["claim"], "tournament_id": 2, "board": 1,
        })))
        self.assertEqual(cross_tournament_refused.status_code, 409)
        self.assertEqual(
            app.get_tablet_pairing(cross_tournament_claim["device_token"]),
            {"tournament_id": 1, "board": 9},
        )
        conn = self.get_db()
        match = conn.execute(
            "SELECT board, status, match_started, p1_score, p2_score "
            "FROM matches WHERE p1_name = 'Pairing One'"
        ).fetchone()
        self.assertEqual(tuple(match), (9, "active", 1, 401, 501))
        conn.execute(
            """INSERT INTO matches
               (stage, poule, board, p1_name, p2_name, status, match_started)
               VALUES ('Poule', 'A', 1, 'Other One', 'Other Two', 'active', 1)"""
        )
        other_match_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()
        conn.close()

        conflict_claim = asyncio.run(account_routes.create_tablet_pairing_claim(
            TabletRequest({"darts_board_device": claim["device_token"]})
        ))
        conflict = asyncio.run(account_routes.pair_tablet(ManagerRequest({
            "claim": conflict_claim["claim"], "tournament_id": 1, "board": 1,
        })))
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(
            app.get_tablet_pairing(conflict_claim["device_token"]),
            {"tournament_id": 1, "board": 9},
        )

        class TabletActionRequest:
            cookies = {"darts_board_device": claim["device_token"]}
            query_params = {"tournament_id": "1"}

            async def json(self):
                return {
                    "action": "SCORE",
                    "match_id": other_match_id,
                    "player": 1,
                    "score": 60,
                    "tournament_id": 1,
                }

        denied = asyncio.run(match_routes.process_action(TabletActionRequest()))
        self.assertEqual(denied.status_code, 403)
        conn = self.get_db()
        conn.execute("DELETE FROM tournaments WHERE id = 2")
        conn.commit()
        conn.close()

    def test_existing_live_tournament_keeps_legacy_board_visibility(self):
        conn = self.get_db()
        conn.execute("DELETE FROM tablet_pairings WHERE tournament_id = 1")
        conn.execute(
            "UPDATE settings SET status = 'knockout', num_boards = 3 WHERE id = 1"
        )
        conn.execute(
            """INSERT INTO matches
               (stage, poule, board, p1_name, p2_name, status, match_started)
               VALUES ('Knockout', 'Knockout', 5, 'Legacy One', 'Legacy Two',
                       'active', 1)"""
        )
        conn.commit()

        state = app.get_full_state()

        self.assertEqual(state["boards"], [1, 2, 3, 5])
        self.assertEqual(state["settings"]["boards"], [])
        self.assertEqual(state["settings"]["num_boards"], 0)
        self.assertEqual(app.get_paired_boards(conn, 1), [])
        conn.close()

    def test_derived_count_and_match_assignment_use_non_contiguous_paired_boards(self):
        conn = self.get_db()
        conn.execute("DELETE FROM tablet_pairings WHERE tournament_id = 1")
        for board in (2, 7):
            conn.execute(
                """INSERT INTO tablet_pairings
                   (device_token_hash, tournament_id, board, paired_at)
                   VALUES (?, 1, ?, ?)""",
                (
                    hashlib.sha256(f"paired-exact-board-{board}".encode()).hexdigest(),
                    board,
                    int(time.time()),
                ),
            )
        for order, board in enumerate((2, 7), start=1):
            conn.execute(
                """INSERT INTO matches
                   (stage, poule, p1_name, p2_name, status, queue_order, planned_board)
                   VALUES ('Poule', 'A', ?, ?, 'queued', ?, ?)""",
                (f"Player {order}A", f"Player {order}B", order, board),
            )
        conn.commit()
        app.assign_next_matches_to_boards(conn)
        self.assertEqual(app.get_paired_boards(conn, 1), [2, 7])
        active_boards = [
            row["board"] for row in conn.execute(
                "SELECT board FROM matches WHERE status = 'active' ORDER BY board"
            ).fetchall()
        ]
        self.assertEqual(active_boards, [2, 7])
        state = app.get_full_state()
        self.assertEqual(state["boards"], [2, 7])
        self.assertEqual(state["settings"]["num_boards"], 2)
        conn.close()

    def test_reassigning_unstarted_match_keeps_its_score_and_returns_it_to_schedule(self):
        conn = self.get_db()
        admin_id = conn.execute(
            "SELECT id FROM users WHERE username = 'test-admin'"
        ).fetchone()["id"]
        session_token = app.create_session(conn, admin_id)
        conn.commit()
        conn.close()

        class ManagerRequest:
            query_params = {"tournament_id": "1"}
            cookies = {"darts_session": session_token}

            def __init__(self, payload):
                self.payload = payload

            async def json(self):
                return self.payload

        class TabletRequest:
            base_url = "https://example.test/"

            def __init__(self, cookies=None):
                self.cookies = cookies or {}

        first_claim = asyncio.run(
            account_routes.create_tablet_pairing_claim(TabletRequest())
        )
        with patch.object(account_routes.manager, "broadcast", new=lambda: asyncio.sleep(0)):
            self.assertEqual(
                asyncio.run(account_routes.pair_tablet(ManagerRequest({
                    "claim": first_claim["claim"], "tournament_id": 1, "board": 8,
                })))["status"],
                "ok",
            )
        self.add_players([("Queued One", "A"), ("Queued Two", "A")])
        conn = self.get_db()
        conn.execute(
            """INSERT INTO matches
               (stage, poule, board, p1_name, p2_name, p1_score, p2_score,
                status, match_started, current_turn)
               VALUES ('Poule', 'A', 8, 'Queued One', 'Queued Two', 401, 501,
                       'active', 0, 0)"""
        )
        match_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()
        conn.close()

        second_claim = asyncio.run(account_routes.create_tablet_pairing_claim(
            TabletRequest({"darts_board_device": first_claim["device_token"]})
        ))
        with patch.object(account_routes.manager, "broadcast", new=lambda: asyncio.sleep(0)):
            reassigned = asyncio.run(account_routes.pair_tablet(ManagerRequest({
                "claim": second_claim["claim"], "tournament_id": 1, "board": 9,
            })))
        self.assertEqual(reassigned["status"], "ok")
        conn = self.get_db()
        match = conn.execute(
            "SELECT board, p1_score, status, match_started FROM matches WHERE id = ?",
            (match_id,),
        ).fetchone()
        self.assertEqual(match["p1_score"], 401)
        self.assertEqual(match["status"], "active")
        self.assertEqual(match["match_started"], 0)
        self.assertIn(match["board"], [1, 2, 3, 9])
        self.assertNotEqual(match["board"], 8)
        conn.close()

    def test_tournament_start_requires_a_paired_board(self):
        conn = self.get_db()
        conn.execute("DELETE FROM tablet_pairings WHERE tournament_id = 1")
        conn.commit()
        conn.close()
        manager_user = {"id": 1, "can_tournament": 1, "active_tournament_id": 1}

        class Request:
            async def json(self):
                return {}

        with patch.object(tournament_routes, "require_permission", return_value=manager_user):
            poule_result = asyncio.run(tournament_routes.start_poules(Request()))
            knockout_result = asyncio.run(tournament_routes.start_knockout_direct(Request()))
        self.assertEqual(poule_result.status_code, 409)
        self.assertEqual(knockout_result.status_code, 409)

    def test_manual_match_override_is_audited(self):
        self.add_players([("Audit One", "A"), ("Audit Two", "A")])
        conn = self.get_db()
        conn.execute(
                """INSERT INTO matches (stage, poule, p1_name, p2_name, best_of, status)
                   VALUES ('Poule', 'A', 'Audit One', 'Audit Two', 3, 'queued')"""
        )
        match_id = conn.execute(
                "SELECT id FROM matches WHERE p1_name = 'Audit One'"
        ).fetchone()["id"]
        admin_id = conn.execute(
                "SELECT id FROM users WHERE username = 'test-admin'"
        ).fetchone()["id"]
        session_token = app.create_session(conn, admin_id)
        conn.commit()
        self.close_db(conn)

        class Request:
                cookies = {"darts_session": session_token}

                async def json(self):
                    return {
                        "match_id": match_id,
                        "p1_legs": 2,
                        "p2_legs": 1,
                        "p1_avg": 48.5,
                        "p2_avg": 42.0,
                    }

        with (
                patch.object(match_routes, "require_permission", return_value=True),
                patch.object(app.manager, "broadcast", new=lambda: asyncio.sleep(0)),
        ):
                result = asyncio.run(match_routes.override_match_result(Request()))
        self.assertEqual(result, {"status": "ok"})

        conn = self.get_db()
        event = conn.execute(
                """SELECT action, before_json, after_json FROM tournament_audit_log
                   WHERE tournament_id = 1 AND entity_id = ? ORDER BY id DESC LIMIT 1""",
                (str(match_id),),
        ).fetchone()
        self.assertEqual(event["action"], "match.result_overridden")
        self.assertIn('"p1_legs": 0', event["before_json"])
        self.assertIn('"p1_legs": 2', event["after_json"])
        self.close_db(conn)

    def tearDown(self):
        for conn in self.connections[:]:
            conn.close()
            self.connections.remove(conn)
        app.request_tournament_id.reset(self.tournament_token)

    def get_db(self):
        conn = app.get_db()
        self.connections.append(conn)
        return conn

    def close_db(self, conn):
        conn.close()
        self.connections.remove(conn)

    def add_players(self, players):
        conn = self.get_db()
        for seed, (name, poule) in enumerate(players, start=1):
            conn.execute(
                "INSERT INTO players (name, poule, seed) VALUES (?, ?, ?)",
                (name, poule, seed),
            )
        conn.commit()
        self.close_db(conn)

    def insert_finished_poule_match(self, conn, poule, p1, p2, p1_legs, p2_legs, winner):
        conn.execute(
            "INSERT INTO matches "
            "(stage, poule, p1_name, p2_name, p1_legs, p2_legs, best_of, status, winner) "
            "VALUES ('Poule', ?, ?, ?, ?, ?, 3, 'finished', ?)",
            (poule, p1, p2, p1_legs, p2_legs, winner),
        )

    def test_full_16_player_poules_and_knockout_tournament(self):
        board_token = "test-live-tournament-board-token"

        class Request:
            cookies = {}

            def __init__(self, payload=None):
                self.payload = payload

            async def json(self):
                return self.payload

        class TabletRequest(Request):
            def __init__(self, payload=None):
                super().__init__(payload)
                self.cookies = {app.BOARD_TOKEN_COOKIE: board_token}

        async def no_op():
            return None

        with (
            patch.object(app.manager, "broadcast", new=no_op),
            patch.object(app.manager, "schedule_broadcast", new=lambda: None),
            patch.object(
                tournament_routes,
                "require_permission",
                return_value={
                    "id": 1,
                    "can_settings": 1,
                    "can_tournament": 1,
                    "active_tournament_id": 1,
                },
            ),
            patch.object(
                match_routes,
                "require_permission",
                side_effect=lambda request, *_args: not isinstance(request, TabletRequest),
            ),
        ):
            for index in range(1, 17):
                result = asyncio.run(app.add_player(Request(), f"Test Player {index:02}"))
                self.assertEqual(result, {"status": "ok"})

            conn = self.get_db()
            conn.execute(
                "INSERT INTO tournament_board_tokens "
                "(tournament_id, token_hash, created_at) VALUES (1, ?, ?)",
                (hashlib.sha256(board_token.encode()).hexdigest(), int(time.time())),
            )
            conn.commit()
            self.close_db(conn)

            settings_result = self.update_settings(
                num_boards=4,
                num_poules=4,
                legs_poule=3,
                legs_r16=3,
                legs_r8=3,
                legs_qf=3,
                legs_sf=3,
                legs_final=3,
            )
            self.assertEqual(settings_result, {"status": "ok"})
            start_result = asyncio.run(app.start_poules(Request(), "balanced"))
            self.assertEqual(start_result, {"status": "ok"})

            conn = self.get_db()
            poule_sizes = conn.execute(
                "SELECT poule, COUNT(*) AS player_count FROM players "
                "GROUP BY poule ORDER BY poule"
            ).fetchall()
            poule_match_count = conn.execute(
                "SELECT COUNT(*) FROM matches WHERE stage = 'Poule'"
            ).fetchone()[0]
            self.assertEqual([(row["poule"], row["player_count"]) for row in poule_sizes],
                             [("A", 4), ("B", 4), ("C", 4), ("D", 4)])
            self.assertEqual(poule_match_count, 24)
            self.close_db(conn)

            async def action(payload):
                result = await app.process_action(TabletRequest(payload))
                self.assertIsInstance(result, dict)
                self.assertNotIn("error", result)
                return result

            async def play_match(match_id, board):
                await action({
                    "action": "START_MATCH",
                    "match_id": match_id,
                    "tournament_id": 1,
                })
                await action({
                    "action": "SET_BULL_WINNER",
                    "match_id": match_id,
                    "player": 1,
                    "tournament_id": 1,
                })

                conn = self.get_db()
                initial_match = conn.execute(
                    "SELECT best_of FROM matches WHERE id = ?",
                    (match_id,),
                ).fetchone()
                self.close_db(conn)
                for _ in range(initial_match["best_of"] + 1):
                    conn = self.get_db()
                    match = conn.execute(
                        "SELECT status, leg_starter FROM matches WHERE id = ?",
                        (match_id,),
                    ).fetchone()
                    self.close_db(conn)
                    if match["status"] == "finished":
                        break

                    winner = match["leg_starter"]
                    self.assertIn(winner, (1, 2))
                    loser = 2 if winner == 1 else 1
                    for score in (180, 180, 141):
                        await action({
                            "action": "SCORE",
                            "match_id": match_id,
                            "player": winner,
                            "score": score,
                            "tournament_id": 1,
                        })
                        if score != 141:
                            await action({
                                "action": "SCORE",
                                "match_id": match_id,
                                "player": loser,
                                "score": 0,
                                "tournament_id": 1,
                            })
                    await action({
                        "action": "CONFIRM_CHECKOUT",
                        "match_id": match_id,
                        "darts_used": 3,
                        "tournament_id": 1,
                    })
                else:
                    self.fail(f"Match {match_id} did not finish in its best-of limit.")

                await action({
                    "action": "NEXT_MATCH",
                    "board": board,
                    "match_id": match_id,
                    "tournament_id": 1,
                })

            async def play_phase(knockout=False):
                while True:
                    conn = self.get_db()
                    if knockout:
                        unfinished = conn.execute(
                            "SELECT COUNT(*) FROM matches "
                            "WHERE poule = 'Knockout' AND status != 'finished'"
                        ).fetchone()[0]
                        active = conn.execute(
                            "SELECT id, board FROM matches "
                            "WHERE poule = 'Knockout' AND status = 'active' "
                            "AND match_started = 0 ORDER BY board, id"
                        ).fetchall()
                    else:
                        unfinished = conn.execute(
                            "SELECT COUNT(*) FROM matches "
                            "WHERE stage = 'Poule' AND status != 'finished'"
                        ).fetchone()[0]
                        active = conn.execute(
                            "SELECT id, board FROM matches "
                            "WHERE stage = 'Poule' AND status = 'active' "
                            "AND match_started = 0 ORDER BY board, id"
                        ).fetchall()
                    self.close_db(conn)
                    if unfinished == 0:
                        return
                    live_state = app.get_full_state()
                    state_matches = {
                        match["id"]: match for match in live_state["matches"]
                    }
                    if active:
                        boards = [match["board"] for match in active]
                        self.assertTrue(all(boards))
                        self.assertEqual(
                            len(boards),
                            len(set(boards)),
                            "Multiple live matches were assigned to the same board.",
                        )
                        for match in active:
                            live_match = state_matches[match["id"]]
                            self.assertEqual(live_match["status"], "active")
                            self.assertEqual(live_match["board"], match["board"])
                        await asyncio.gather(*(
                            play_match(match["id"], match["board"])
                            for match in active
                        ))
                        continue

                    assignment = await match_routes.assign_boards_endpoint(Request())
                    self.assertEqual(assignment, {"status": "ok"})
                    conn = self.get_db()
                    if knockout:
                        assigned = conn.execute(
                            "SELECT 1 FROM matches WHERE poule = 'Knockout' "
                            "AND status = 'active' AND match_started = 0 LIMIT 1"
                        ).fetchone()
                    else:
                        assigned = conn.execute(
                            "SELECT 1 FROM matches WHERE stage = 'Poule' "
                            "AND status = 'active' AND match_started = 0 LIMIT 1"
                        ).fetchone()
                    self.close_db(conn)
                    self.assertIsNotNone(assigned, "Unfinished matches could not be assigned.")

            asyncio.run(play_phase())

            conn = self.get_db()
            finished_poules = conn.execute(
                "SELECT COUNT(*) FROM matches WHERE stage = 'Poule' AND status = 'finished'"
            ).fetchone()[0]
            self.assertEqual(finished_poules, 24)
            self.close_db(conn)

            knockout_result = asyncio.run(
                app.start_knockout(Request(), qualified_per_poule=2, send_losers=1)
            )
            self.assertEqual(knockout_result, {"status": "ok"})
            asyncio.run(play_phase(knockout=True))

            conn = self.get_db()
            match_counts = conn.execute(
                "SELECT stage, COUNT(*) AS total, "
                "SUM(CASE WHEN status = 'finished' THEN 1 ELSE 0 END) AS finished "
                "FROM matches GROUP BY stage"
            ).fetchall()
            counts = {row["stage"]: (row["total"], row["finished"]) for row in match_counts}
            self.assertEqual(counts["Poule"], (24, 24))
            self.assertEqual(counts["Kwartfinale"], (8, 8))
            self.assertEqual(counts["Halve Finale"], (4, 4))
            self.assertEqual(counts["Finale"], (2, 2))
            unfinished = conn.execute(
                "SELECT COUNT(*) FROM matches WHERE status != 'finished'"
            ).fetchone()[0]
            self.assertEqual(unfinished, 0)
            self.close_db(conn)

            report = app.tournament_report(Request(), format="json")
            self.assertTrue(report["winner"])
            self.assertEqual(len(report["standings"]), 4)

    def test_17_players_create_balanced_uneven_poules_and_complete_bye_brackets(self):
        class Request:
            cookies = {}

            def __init__(self, payload=None):
                self.payload = payload

            async def json(self):
                return self.payload

        async def no_op():
            return None

        with (
            patch.object(app.manager, "broadcast", new=no_op),
            patch.object(app.manager, "schedule_broadcast", new=lambda: None),
            patch.object(
                tournament_routes,
                "require_permission",
                return_value={
                    "id": 1,
                    "can_settings": 1,
                    "can_tournament": 1,
                    "active_tournament_id": 1,
                },
            ),
            patch.object(match_routes, "require_permission", return_value=True),
        ):
            for index in range(1, 18):
                result = asyncio.run(app.add_player(Request(), f"Uneven Player {index:02}"))
                self.assertEqual(result, {"status": "ok"})

            settings_result = self.update_settings(
                num_boards=4,
                num_poules=4,
                legs_poule=3,
                legs_r16=3,
                legs_r8=3,
                legs_qf=3,
                legs_sf=3,
                legs_final=3,
            )
            self.assertEqual(settings_result, {"status": "ok"})
            self.assertEqual(
                asyncio.run(app.start_poules(Request(), "balanced")),
                {"status": "ok"},
            )

            conn = self.get_db()
            poule_sizes = conn.execute(
                "SELECT poule, COUNT(*) AS player_count FROM players "
                "GROUP BY poule ORDER BY poule"
            ).fetchall()
            self.assertEqual(
                [(row["poule"], row["player_count"]) for row in poule_sizes],
                [("A", 5), ("B", 4), ("C", 4), ("D", 4)],
            )
            poule_formats = conn.execute(
                "SELECT poule, MIN(best_of) AS min_best_of, "
                "MAX(best_of) AS max_best_of, COUNT(*) AS fixtures "
                "FROM matches WHERE stage = 'Poule' GROUP BY poule ORDER BY poule"
            ).fetchall()
            self.assertEqual(
                [
                    (row["poule"], row["min_best_of"], row["max_best_of"], row["fixtures"])
                    for row in poule_formats
                ],
                [("A", 5, 5, 10), ("B", 7, 7, 6), ("C", 7, 7, 6), ("D", 7, 7, 6)],
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM matches WHERE stage = 'Poule'"
                ).fetchone()[0],
                28,
            )
            self.close_db(conn)

            self.assertEqual(
                asyncio.run(app.simulate_poules(Request(), seed=1701)),
                {"status": "ok"},
            )
            self.assertEqual(
                asyncio.run(
                    app.start_knockout(
                        Request(), qualified_per_poule=2, send_losers=1
                    )
                ),
                {"status": "ok"},
            )

            conn = self.get_db()
            bracket_counts = {
                row["bracket_type"]: row["total"]
                for row in conn.execute(
                    "SELECT bracket_type, COUNT(*) AS total FROM matches "
                    "WHERE poule = 'Knockout' GROUP BY bracket_type"
                ).fetchall()
            }
            self.assertEqual(bracket_counts, {"verliezers": 8, "winnaars": 7})

            group_by_player = {
                row["name"]: row["poule"]
                for row in conn.execute("SELECT name, poule FROM players").fetchall()
            }
            first_round = conn.execute(
                "SELECT p1_name, p2_name FROM matches "
                "WHERE bracket_type = 'winnaars' "
                "AND round_num = (SELECT MAX(round_num) FROM matches "
                "WHERE bracket_type = 'winnaars')"
            ).fetchall()
            self.assertEqual(len(first_round), 4)
            for match in first_round:
                self.assertNotEqual(
                    group_by_player[match["p1_name"]],
                    group_by_player[match["p2_name"]],
                    "Qualified players from the same poule should be separated initially.",
                )
            self.close_db(conn)

            self.assertEqual(
                asyncio.run(app.simulate_tournament(Request(), seed=1702)),
                {"status": "ok"},
            )

            conn = self.get_db()
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM matches WHERE stage = 'Poule' "
                    "AND status = 'finished'"
                ).fetchone()[0],
                28,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM matches WHERE poule = 'Knockout' "
                    "AND status = 'finished'"
                ).fetchone()[0],
                15,
            )
            invalid_winners = conn.execute(
                "SELECT COUNT(*) FROM matches WHERE status = 'finished' "
                "AND winner IS NOT NULL AND winner NOT IN (p1_name, p2_name)"
            ).fetchone()[0]
            self.assertEqual(invalid_winners, 0)
            linked_matches = conn.execute(
                "SELECT id, winner, next_match_id FROM matches "
                "WHERE winner IS NOT NULL AND next_match_id IS NOT NULL"
            ).fetchall()
            for match in linked_matches:
                next_match = conn.execute(
                    "SELECT p1_name, p2_name FROM matches WHERE id = ?",
                    (match["next_match_id"],),
                ).fetchone()
                self.assertIn(
                    match["winner"],
                    (next_match["p1_name"], next_match["p2_name"]),
                    f"Winner from match {match['id']} was not advanced correctly.",
                )
            appearances = {row["name"]: 0 for row in conn.execute(
                "SELECT name FROM players"
            ).fetchall()}
            for match in conn.execute(
                "SELECT p1_name, p2_name FROM matches "
                "WHERE stage = 'Poule' AND status = 'finished'"
            ).fetchall():
                appearances[match["p1_name"]] += 1
                appearances[match["p2_name"]] += 1
            self.assertEqual(
                sorted(appearances.values()),
                [3] * 12 + [4] * 5,
            )
            self.close_db(conn)

    def test_tournaments_with_8_through_34_players_finish_without_unresolved_matches(self):
        class Request:
            cookies = {}

            def __init__(self, payload=None):
                self.payload = payload

            async def json(self):
                return self.payload

        with (
            patch.object(
                app,
                "require_permission",
                return_value={
                    "id": 1,
                    "can_settings": 1,
                    "can_tournament": 1,
                    "active_tournament_id": 1,
                },
            ),
            patch.object(tournament_routes, "require_permission", return_value=True),
            patch.object(match_routes, "require_permission", return_value=True),
        ):
            for player_count in range(8, 35):
                with self.subTest(player_count=player_count):
                    conn = self.get_db()
                    conn.execute("DELETE FROM throws")
                    conn.execute("DELETE FROM matches")
                    conn.execute("DELETE FROM players")
                    conn.execute("DELETE FROM tournament_audit_log WHERE tournament_id = 1")
                    conn.execute("DELETE FROM tournament_board_tokens WHERE tournament_id = 1")
                    conn.execute("DELETE FROM poule_formats WHERE tournament_id = 1")
                    conn.execute(
                        "UPDATE settings SET status = 'setup', num_boards = 4, "
                        "num_poules = ?, start_score = 501 WHERE id = 1",
                        (player_count // 4,),
                    )
                    conn.commit()
                    self.close_db(conn)

                    for index in range(1, player_count + 1):
                        self.assertEqual(
                            asyncio.run(
                                app.add_player(Request(), f"Player {player_count}-{index:02}")
                            ),
                            {"status": "ok"},
                        )
                    self.assertEqual(
                        self.update_settings(
                            num_boards=4,
                            num_poules=player_count // 4,
                            legs_poule=3,
                            legs_r16=3,
                            legs_r8=3,
                            legs_qf=3,
                            legs_sf=3,
                            legs_final=3,
                        ),
                        {"status": "ok"},
                    )
                    self.assertEqual(
                        asyncio.run(app.start_poules(Request(), "balanced")),
                        {"status": "ok"},
                    )

                    conn = self.get_db()
                    expected_poule_matches = conn.execute(
                        "SELECT SUM(player_count * (player_count - 1) / 2) "
                        "FROM (SELECT COUNT(*) AS player_count FROM players GROUP BY poule)"
                    ).fetchone()[0]
                    self.assertEqual(
                        conn.execute(
                            "SELECT COUNT(*) FROM matches WHERE stage = 'Poule'"
                        ).fetchone()[0],
                        expected_poule_matches,
                    )
                    self.close_db(conn)

                    self.assertEqual(
                        asyncio.run(app.simulate_poules(Request(), seed=player_count)),
                        {"status": "ok"},
                    )
                    self.assertEqual(
                        asyncio.run(
                            app.start_knockout(
                                Request(), qualified_per_poule=2, send_losers=0
                            )
                        ),
                        {"status": "ok"},
                    )
                    self.assertEqual(
                        asyncio.run(
                            app.simulate_tournament(Request(), seed=player_count + 100)
                        ),
                        {"status": "ok"},
                    )

                    conn = self.get_db()
                    unfinished = conn.execute(
                        "SELECT COUNT(*) FROM matches WHERE status != 'finished'"
                    ).fetchone()[0]
                    self.assertEqual(unfinished, 0)
                    self.assertEqual(
                        conn.execute(
                            "SELECT COUNT(*) FROM matches WHERE stage = 'Poule' "
                            "AND status = 'finished'"
                        ).fetchone()[0],
                        expected_poule_matches,
                    )
                    self.assertEqual(
                        conn.execute(
                            "SELECT COUNT(*) FROM matches WHERE winner IS NOT NULL "
                            "AND winner NOT IN (p1_name, p2_name)"
                        ).fetchone()[0],
                        0,
                    )
                    self.close_db(conn)

                    report = app.tournament_report(Request(), format="json")
                    self.assertTrue(report["winner"])

    def test_four_player_poule_uses_printed_player_and_writer_schedule(self):
        class Request:
            cookies = {}

        async def no_op():
            return None

        with (
            patch.object(app.manager, "broadcast", new=no_op),
            patch.object(app.manager, "schedule_broadcast", new=lambda: None),
            patch.object(
                tournament_routes,
                "require_permission",
                return_value={
                    "id": 1,
                    "can_settings": 1,
                    "can_tournament": 1,
                    "active_tournament_id": 1,
                },
            ),
        ):
            for name in ("A", "B", "C", "D"):
                self.assertEqual(
                    asyncio.run(app.add_player(Request(), name)),
                    {"status": "ok"},
                )
            self.assertEqual(
                self.update_settings(num_boards=1, num_poules=1, legs_poule=3),
                {"status": "ok"},
            )
            self.assertEqual(
                asyncio.run(app.start_poules(Request(), "balanced")),
                {"status": "ok"},
            )

        conn = self.get_db()
        schedule = [
            (row["p1_name"], row["p2_name"], row["writer_name"])
            for row in conn.execute(
                "SELECT p1_name, p2_name, writer_name FROM matches "
                "WHERE stage = 'Poule' AND poule = 'A' "
                "ORDER BY queue_order, id"
            ).fetchall()
        ]
        self.assertEqual(
            schedule,
            [
                ("A", "B", "C"),
                ("C", "D", "A"),
                ("B", "C", "D"),
                ("D", "A", "B"),
                ("B", "D", "C"),
                ("A", "C", "D"),
            ],
        )
        self.close_db(conn)

    def test_six_player_poule_has_every_fixture_once_and_uses_best_of_three(self):
        class Request:
            cookies = {}

        async def no_op():
            return None

        players = [(f"Six Player {index}", None) for index in range(1, 7)]
        with (
            patch.object(app.manager, "broadcast", new=no_op),
            patch.object(app.manager, "schedule_broadcast", new=lambda: None),
            patch.object(
                tournament_routes,
                "require_permission",
                return_value={
                    "id": 1,
                    "can_settings": 1,
                    "can_tournament": 1,
                    "active_tournament_id": 1,
                },
            ),
        ):
            for name, _ in players:
                self.assertEqual(
                    asyncio.run(app.add_player(Request(), name)),
                    {"status": "ok"},
                )
            self.assertEqual(
                self.update_settings(num_boards=3, num_poules=1, legs_poule=3),
                {"status": "ok"},
            )
            self.assertEqual(
                asyncio.run(app.start_poules(Request(), "balanced")),
                {"status": "ok"},
            )

        conn = self.get_db()
        matches = conn.execute(
            "SELECT p1_name, p2_name, best_of FROM matches WHERE stage = 'Poule'"
        ).fetchall()
        self.assertEqual(len(matches), 15)
        self.assertEqual({match["best_of"] for match in matches}, {3})
        pairs = {
            tuple(sorted((match["p1_name"], match["p2_name"])))
            for match in matches
        }
        expected_pairs = {
            tuple(sorted((players[left][0], players[right][0])))
            for left in range(6)
            for right in range(left + 1, 6)
        }
        self.assertEqual(pairs, expected_pairs)
        appearances = {name: 0 for name, _ in players}
        for match in matches:
            self.assertNotEqual(match["p1_name"], match["p2_name"])
            appearances[match["p1_name"]] += 1
            appearances[match["p2_name"]] += 1
        self.assertEqual(set(appearances.values()), {5})
        self.close_db(conn)

    def test_standings_resolve_two_way_and_circular_head_to_head_ties(self):
        players = [
            ("Alpha", "A"),
            ("Bravo", "A"),
            ("Charlie", "A"),
            ("Delta", "A"),
            ("Cycle A", "B"),
            ("Cycle B", "B"),
            ("Cycle C", "B"),
        ]
        self.add_players(players)

        conn = self.get_db()
        games = [
            ("A", "Alpha", "Bravo", 2, 1, "Alpha"),
            ("A", "Alpha", "Charlie", 2, 1, "Alpha"),
            ("A", "Alpha", "Delta", 1, 2, "Delta"),
            ("A", "Bravo", "Charlie", 2, 1, "Bravo"),
            ("A", "Bravo", "Delta", 2, 1, "Bravo"),
            ("A", "Charlie", "Delta", 2, 1, "Charlie"),
            ("B", "Cycle A", "Cycle B", 2, 1, "Cycle A"),
            ("B", "Cycle B", "Cycle C", 2, 1, "Cycle B"),
            ("B", "Cycle C", "Cycle A", 2, 1, "Cycle C"),
        ]
        for game in games:
            self.insert_finished_poule_match(conn, *game)
        conn.commit()

        standings = app.calculate_standings(conn)
        self.assertEqual(
            [player["name"] for player in standings["A"]],
            ["Alpha", "Bravo", "Charlie", "Delta"],
        )
        alpha, bravo = standings["A"][:2]
        for field in ("points", "diff", "legs_won"):
            self.assertEqual(alpha[field], bravo[field])
        self.assertEqual(
            [player["name"] for player in standings["B"]],
            ["Cycle A", "Cycle B", "Cycle C"],
        )
        self.assertEqual(
            [player["name"] for player in app.calculate_standings(conn)["B"]],
            ["Cycle A", "Cycle B", "Cycle C"],
        )
        self.close_db(conn)

    def test_seeded_tournament_simulation_is_repeatable(self):
        class Request:
            cookies = {}

        async def no_op():
            return None

        players = [f"Seed Player {index}" for index in range(1, 5)]
        self.add_players([(name, "A") for name in players])

        def simulate(seed):
            conn = self.get_db()
            conn.execute("DELETE FROM matches")
            conn.execute(
                "UPDATE settings SET status = 'knockout', num_boards = 4, "
                "start_score = 501, legs_sf = 3, legs_final = 3 WHERE id = 1"
            )
            app._build_linked_bracket(conn, players, "winnaars", 501)
            conn.commit()
            self.close_db(conn)

            result = asyncio.run(app.simulate_tournament(Request(), seed=seed))
            self.assertEqual(result, {"status": "ok"})
            conn = self.get_db()
            snapshot = [
                tuple(row)
                for row in conn.execute(
                    "SELECT stage, round_num, p1_name, p2_name, p1_legs, p2_legs, winner "
                    "FROM matches ORDER BY round_num DESC, p1_name, p2_name"
                ).fetchall()
            ]
            self.close_db(conn)
            return snapshot

        with (
            patch.object(app.manager, "broadcast", new=no_op),
            patch.object(app.manager, "schedule_broadcast", new=lambda: None),
            patch.object(match_routes, "require_permission", return_value=True),
        ):
            first_run = simulate(20261203)
            second_run = simulate(20261203)
        self.assertEqual(first_run, second_run)

    def test_http_page_state_and_static_assets_are_served(self):
        conn = self.get_db()
        tournament_id = conn.execute(
            "SELECT COALESCE(MAX(id), 0) + 1 AS id FROM tournaments"
        ).fetchone()["id"]
        owner_id = conn.execute(
            "SELECT owner_id FROM tournaments WHERE id = 1"
        ).fetchone()["owner_id"]
        now = int(time.time())
        conn.execute(
            """INSERT INTO tournaments
               (id, owner_id, name, status, created_at, updated_at)
               VALUES (?, ?, 'HTTP Tenant Test', 'setup', ?, ?)""",
            (tournament_id, owner_id, now, now),
        )
        conn.execute(
            """INSERT INTO settings (id, name, num_boards, status, start_score, tournament_id)
               VALUES (?, 'HTTP Tenant Test', 2, 'poules', 501, ?)""",
            (tournament_id, tournament_id),
        )
        conn.execute(
            "INSERT INTO players (name, poule, tournament_id) VALUES (?, 'A', ?)",
            ("Tenant Test One", tournament_id),
        )
        conn.execute(
            "INSERT INTO players (name, poule, tournament_id) VALUES (?, 'A', ?)",
            ("Tenant Test Two", tournament_id),
        )
        match_id = conn.execute(
            """INSERT INTO matches
               (stage, poule, board, p1_name, p2_name, status, tournament_id)
               VALUES ('Poule', 'A', 1, 'Tenant Test One', 'Tenant Test Two', 'active', ?)""",
            (tournament_id,),
        ).lastrowid
        conn.commit()
        self.close_db(conn)

        with socket.socket() as port_socket:
            port_socket.bind(("127.0.0.1", 0))
            port = port_socket.getsockname()[1]

        server = uvicorn.Server(
            uvicorn.Config(
                http_app,
                host="127.0.0.1",
                port=port,
                log_level="critical",
            )
        )
        server_thread = threading.Thread(target=server.run, daemon=True)
        server_thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(server.started, "Local HTTP server did not start.")

            base_url = f"http://127.0.0.1:{port}"
            with urlopen(base_url, timeout=5) as response:
                page = response.read().decode("utf-8")
                self.assertEqual(response.status, 200)
            self.assertIn('/static/js/app.js', page)

            with urlopen(base_url + "/api/state", timeout=5) as response:
                state = json.loads(response.read().decode("utf-8"))
                self.assertEqual(response.status, 200)
            self.assertIn("players", state)

            with urlopen(
                f"{base_url}/api/state?tournament_id={tournament_id}", timeout=5
            ) as response:
                tenant_state = json.loads(response.read().decode("utf-8"))
            self.assertEqual(tenant_state["tournament_id"], tournament_id)
            self.assertEqual(
                [player["name"] for player in tenant_state["players"]],
                ["Tenant Test One", "Tenant Test Two"],
            )
            self.assertEqual([match["id"] for match in tenant_state["matches"]], [match_id])

            for asset in ("/static/css/app.css", "/static/js/app.js"):
                with urlopen(base_url + asset, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    content = response.read()
                    self.assertTrue(content)
                    if asset.endswith("app.js"):
                        script = content.decode("utf-8")
                        self.assertIn("/api/board-auth", script)
                        self.assertIn("/api/tablet/pairing-claim", script)
                        self.assertIn("/api/tablet/pairing-status", script)
                        self.assertIn("'board-token'", script)
                        self.assertIn("'pair'", script)
                        self.assertIn("window.location.hash.slice(1)", script)
                        self.assertNotIn("createBoardQrCodes", script)
                        self.assertIn("submitTabletPairing", script)
                        self.assertNotIn("3411", script)

            action_payload = {
                "action": "START_MATCH",
                "match_id": match_id,
                "tournament_id": tournament_id,
            }
            wrong_tenant_request = URLRequest(
                base_url + "/api/action?tournament_id=1",
                data=json.dumps({
                    **action_payload,
                    "tournament_id": 1,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with patch.object(match_routes, "require_permission", return_value=True):
                with self.assertRaises(HTTPError) as not_found:
                    urlopen(wrong_tenant_request, timeout=5)
                self.assertEqual(not_found.exception.code, 404)
                not_found.exception.close()

                correct_tenant_request = URLRequest(
                    base_url + f"/api/action?tournament_id={tournament_id}",
                    data=json.dumps(action_payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(correct_tenant_request, timeout=5) as response:
                    result = json.loads(response.read().decode("utf-8"))
                    self.assertEqual(response.status, 200)
                self.assertEqual(result["matches"][0]["match_started"], 1)

            action_request = URLRequest(
                base_url + "/api/action?tournament_id=1",
                data=json.dumps({
                    "action": "SCORE",
                    "tournament_id": 1,
                    "match_id": 1,
                    "player": 1,
                    "score": 60,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(HTTPError) as forbidden:
                urlopen(action_request, timeout=5)
            self.assertEqual(forbidden.exception.code, 403)
            forbidden.exception.close()
        finally:
            server.should_exit = True
            server_thread.join(timeout=10)
            cleanup_token = app.request_tournament_id.set(tournament_id)
            try:
                conn = self.get_db()
                for table in ("throws", "matches", "players", "settings"):
                    conn.execute(f"DELETE FROM {table}")
                conn.execute("DELETE FROM tournaments WHERE id = ?", (tournament_id,))
                conn.commit()
                self.close_db(conn)
            finally:
                app.request_tournament_id.reset(cleanup_token)
        self.assertFalse(server_thread.is_alive(), "Local HTTP server did not shut down.")

    def update_settings(self, **overrides):
        parameters = {
            "num_poules": 8,
            "legs_poule": 3,
        }
        parameters.update(overrides)
        parameters.pop("num_boards", None)

        class Request:
            pass

        with patch.object(tournament_routes, "require_permission", return_value=True):
            return asyncio.run(app.update_settings(Request(), **parameters))

    def test_theme_is_saved_for_the_tournament(self):
        result = self.update_settings(site_theme="devil")
        self.assertEqual(result, {"status": "ok"})

        conn = self.get_db()
        theme = conn.execute(
            "SELECT site_theme FROM settings WHERE id = 1"
        ).fetchone()["site_theme"]
        self.assertEqual(theme, "devil")
        self.close_db(conn)

    def test_settings_request_without_theme_keeps_existing_style(self):
        self.update_settings(site_theme="devil")
        result = self.update_settings()
        self.assertEqual(result, {"status": "ok"})

        conn = self.get_db()
        theme = conn.execute(
            "SELECT site_theme FROM settings WHERE id = 1"
        ).fetchone()["site_theme"]
        self.assertEqual(theme, "devil")
        self.close_db(conn)

    def test_theme_rejects_unknown_values(self):
        result = self.update_settings(site_theme="rainbow")
        self.assertIsInstance(result, app.JSONResponse)
        self.assertEqual(result.status_code, 400)

    def test_theme_cannot_change_after_tournament_starts(self):
        conn = self.get_db()
        conn.execute(
            "UPDATE settings SET status = 'poules' WHERE id = 1"
        )
        conn.commit()
        self.close_db(conn)

        result = self.update_settings(site_theme="devil")
        self.assertIsInstance(result, app.JSONResponse)
        self.assertEqual(result.status_code, 409)

    def test_existing_settings_still_save_during_poule_phase(self):
        conn = self.get_db()
        conn.execute(
            "UPDATE settings SET status = 'poules' WHERE id = 1"
        )
        conn.execute(
            """INSERT INTO matches (stage, poule, p1_name, p2_name, status)
               VALUES ('Poule', 'A', 'One', 'Two', 'queued')"""
        )
        conn.execute(
            "INSERT INTO poule_formats (tournament_id, poule, best_of) VALUES (1, 'A', 5)"
        )
        conn.commit()
        self.close_db(conn)

        result = self.update_settings(site_theme="professional")
        self.assertEqual(result, {"status": "ok"})
        conn = self.get_db()
        match = conn.execute(
            "SELECT best_of FROM matches WHERE stage = 'Poule' AND poule = 'A'"
        ).fetchone()
        self.assertEqual(match["best_of"], 5)
        self.close_db(conn)

    def test_clearing_bracket_preserves_poule_results_and_hall_of_fame(self):
        self.add_players([("One", "A"), ("Two", "A")])
        conn = self.get_db()
        conn.execute(
            """INSERT INTO matches
               (stage, poule, p1_name, p2_name, p1_score, p2_score, p1_avg,
                p1_180s, p1_hf, is_manual, status, winner)
               VALUES ('Poule', 'A', 'One', 'Two', 0, 501, 45.7, 2, 120, 1,
                       'finished', 'One')"""
        )
        poule_match_id = conn.execute(
            "SELECT id FROM matches WHERE stage = 'Poule'"
        ).fetchone()["id"]
        conn.execute(
            """INSERT INTO throws
               (match_id, player_num, score, old_p1_score, old_p2_score,
                old_p1_legs, old_p2_legs, old_turn, old_status)
               VALUES (?, 1, 180, 501, 501, 0, 0, 1, 'active')""",
            (poule_match_id,),
        )
        before_hof = app.calculate_hall_of_fame(conn)
        conn.commit()
        self.close_db(conn)

        self.assertEqual(app._rebuild_bracket_data(2, "both", True), {"status": "ok"})
        self.assertEqual(app._rebuild_bracket_data(2, "both", True), {"status": "ok"})

        conn = self.get_db()
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM matches WHERE stage = 'Poule'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM throws WHERE match_id = ?",
                (poule_match_id,),
            ).fetchone()[0],
            1,
        )
        self.assertEqual(app.calculate_hall_of_fame(conn), before_hof)
        self.assertGreater(
            conn.execute(
                "SELECT COUNT(*) FROM matches WHERE poule = 'Knockout'"
            ).fetchone()[0],
            0,
        )
        conn.close()
        self.connections.remove(conn)

    def test_started_bracket_cannot_be_rebuilt(self):
        result = app._rebuild_bracket_data(2, "both", True)
        self.assertEqual(result, {"status": "ok"})
        conn = self.get_db()
        match_id = conn.execute(
            "SELECT id FROM matches WHERE poule = 'Knockout' LIMIT 1"
        ).fetchone()["id"]
        conn.execute("UPDATE matches SET match_started = 1 WHERE id = ?", (match_id,))
        conn.commit()
        self.close_db(conn)

        result = app._rebuild_bracket_data(2, "both", True)
        self.assertIsInstance(result, app.JSONResponse)
        self.assertEqual(result.status_code, 409)
        conn = self.get_db()
        self.assertIsNotNone(
            conn.execute("SELECT id FROM matches WHERE id = ?", (match_id,)).fetchone()
        )
        self.close_db(conn)

    def test_startup_schedule_rebuild_preserves_active_match_and_throws(self):
        self.add_players([("Five", "B"), ("Six", "B"), ("Seven", "B")])
        conn = self.get_db()
        conn.execute(
            """INSERT INTO matches
               (stage, poule, board, p1_name, p2_name, p1_score, status,
                match_started, current_turn)
               VALUES ('Poule', 'B', 1, 'Five', 'Six', 401, 'active', 1, 2)"""
        )
        match_id = conn.execute(
            "SELECT id FROM matches WHERE poule = 'B'"
        ).fetchone()["id"]
        conn.execute(
            """INSERT INTO throws
               (match_id, board, player_num, score, old_p1_score, old_p2_score,
                old_p1_legs, old_p2_legs, old_turn, old_status)
               VALUES (?, 1, 1, 100, 501, 501, 0, 0, 1, 'active')""",
            (match_id,),
        )
        conn.commit()

        app.rebuild_stale_fixed_poule_matches(conn)

        match = conn.execute(
            "SELECT status, p1_score, current_turn FROM matches WHERE id = ?",
            (match_id,),
        ).fetchone()
        throw_count = conn.execute(
            "SELECT COUNT(*) FROM throws WHERE match_id = ?", (match_id,)
        ).fetchone()[0]
        self.assertEqual(tuple(match), ("active", 401, 2))
        self.assertEqual(throw_count, 1)
        self.close_db(conn)

    def test_next_match_and_board_reassignment_cannot_detach_live_game(self):
        self.add_players([("One", "A"), ("Two", "A"), ("Three", "A")])
        conn = self.get_db()
        conn.execute(
            """INSERT INTO matches
               (stage, poule, board, p1_name, p2_name, p1_score, status,
                match_started, current_turn)
               VALUES ('Poule', 'A', 1, 'One', 'Two', 350, 'active', 1, 2)"""
        )
        match_id = conn.execute(
            "SELECT id FROM matches WHERE board = 1"
        ).fetchone()["id"]
        conn.execute(
            """INSERT INTO matches
               (stage, poule, board, p1_name, p2_name, status, match_started)
               VALUES ('Poule', 'A', 2, 'One', 'Three', 'active', 0)"""
        )
        conn.commit()
        self.close_db(conn)

        class Request:
            async def json(self):
                return {}

        next_result = asyncio.run(
            app._process_action(
                Request(),
                {"action": "NEXT_MATCH", "board": 1, "match_id": match_id},
            )
        )
        move_result = asyncio.run(
            app._process_action(
                Request(),
                {"action": "ASSIGN_BOARD", "match_id": match_id, "board": 2},
            )
        )
        self.assertEqual(next_result.status_code, 409)
        self.assertEqual(move_result.status_code, 409)

        conn = self.get_db()
        match = conn.execute(
            "SELECT board, p1_score, current_turn FROM matches WHERE id = ?",
            (match_id,),
        ).fetchone()
        self.assertEqual(tuple(match), (1, 350, 2))
        self.close_db(conn)

    def test_stale_score_submission_cannot_overwrite_saved_score(self):
        self.add_players([("One", "A"), ("Two", "A")])
        conn = self.get_db()
        conn.execute(
            """INSERT INTO matches
               (stage, poule, board, p1_name, p2_name, p1_score, p2_score,
                status, match_started, current_turn)
               VALUES ('Poule', 'A', 1, 'One', 'Two', 501, 501, 'active', 1, 1)"""
        )
        match_id = conn.execute(
            "SELECT id FROM matches WHERE p1_name = 'One'"
        ).fetchone()["id"]
        conn.commit()
        self.close_db(conn)

        class Request:
            async def json(self):
                return {}

        accepted = asyncio.run(
            app._process_action(
                Request(),
                {"action": "SCORE", "match_id": match_id, "player": 1, "score": 100},
            )
        )
        self.assertEqual(accepted, {"status": "ok", "action": "SCORE"})
        rejected = asyncio.run(
            app._process_action(
                Request(),
                {"action": "SCORE", "match_id": match_id, "player": 1, "score": 60},
            )
        )
        self.assertEqual(rejected.status_code, 409)

        conn = self.get_db()
        match = conn.execute(
            "SELECT p1_score, current_turn FROM matches WHERE id = ?", (match_id,)
        ).fetchone()
        throw_count = conn.execute(
            "SELECT COUNT(*) FROM throws WHERE match_id = ?", (match_id,)
        ).fetchone()[0]
        self.assertEqual(tuple(match), (401, 2))
        self.assertEqual(throw_count, 1)
        self.close_db(conn)

    def test_auto_assignment_resumes_started_match_without_resetting_turn_or_score(self):
        conn = self.get_db()
        conn.execute(
            """INSERT INTO matches
               (stage, poule, planned_board, p1_name, p2_name, p1_score, status,
                match_started, current_turn)
               VALUES ('Poule', 'A', 1, 'One', 'Two', 401, 'queued', 1, 2)"""
        )
        match_id = conn.execute(
            "SELECT id FROM matches WHERE status = 'queued'"
        ).fetchone()["id"]

        app.assign_next_matches_to_boards(conn)

        match = conn.execute(
            "SELECT board, status, match_started, p1_score, current_turn "
            "FROM matches WHERE id = ?",
            (match_id,),
        ).fetchone()
        self.assertEqual(tuple(match), (1, "active", 1, 401, 2))
        self.close_db(conn)

    def test_coalesced_broadcast_runs_again_for_updates_during_broadcast(self):
        class ProbeManager(app.ConnectionManager):
            def __init__(self):
                super().__init__()
                self.broadcast_count = 0

            async def broadcast(self):
                self.broadcast_count += 1
                if self.broadcast_count == 1:
                    self.schedule_broadcast()

        async def run_probe():
            manager = ProbeManager()
            manager.schedule_broadcast()
            await manager._broadcast_task
            return manager.broadcast_count

        self.assertEqual(asyncio.run(run_probe()), 2)


if __name__ == "__main__":
    unittest.main()
