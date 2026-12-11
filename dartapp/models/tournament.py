"""Tournament rules, standings, bracket progression, and live state."""

from functools import cmp_to_key
import asyncio
import json
import math

from fastapi import WebSocket, WebSocketDisconnect

from .database import (
    get_cached_full_state,
    get_db,
    get_paired_boards,
    init_db,
    invalidate_state_cache,
    set_request_tournament,
)

def normalize_existing_loser_brackets():
    conn = get_db()
    try:
        settings = conn.execute("SELECT tournament_mode, status FROM settings WHERE id = 1").fetchone()
        if not settings or settings["tournament_mode"] != "poules_knockout":
            return

        has_poule_matches = conn.execute(
            "SELECT 1 FROM matches WHERE stage = 'Poule' LIMIT 1"
        ).fetchone()
        if has_poule_matches:
            rebuild_stale_fixed_poule_matches(conn)
            rebalance_poule_schedule(conn)
            assign_match_writers(conn)
            conn.commit()

        loser_matches = conn.execute(
            "SELECT * FROM matches "
            "WHERE poule = 'Knockout' AND bracket_type IN ('verliezers', 'B') "
            "ORDER BY id"
        ).fetchall()
        if not loser_matches:
            return
        if any(match["status"] == "finished" for match in loser_matches):
            return

        has_wrong_placeholders = any(
            _is_bracket_placeholder(match["p1_name"])
            or _is_bracket_placeholder(match["p2_name"])
            for match in loser_matches
        )
        if not has_wrong_placeholders:
            return

        standings = calculate_standings(conn)
        real_losers = []
        qualified_names = set()
        qualification_settings = conn.execute(
            "SELECT qualified_per_poule, qualified_by_poule FROM settings WHERE id = 1"
        ).fetchone()
        qualification_by_poule = {}
        if qualification_settings and qualification_settings["qualified_by_poule"]:
            try:
                qualification_by_poule = json.loads(qualification_settings["qualified_by_poule"])
            except Exception:
                qualification_by_poule = {}
        default_qualified = max(
            1,
            int((qualification_settings and qualification_settings["qualified_per_poule"]) or 1),
        )
        for poule, ranked in standings.items():
            qualified_count = int(
                qualification_by_poule.get(str(poule),
                    qualification_by_poule.get(str(len(ranked)), default_qualified))
            )
            for index, player in enumerate(ranked):
                if index < qualified_count:
                    qualified_names.add(player["name"])
                else:
                    real_losers.append(player["name"])

        if len(real_losers) < 2:
            return

        loser_ids = [match["id"] for match in loser_matches]
        placeholders = ",".join("?" for _ in loser_ids)
        conn.execute(f"DELETE FROM throws WHERE match_id IN ({placeholders})", loser_ids)
        conn.execute(f"DELETE FROM matches WHERE id IN ({placeholders})", loser_ids)
        conn.commit()
        start_score_row = conn.execute("SELECT start_score FROM settings WHERE id = 1").fetchone()
        start_score = start_score_row["start_score"] if start_score_row else 501
        _build_linked_bracket(conn, real_losers, "verliezers", start_score)
        assign_match_writers(conn)
        conn.commit()
    finally:
        conn.close()

class ConnectionManager:
    def __init__(self):
        self.active_connections: list[tuple[WebSocket, int]] = []
        self._broadcast_task = None
        self._broadcast_revision = 0
        self._broadcast_lock = asyncio.Lock()

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append((websocket, set_request_tournament(websocket)))

    def disconnect(self, websocket: WebSocket):
        self.active_connections = [
            item for item in self.active_connections if item[0] is not websocket
        ]

    async def broadcast(self):
        async with self._broadcast_lock:
            tournament_ids = sorted({
                int(tournament_id)
                for _, tournament_id in list(self.active_connections)
            })
            if not tournament_ids:
                return
            computed = await asyncio.gather(*[
                asyncio.to_thread(self._get_tournament_state, tournament_id)
                for tournament_id in tournament_ids
            ])
            states = dict(zip(tournament_ids, computed))
            for connection, tournament_id in list(self.active_connections):
                try:
                    state = states.get(int(tournament_id))
                    if state is None:
                        continue
                    await connection.send_text(json.dumps({"type": "STATE_UPDATE", "data": state}))
                except (WebSocketDisconnect, RuntimeError, OSError):
                    self.disconnect(connection)

    def _get_tournament_state(self, tournament_id):
        invalidate_state_cache(tournament_id)
        return get_cached_full_state(tournament_id)

    def schedule_broadcast(self):
        self._broadcast_revision += 1
        if self._broadcast_task is None or self._broadcast_task.done():
            self._broadcast_task = asyncio.create_task(self._coalesced_broadcast())

    async def _coalesced_broadcast(self):
        while True:
            revision = self._broadcast_revision
            await asyncio.sleep(0.05)
            await self.broadcast()
            if revision == self._broadcast_revision:
                return

manager = ConnectionManager()

def assign_next_matches_to_boards(conn):
    c = conn.cursor()
    settings = c.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    board_ids = get_paired_boards(conn, settings["tournament_id"] if settings else None)
    
    for board_num in board_ids:
        active = c.execute("SELECT * FROM matches WHERE board = ? AND status IN ('active', 'finished')", (board_num,)).fetchone()
        if not active:
            # Poule matches are planned per board before the tournament starts.
            # This keeps a board on one poule until that poule's queue is empty.
            next_match = c.execute(
                "SELECT * FROM matches WHERE status = 'queued' AND planned_board = ? "
                "ORDER BY queue_order ASC, id ASC LIMIT 1",
                (board_num,)
            ).fetchone()
            if not next_match:
                next_match = c.execute(
                    "SELECT * FROM matches WHERE status = 'queued' AND planned_board IS NULL "
                    "ORDER BY queue_order ASC, id ASC LIMIT 1"
                ).fetchone()
            if next_match:
                c.execute(
                    "UPDATE matches SET board = ?, status = 'active', "
                    "match_started = CASE WHEN match_started = 1 THEN 1 ELSE 0 END, "
                    "bull_winner = CASE WHEN match_started = 1 THEN bull_winner ELSE NULL END, "
                    "leg_starter = CASE WHEN match_started = 1 THEN leg_starter ELSE NULL END, "
                    "current_turn = CASE WHEN match_started = 1 THEN current_turn ELSE 0 END "
                    "WHERE id = ?",
                    (board_num, next_match["id"]),
                )
    conn.commit()

def poule_best_of(player_count):
    """Pub Qualifier group format from the Darts Atlas guide."""
    return {4: 7, 5: 5, 6: 3}.get(player_count, 3)

def circle_round_robin_pairs(player_names):
    """Return one round-robin fixture per round using the circle method."""
    rotating = list(player_names)
    if len(rotating) % 2:
        rotating.append(None)
    rounds = []
    for round_num in range(len(rotating) - 1):
        fixtures = []
        half = len(rotating) // 2
        for pair_index in range(half):
            p1 = rotating[pair_index]
            p2 = rotating[-pair_index - 1]
            if p1 is not None and p2 is not None:
                fixtures.append((round_num + 1, p1, p2))
        rounds.append(fixtures)
        rotating = [rotating[0], rotating[-1]] + rotating[1:-1]
    return rounds

def fixed_poule_schedule(player_names):
    """Return the exact requested tournament director schedule for groups of 3-6."""
    size = len(player_names)
    if size not in (3, 4, 5, 6):
        return None
    if size == 3:
        slots = [(0, 1, 2), (1, 2, 0), (0, 2, 1)]
    elif size == 4:
        slots = [(0, 1, 2), (2, 3, 0), (1, 2, 3), (3, 0, 1),
                 (1, 3, 2), (0, 2, 3)]
    elif size == 5:
        slots = [(0, 1, 2), (3, 4, 0), (1, 2, 4), (0, 3, 1),
                 (2, 4, 3), (1, 3, 0), (0, 4, 2), (2, 3, 1),
                 (1, 4, 3), (0, 2, 4)]
    else:
        slots = [(0, 1, 2), (3, 4, 5), (0, 2, 1), (3, 5, 4),
                 (1, 2, 0), (4, 5, 3), (0, 3, 4), (1, 4, 5),
                 (2, 5, 3), (0, 4, 1), (1, 5, 2), (2, 3, 0),
                 (0, 5, 3), (1, 3, 4), (2, 4, 5)]
    return [
        (player_names[p1], player_names[p2], player_names[writer])
        for p1, p2, writer in slots
    ]

def rebuild_stale_fixed_poule_matches(conn):
    """Replace unfinished 3-6 player poule matches that do not match the fixed table."""
    c = conn.cursor()
    settings = c.execute(
        "SELECT start_score, legs_poule, tournament_id FROM settings WHERE id = 1"
    ).fetchone()
    if not settings:
        return

    poules = c.execute(
        "SELECT DISTINCT poule FROM matches WHERE stage = 'Poule' ORDER BY poule"
    ).fetchall()
    for poule_row in poules:
        poule = poule_row["poule"]
        players = [
            row["name"] for row in c.execute(
                "SELECT name FROM players WHERE poule = ? ORDER BY name COLLATE NOCASE",
                (poule,),
            ).fetchall()
        ]
        expected = fixed_poule_schedule(players)
        if not expected:
            continue

        existing = c.execute(
            "SELECT id, status, match_started, planned_board, p1_name, p2_name FROM matches "
            "WHERE stage = 'Poule' AND poule = ? ORDER BY queue_order, id",
            (poule,),
        ).fetchall()
        expected_pairs = [(p1, p2) for p1, p2, _ in expected]
        actual_pairs = [(row["p1_name"], row["p2_name"]) for row in existing]
        if actual_pairs == expected_pairs:
            continue
        if any(
            row["status"] in ("active", "finished") or row["match_started"]
            for row in existing
        ):
            continue
        if existing:
            placeholders = ",".join("?" for _ in existing)
            has_throws = c.execute(
                f"SELECT 1 FROM throws WHERE match_id IN ({placeholders}) LIMIT 1",
                [row["id"] for row in existing],
            ).fetchone()
            if has_throws:
                continue

        planned_board = existing[0]["planned_board"] if existing else None
        match_ids = [row["id"] for row in existing]
        if match_ids:
            placeholders = ",".join("?" for _ in match_ids)
            c.execute(
                f"DELETE FROM throws WHERE match_id IN ({placeholders})",
                match_ids,
            )
            c.execute(
                "DELETE FROM matches WHERE stage = 'Poule' AND poule = ?",
                (poule,),
            )

        best_of_row = c.execute(
            "SELECT best_of FROM poule_formats WHERE tournament_id = ? AND poule = ?",
            (settings["tournament_id"], poule),
        ).fetchone()
        best_of = best_of_row["best_of"] if best_of_row else (
            {4: 7, 5: 5, 6: 3}.get(len(players), 3)
        )
        for round_num, (p1, p2, _writer) in enumerate(expected, start=1):
            c.execute(
                """INSERT INTO matches
                   (stage, poule, board, planned_board, p1_name, p2_name,
                    p1_score, p2_score, best_of, status, round_num, queue_order)
                   VALUES ('Poule', ?, NULL, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
                (
                    poule,
                    planned_board,
                    p1,
                    p2,
                    settings["start_score"],
                    settings["start_score"],
                    best_of,
                    round_num,
                    round_num - 1,
                ),
            )
    conn.commit()

def rebalance_poule_schedule(conn):
    """Create a fair, interleaved round-robin order per poule and across boards."""
    c = conn.cursor()
    settings = c.execute("SELECT tournament_id FROM settings WHERE id = 1").fetchone()
    board_ids = get_paired_boards(conn, settings["tournament_id"] if settings else None)
    rows = c.execute(
        "SELECT id, poule, round_num, p1_name, p2_name "
        "FROM matches WHERE stage = 'Poule' "
        "ORDER BY poule, round_num, id"
    ).fetchall()
    poules = sorted({row["poule"] for row in rows}, key=lambda value: str(value))
    global_sequence = []

    for poule in poules:
        matches = [dict(row) for row in rows if row["poule"] == poule]
        poule_player_names = [
            row["name"] for row in c.execute(
                "SELECT name FROM players WHERE poule = ? ORDER BY name COLLATE NOCASE",
                (poule,),
            ).fetchall()
        ]
        fixed_schedule = fixed_poule_schedule(poule_player_names)
        if fixed_schedule:
            sequence = []
            for p1, p2, writer in fixed_schedule:
                match = next(
                    (
                        item for item in matches
                        if {item["p1_name"], item["p2_name"]} == {p1, p2}
                    ),
                    None,
                )
                if match:
                    sequence.append(match["id"])
            for match in matches:
                if match["id"] not in sequence:
                    sequence.append(match["id"])
            global_sequence.extend(sequence)
            continue

        sequence = []
        last_players = set()
        for round_num in sorted({match["round_num"] for match in matches}):
            remaining = [
                match for match in matches
                if match["round_num"] == round_num
            ]
            while remaining:
                candidates = sorted(
                    remaining,
                    key=lambda match: (
                        len({match["p1_name"], match["p2_name"]} & last_players),
                        match["id"],
                    ),
                )
                match = candidates[0]
                sequence.append(match["id"])
                last_players = {match["p1_name"], match["p2_name"]}
                remaining.remove(match)
        global_sequence.extend(sequence)

    if board_ids and len(poules) == len(board_ids):
        match_poule = {row["id"]: row["poule"] for row in rows}
        for poule_index, poule in enumerate(poules):
            poule_sequence = [
                match_id for match_id in global_sequence
                if match_poule[match_id] == poule
            ]
            for queue_order, match_id in enumerate(poule_sequence):
                c.execute(
                    "UPDATE matches SET queue_order = ?, planned_board = ? WHERE id = ?",
                    (queue_order, board_ids[poule_index], match_id),
                )
    else:
        for queue_order, match_id in enumerate(global_sequence):
            planned_board = (
                board_ids[queue_order % len(board_ids)] if board_ids else None
            )
            c.execute(
                "UPDATE matches SET queue_order = ?, planned_board = ? WHERE id = ?",
                (queue_order, planned_board, match_id),
            )
    conn.commit()

def _knockout_writer_candidate(match):
    """Return the player who must write the next knockout match."""
    if not match or not match["winner"]:
        return None
    p1, p2, winner = match["p1_name"], match["p2_name"], match["winner"]
    if "BYE" in (p1, p2):
        return winner
    return p2 if winner == p1 else p1

def assign_match_writers(conn):
    """Assign balanced poule writers and derive knockout writers from finished matches."""
    c = conn.cursor()
    player_rows = c.execute("SELECT name, poule FROM players ORDER BY name").fetchall()
    players = [row["name"] for row in player_rows]
    if not players:
        return

    c.execute(
        "UPDATE matches SET writer_name = NULL "
        "WHERE stage != 'Poule' AND writer_manual = 0"
    )

    matches = c.execute(
        "SELECT id, stage, poule, round_num, queue_order, p1_name, p2_name, writer_name, writer_manual FROM matches "
        "ORDER BY CASE WHEN stage = 'Poule' THEN 0 ELSE 1 END, poule, queue_order, round_num, id"
    ).fetchall()

    for match in matches:
        if match["stage"] != "Poule":
            predecessors = c.execute(
                "SELECT id, p1_name, p2_name, winner FROM matches "
                "WHERE next_match_id = ? OR loser_next_match_id = ? "
                "ORDER BY id",
                (match["id"], match["id"]),
            ).fetchall()
            ordered_predecessors = sorted(
                predecessors,
                key=lambda predecessor: (
                    0 if "BYE" in (predecessor["p1_name"], predecessor["p2_name"]) else 1,
                    predecessor["id"],
                ),
            )
            for predecessor in ordered_predecessors:
                writer = _knockout_writer_candidate(predecessor)
                if writer and not _is_bracket_placeholder(writer):
                    if not match["writer_manual"]:
                        c.execute(
                            "UPDATE matches SET writer_name = ? WHERE id = ?",
                            (writer, match["id"]),
                        )
                    break

    # Balance writers independently within each poule. A writer must come from
    # the same poule and may never be one of the two players in that match.
    poule_names = {}
    for row in player_rows:
        poule_names.setdefault(row["poule"], []).append(row["name"])

    for poule, poule_players in sorted(poule_names.items(), key=lambda item: str(item[0])):
        poule_matches = c.execute(
            "SELECT id, p1_name, p2_name, writer_name, writer_manual "
            "FROM matches WHERE stage = 'Poule' AND poule = ? "
            "ORDER BY queue_order ASC, id ASC",
            (poule,),
        ).fetchall()
        if not poule_matches:
            continue
        fixed_schedule = fixed_poule_schedule(poule_players)
        if fixed_schedule:
            for match in poule_matches:
                writer = None
                for p1, p2, scheduled_writer in fixed_schedule:
                    if {match["p1_name"], match["p2_name"]} == {p1, p2}:
                        writer = scheduled_writer
                        break
                if match["writer_manual"] and match["writer_name"] in poule_players:
                    writer = match["writer_name"]
                c.execute(
                    "UPDATE matches SET writer_name = ? WHERE id = ?",
                    (writer, match["id"]),
                )
            continue

        pool = len(poule_players)
        total_matches = len(poule_matches)
        base, remainder = divmod(total_matches, pool)
        maximum = base + (1 if remainder else 0)
        best_assignment = None

        if pool == 2:
            best_assignment = ["Wedstrijdleiding"] * total_matches
            for match, writer in zip(poule_matches, best_assignment):
                c.execute(
                    "UPDATE matches SET writer_name = ?, writer_manual = 0 WHERE id = ?",
                    (writer, match["id"]),
                )
            continue

        best_assignment = []
        used_counts = {name: 0 for name in poule_players}
        last_writer = None
        for match in poule_matches:
            blocked = {name for name in (match["p1_name"], match["p2_name"]) if name}
            manual_writer = (
                match["writer_name"]
                if match["writer_manual"]
                and match["writer_name"] in used_counts
                and match["writer_name"] not in blocked
                and match["writer_name"] != last_writer
                and used_counts[match["writer_name"]] < maximum
                else None
            )
            candidates = [
                name for name in poule_players
                if name not in blocked
                and name != last_writer
                and used_counts[name] < maximum
            ]
            candidates.sort(key=lambda name: (
                used_counts[name],
                name,
            ))
            writer = manual_writer or (candidates[0] if candidates else None)
            if writer:
                used_counts[writer] += 1
                last_writer = writer
            else:
                writer = "Wedstrijdleiding"
                last_writer = None
            best_assignment.append(writer)

        for match, writer in zip(poule_matches, best_assignment):
            c.execute(
                "UPDATE matches SET writer_name = ? WHERE id = ?",
                (writer, match["id"]),
            )
    conn.commit()

def calculate_standings(conn):
    c = conn.cursor()
    players = c.execute("SELECT * FROM players WHERE poule IS NOT NULL ORDER BY name").fetchall()
    standings = {}
    
    for p in players:
        poule = p["poule"]
        if poule not in standings:
            standings[poule] = []
        
        matches = c.execute(
            "SELECT * FROM matches "
            "WHERE stage = 'Poule' AND (p1_name = ? OR p2_name = ?) AND status = 'finished'",
            (p["name"], p["name"]),
        ).fetchall()
        wins = 0
        played = len(matches)
        legs_won = 0
        legs_lost = 0
        
        for m in matches:
            if m["winner"] == p["name"]:
                wins += 1
            if m["p1_name"] == p["name"]:
                legs_won += m["p1_legs"]
                legs_lost += m["p2_legs"]
            else:
                legs_won += m["p2_legs"]
                legs_lost += m["p1_legs"]
                
        standings[poule].append({
            "name": p["name"],
            "played": played,
            "wins": wins,
            "points": wins * 2,
            "diff": legs_won - legs_lost,
            "legs_won": legs_won
        })
        
    for poule in standings:
        poule_matches = c.execute("SELECT p1_name, p2_name, winner FROM matches WHERE poule = ? AND status = 'finished'", (poule,)).fetchall()
        h2h_winners = {}
        for m in poule_matches:
            if m["winner"]:
                h2h_winners[(m["p1_name"], m["p2_name"])] = m["winner"]
                h2h_winners[(m["p2_name"], m["p1_name"])] = m["winner"]
                
        def compare_players(a, b):
            if a["points"] != b["points"]:
                return -1 if a["points"] > b["points"] else 1
            if a["diff"] != b["diff"]:
                return -1 if a["diff"] > b["diff"] else 1
            
            winner = h2h_winners.get((a["name"], b["name"]))
            if winner == a["name"]:
                return -1
            elif winner == b["name"]:
                return 1
                
            if a["legs_won"] != b["legs_won"]:
                return -1 if a["legs_won"] > b["legs_won"] else 1
            return -1 if a["name"] < b["name"] else 1
            
        standings[poule].sort(key=cmp_to_key(compare_players))
    return {poule: standings[poule] for poule in sorted(standings)}

def _is_bracket_placeholder(name):
    return not name or name == "TBD" or name == "BYE" or name.startswith("Winnaar #") or name.startswith("Verliezer #")

def _refresh_bracket_match(conn, match_id):
    match = conn.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
    if not match or match["status"] == "finished":
        return
    p1, p2 = match["p1_name"], match["p2_name"]
    if p1 == "BYE" and p2 == "BYE":
        conn.execute("UPDATE matches SET status = 'finished', winner = NULL WHERE id = ?", (match_id,))
        if match["next_match_id"]:
            advance_winner_to_next_match(conn, match["next_match_id"], "BYE")
    elif p1 == "BYE" and not _is_bracket_placeholder(p2):
        conn.execute("UPDATE matches SET status = 'finished', winner = ? WHERE id = ?", (p2, match_id))
        if match["next_match_id"]:
            advance_winner_to_next_match(conn, match["next_match_id"], p2)
    elif p2 == "BYE" and not _is_bracket_placeholder(p1):
        conn.execute("UPDATE matches SET status = 'finished', winner = ? WHERE id = ?", (p1, match_id))
        if match["next_match_id"]:
            advance_winner_to_next_match(conn, match["next_match_id"], p1)
    elif not _is_bracket_placeholder(p1) and not _is_bracket_placeholder(p2):
        conn.execute("UPDATE matches SET status = 'queued' WHERE id = ?", (match_id,))

def advance_winner_to_next_match(conn, next_match_id, winner_name):
    if not next_match_id or not winner_name:
        return
    c = conn.cursor()
    next_m = c.execute("SELECT * FROM matches WHERE id = ?", (next_match_id,)).fetchone()
    if not next_m:
        return
    
    p1 = next_m["p1_name"]
    p2 = next_m["p2_name"]

    if winner_name != "BYE" and winner_name in (p1, p2):
        return
    future_p1 = p1 == "TBD" or p1.startswith(("Winnaar #", "Verliezer #"))
    future_p2 = p2 == "TBD" or p2.startswith(("Winnaar #", "Verliezer #"))
    if future_p1:
        c.execute("UPDATE matches SET p1_name = ? WHERE id = ?", (winner_name, next_match_id))
    elif future_p2:
        c.execute("UPDATE matches SET p2_name = ? WHERE id = ?", (winner_name, next_match_id))
    elif p1 == "BYE":
        c.execute("UPDATE matches SET p1_name = ? WHERE id = ?", (winner_name, next_match_id))
    elif p2 == "BYE":
        c.execute("UPDATE matches SET p2_name = ? WHERE id = ?", (winner_name, next_match_id))
    else:
        return
    _refresh_bracket_match(conn, next_match_id)
    conn.commit()

def restore_cleared_bye_from_previous_match(conn, target_match_id, side):
    target = conn.execute("SELECT * FROM matches WHERE id = ?", (target_match_id,)).fetchone()
    if not target:
        return

    predecessor = conn.execute(
        "SELECT * FROM matches "
        "WHERE next_match_id = ? AND status = 'finished' "
        "ORDER BY id ASC",
        (target_match_id,),
    ).fetchall()
    loser_predecessor = conn.execute(
        "SELECT * FROM matches "
        "WHERE loser_next_match_id = ? AND status = 'finished' "
        "ORDER BY id ASC",
        (target_match_id,),
    ).fetchall()

    source_match = predecessor[0] if side == "p1_name" and predecessor else (
        predecessor[1] if len(predecessor) > 1 else None
    )
    if not source_match:
        source_match = loser_predecessor[0] if side == "p1_name" and loser_predecessor else (
            loser_predecessor[1] if len(loser_predecessor) > 1 else None
        )

    if source_match:
        if source_match["id"] in [row["id"] for row in loser_predecessor]:
            name = source_match["p2_name"] if source_match["winner"] == source_match["p1_name"] else source_match["p1_name"]
        else:
            name = source_match["winner"]
        if name:
            conn.execute(
                f"UPDATE matches SET {side} = ? WHERE id = ?",
                (name, target_match_id),
            )

def advance_loser_to_next_match(conn, next_match_id, loser_name):
    if not next_match_id or not loser_name:
        return
    match = conn.execute("SELECT * FROM matches WHERE id = ?", (next_match_id,)).fetchone()
    if not match:
        return
    if match["p1_name"] not in ("BYE",) and _is_bracket_placeholder(match["p1_name"]):
        conn.execute("UPDATE matches SET p1_name = ? WHERE id = ?", (loser_name, next_match_id))
    elif match["p2_name"] not in ("BYE",) and _is_bracket_placeholder(match["p2_name"]):
        conn.execute("UPDATE matches SET p2_name = ? WHERE id = ?", (loser_name, next_match_id))
    target = conn.execute(
        "SELECT writer_manual FROM matches WHERE id = ?", (next_match_id,)
    ).fetchone()
    if target and not target["writer_manual"]:
        conn.execute(
            "UPDATE matches SET writer_name = ? WHERE id = ?",
            (loser_name, next_match_id),
        )
    _refresh_bracket_match(conn, next_match_id)
    conn.commit()

def advance_match_result(conn, match, winner_name):
    if not winner_name:
        return
    loser_name = match["p2_name"] if winner_name == match["p1_name"] else match["p1_name"]
    if match["next_match_id"]:
        advance_winner_to_next_match(conn, match["next_match_id"], winner_name)
        writer = winner_name if "BYE" in (match["p1_name"], match["p2_name"]) else loser_name
        bye_writer = conn.execute(
            "SELECT 1 FROM matches "
            "WHERE next_match_id = ? AND winner IS NOT NULL "
            "AND (p1_name = 'BYE' OR p2_name = 'BYE') "
            "AND id != ? "
            "LIMIT 1",
            (match["next_match_id"], match["id"]),
        ).fetchone()
        if writer and writer != "BYE" and not _is_bracket_placeholder(writer) and not bye_writer:
            target = conn.execute(
                "SELECT writer_manual FROM matches WHERE id = ?", (match["next_match_id"],)
            ).fetchone()
            if target and not target["writer_manual"]:
                conn.execute(
                    "UPDATE matches SET writer_name = ? WHERE id = ?",
                    (writer, match["next_match_id"]),
                )
    if match["loser_next_match_id"] and loser_name and loser_name != "BYE":
        advance_loser_to_next_match(conn, match["loser_next_match_id"], loser_name)

def _propagate_finished_bracket_matches(conn):
    """Resolve terminal BYE/winner placeholders after a bracket is linked."""
    for _ in range(32):
        changed = False
        matches = conn.execute(
            "SELECT * FROM matches WHERE stage != 'Poule' AND status = 'finished' "
            "AND next_match_id IS NOT NULL ORDER BY id"
        ).fetchall()
        for match in matches:
            value = match["winner"] or "BYE"
            placeholder = f"Winnaar #{match['id']}"
            target = conn.execute(
                "SELECT * FROM matches WHERE id = ? AND (p1_name = ? OR p2_name = ?)",
                (match["next_match_id"], placeholder, placeholder),
            ).fetchone()
            if target:
                advance_winner_to_next_match(conn, target["id"], value)
                changed = True
        if not changed:
            break

def build_custom_32_winners_bracket(conn, nr1s, nr2s, nr3s, start_score):
    c = conn.cursor()
    settings = c.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    legs_r16 = settings["legs_r16"]
    legs_r8 = settings["legs_r8"]
    legs_qf = settings["legs_qf"]
    legs_sf = settings["legs_sf"]
    legs_final = settings["legs_final"]
    
    playoff_pairs = [
        (nr2s[1], nr3s[3]), # B2 vs D3
        (nr2s[5], nr3s[7]), # F2 vs H3
        (nr2s[3], nr3s[1]), # D2 vs B3
        (nr2s[7], nr3s[5]), # H2 vs F3
        (nr2s[0], nr3s[2]), # A2 vs C3
        (nr2s[4], nr3s[6]), # E2 vs G3
        (nr2s[2], nr3s[0]), # C2 vs A3
        (nr2s[6], nr3s[4])  # G2 vs E3
    ]
    
    playoff_ids = []
    for p1, p2 in playoff_pairs:
        status = "queued" if p1 != "BYE" and p2 != "BYE" else "finished"
        winner = p1 if p2 == "BYE" else (p2 if p1 == "BYE" else None)
        c.execute('''INSERT INTO matches 
                     (stage, poule, p1_name, p2_name, p1_score, p2_score, best_of, status, round_num, bracket_type, winner) 
                     VALUES ('1/16 Finale', 'Knockout', ?, ?, ?, ?, ?, ?, 5, 'winnaars', ?)''',
                  (p1, p2, start_score, start_score, legs_r16, status, winner))
        playoff_ids.append(c.lastrowid)
        
    r8_seeds = [
        nr1s[0], # A1 vs winnaar B2/D3
        nr1s[4], # E1 vs winnaar F2/H3
        nr1s[2], # C1 vs winnaar D2/B3
        nr1s[6], # G1 vs winnaar H2/F3
        nr1s[1], # B1 vs winnaar A2/C3
        nr1s[5], # F1 vs winnaar E2/G3
        nr1s[3], # D1 vs winnaar C2/A3
        nr1s[7]  # H1 vs winnaar G2/E3
    ]
    
    r8_ids = []
    for i in range(8):
        p1 = r8_seeds[i]
        p2 = f"Winnaar #{playoff_ids[i]}"
        c.execute('''INSERT INTO matches 
                     (stage, poule, p1_name, p2_name, p1_score, p2_score, best_of, status, round_num, bracket_type) 
                     VALUES ('1/8 Finale', 'Knockout', ?, ?, ?, ?, ?, 'waiting', 4, 'winnaars')''',
                  (p1, p2, start_score, start_score, legs_r8))
        r8_id = c.lastrowid
        r8_ids.append(r8_id)
        c.execute("UPDATE matches SET next_match_id = ? WHERE id = ?", (r8_id, playoff_ids[i]))
        
    qf_ids = []
    for i in range(4):
        c.execute('''INSERT INTO matches 
                     (stage, poule, p1_name, p2_name, p1_score, p2_score, best_of, status, round_num, bracket_type) 
                     VALUES ('Kwartfinale', 'Knockout', ?, ?, ?, ?, ?, 'waiting', 3, 'winnaars')''',
                  (f"Winnaar #{r8_ids[i*2]}", f"Winnaar #{r8_ids[i*2+1]}", start_score, start_score, legs_qf))
        qf_id = c.lastrowid
        qf_ids.append(qf_id)
        c.execute("UPDATE matches SET next_match_id = ? WHERE id = ?", (qf_id, r8_ids[i*2]))
        c.execute("UPDATE matches SET next_match_id = ? WHERE id = ?", (qf_id, r8_ids[i*2+1]))
        
    sf_ids = []
    for i in range(2):
        c.execute('''INSERT INTO matches 
                     (stage, poule, p1_name, p2_name, p1_score, p2_score, best_of, status, round_num, bracket_type) 
                     VALUES ('Halve Finale', 'Knockout', ?, ?, ?, ?, ?, 'waiting', 2, 'winnaars')''',
                  (f"Winnaar #{qf_ids[i*2]}", f"Winnaar #{qf_ids[i*2+1]}", start_score, start_score, legs_sf))
        sf_id = c.lastrowid
        sf_ids.append(sf_id)
        c.execute("UPDATE matches SET next_match_id = ? WHERE id = ?", (sf_id, qf_ids[i*2]))
        c.execute("UPDATE matches SET next_match_id = ? WHERE id = ?", (sf_id, qf_ids[i*2+1]))
        
    c.execute('''INSERT INTO matches 
                 (stage, poule, p1_name, p2_name, p1_score, p2_score, best_of, status, round_num, bracket_type) 
                 VALUES ('Finale', 'Knockout', ?, ?, ?, ?, ?, 'waiting', 1, 'winnaars')''',
              (f"Winnaar #{sf_ids[0]}", f"Winnaar #{sf_ids[1]}", start_score, start_score, legs_final))
    final_id = c.lastrowid
    c.execute("UPDATE matches SET next_match_id = ? WHERE id = ?", (final_id, sf_ids[0]))
    c.execute("UPDATE matches SET next_match_id = ? WHERE id = ?", (final_id, sf_ids[1]))
    
    conn.commit()

def build_custom_32_losers_bracket(conn, nr4s, start_score):
    c = conn.cursor()
    settings = c.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    legs_qf = settings["legs_qf"]
    legs_sf = settings["legs_sf"]
    legs_final = settings["legs_final"]
    
    qf_pairs = [
        (nr4s[0], nr4s[4]), # A4 vs E4
        (nr4s[2], nr4s[6]), # C4 vs G4
        (nr4s[1], nr4s[5]), # B4 vs F4
        (nr4s[3], nr4s[7])  # D4 vs H4
    ]
    
    qf_ids = []
    for p1, p2 in qf_pairs:
        status = "queued" if p1 != "BYE" and p2 != "BYE" else "finished"
        winner = p1 if p2 == "BYE" else (p2 if p1 == "BYE" else None)
        c.execute('''INSERT INTO matches 
                     (stage, poule, p1_name, p2_name, p1_score, p2_score, best_of, status, round_num, bracket_type, winner) 
                     VALUES ('Kwartfinale', 'Knockout', ?, ?, ?, ?, ?, ?, 3, 'verliezers', ?)''',
                  (p1, p2, start_score, start_score, legs_qf, status, winner))
        qf_ids.append(c.lastrowid)
        
    sf_ids = []
    for i in range(2):
        c.execute('''INSERT INTO matches 
                     (stage, poule, p1_name, p2_name, p1_score, p2_score, best_of, status, round_num, bracket_type) 
                     VALUES ('Halve Finale', 'Knockout', ?, ?, ?, ?, ?, 'waiting', 2, 'verliezers')''',
                  (f"Winnaar #{qf_ids[i*2]}", f"Winnaar #{qf_ids[i*2+1]}", start_score, start_score, legs_sf))
        sf_id = c.lastrowid
        sf_ids.append(sf_id)
        c.execute("UPDATE matches SET next_match_id = ? WHERE id = ?", (sf_id, qf_ids[i*2]))
        c.execute("UPDATE matches SET next_match_id = ? WHERE id = ?", (sf_id, qf_ids[i*2+1]))
        
    c.execute('''INSERT INTO matches 
                 (stage, poule, p1_name, p2_name, p1_score, p2_score, best_of, status, round_num, bracket_type) 
                 VALUES ('Finale', 'Knockout', ?, ?, ?, ?, ?, 'waiting', 1, 'verliezers')''',
              (f"Winnaar #{sf_ids[0]}", f"Winnaar #{sf_ids[1]}", start_score, start_score, legs_final))
    final_id = c.lastrowid
    c.execute("UPDATE matches SET next_match_id = ? WHERE id = ?", (final_id, sf_ids[0]))
    c.execute("UPDATE matches SET next_match_id = ? WHERE id = ?", (final_id, sf_ids[1]))
    
    conn.commit()

def build_bracket_tree(conn, players, bracket_type, start_score):
    c = conn.cursor()
    settings = c.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    
    legs_config = {
        "1/32 Finale": settings["legs_r32"],
        "1/16 Finale": settings["legs_r16"],
        "1/8 Finale": settings["legs_r8"],
        "Kwartfinale": settings["legs_qf"],
        "Halve Finale": settings["legs_sf"],
        "Finale": settings["legs_final"]
    }
    
    num_players = len(players)
    if num_players < 2:
        return

    rounds_names = ["Finale", "Halve Finale", "Kwartfinale", "1/8 Finale", "1/16 Finale", "1/32 Finale"]
    levels = int(math.ceil(math.log2(num_players))) if num_players > 1 else 1

    current_level_matches = []
    for lvl in range(levels):
        round_name = rounds_names[lvl] if lvl < len(rounds_names) else f"Ronde {levels - lvl}"
        best_of_legs = legs_config.get(round_name, 5)
        
        num_matches_in_lvl = 2 ** lvl
        next_level_matches = []

        for m_idx in range(num_matches_in_lvl):
            parent_id = current_level_matches[m_idx // 2] if lvl > 0 else None

            if lvl == levels - 1:
                p1_idx = m_idx * 2
                p2_idx = m_idx * 2 + 1
                p1 = players[p1_idx] if p1_idx < len(players) else "BYE"
                p2 = players[p2_idx] if p2_idx < len(players) else "BYE"
                
                status = "queued"
                winner = None
                if p2 == "BYE":
                    status = "finished"
                    winner = p1
                elif p1 == "BYE":
                    status = "finished"
                    winner = p2

                c.execute('''INSERT INTO matches 
                             (stage, poule, p1_name, p2_name, p1_score, p2_score, best_of, status, next_match_id, round_num, bracket_type, winner) 
                             VALUES (?, 'Knockout', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                          (round_name, p1, p2, start_score, start_score, best_of_legs, status, parent_id, levels - lvl, bracket_type, winner))
                match_id = c.lastrowid
                conn.commit()

                if winner and parent_id:
                    advance_winner_to_next_match(conn, parent_id, winner)
            else:
                c.execute('''INSERT INTO matches 
                             (stage, poule, p1_name, p2_name, p1_score, p2_score, best_of, status, next_match_id, round_num, bracket_type) 
                             VALUES (?, 'Knockout', ?, ?, ?, ?, ?, 'waiting', ?, ?, ?)''',
                          (round_name, f"Winnaar #{m_idx*2 + 1}", f"Winnaar #{m_idx*2 + 2}", start_score, start_score, best_of_legs, parent_id, levels - lvl, bracket_type))
                match_id = c.lastrowid
                conn.commit()

            next_level_matches.append(match_id)
        current_level_matches = next_level_matches

def _standard_seed_order(size):
    """Return seed numbers in standard power-of-two bracket positions."""
    if size < 2:
        return [1]
    order = [1, 2]
    current = 2
    while current < size:
        next_size = current * 2
        order = [
            seed
            for existing_seed in order
            for seed in (existing_seed, next_size + 1 - existing_seed)
        ]
        current = next_size
    return order

def build_group_aware_bracket_slots(conn, players, rank_by_player=None):
    """Place rank groups into standard seed positions, with poule rivals separated."""
    if len(players) < 2:
        return list(players)

    bracket_size = 1
    while bracket_size < len(players):
        bracket_size *= 2
    seed_order = _standard_seed_order(bracket_size)

    player_poules = {
        row["name"]: row["poule"]
        for row in conn.execute(
            "SELECT name, poule FROM players WHERE name IN ({})".format(
                ",".join("?" for _ in players)
            ),
            players,
        ).fetchall()
    }

    ranked_names = {}
    for name in players:
        ranked_names.setdefault((rank_by_player or {}).get(name, 1), []).append(name)

    seed_to_name = {}
    next_seed = 1
    for rank in sorted(ranked_names):
        by_poule = {}
        for name in ranked_names[rank]:
            by_poule.setdefault(player_poules.get(name, ""), []).append(name)
        poules = sorted(by_poule)
        while any(by_poule[poule] for poule in poules):
            for poule in poules:
                if by_poule[poule]:
                    seed_to_name[next_seed] = by_poule[poule].pop(0)
                    next_seed += 1

    slots = ["BYE"] * bracket_size
    for seed_number, name in seed_to_name.items():
        slots[seed_order.index(seed_number)] = name
    return slots

def _knockout_stage(round_size):
    return {
        2: "Finale",
        4: "Halve Finale",
        8: "Kwartfinale",
        16: "1/8 Finale",
        32: "1/16 Finale",
        64: "1/32 Finale",
    }.get(round_size, f"Ronde {round_size}")

def _build_linked_bracket(conn, slots, bracket_type, start_score):
    if not slots or len(slots) < 2:
        return None, None
    settings = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    legs_by_size = {
        2: settings["legs_final"], 4: settings["legs_sf"],
        8: settings["legs_qf"], 16: settings["legs_r8"],
        32: settings["legs_r16"], 64: settings["legs_r32"],
    }
    size = 1
    while size < len(slots):
        size *= 2
    slots = list(slots) + ["BYE"] * (size - len(slots))
    rounds = []
    current_slots = slots
    while len(current_slots) >= 2:
        match_ids = []
        next_slots = []
        for index in range(0, len(current_slots), 2):
            p1, p2 = current_slots[index], current_slots[index + 1]
            if p1 == "BYE" and p2 == "BYE":
                next_slots.append("BYE")
            elif p1 == "BYE":
                next_slots.append(p2)
            elif p2 == "BYE":
                next_slots.append(p1)
            else:
                c = conn.execute(
                    """INSERT INTO matches
                       (stage, poule, p1_name, p2_name, p1_score, p2_score,
                        best_of, status, round_num, bracket_type)
                       VALUES (?, 'Knockout', ?, ?, ?, ?, ?, 'waiting', ?, ?)""",
                    (_knockout_stage(len(current_slots)), p1, p2, start_score, start_score,
                     legs_by_size.get(len(current_slots), settings["legs_final"]),
                     int(math.log2(len(current_slots))), bracket_type),
                )
                match_ids.append(c.lastrowid)
                next_slots.append(f"Winnaar #{c.lastrowid}")
        if match_ids:
            rounds.append(match_ids)
        current_slots = next_slots
        if len(current_slots) < 2:
            break
    for round_index in range(len(rounds) - 1):
        next_round = rounds[round_index + 1]
        for match_id in rounds[round_index]:
            placeholder = f"Winnaar #{match_id}"
            target = conn.execute(
                "SELECT id FROM matches "
                "WHERE id IN ({}) AND (p1_name = ? OR p2_name = ?) "
                "ORDER BY id LIMIT 1".format(
                    ",".join("?" for _ in next_round)
                ),
                (*next_round, placeholder, placeholder),
            ).fetchone()
            if target:
                conn.execute(
                    "UPDATE matches SET next_match_id = ? WHERE id = ?",
                    (target["id"], match_id),
                )
    for match_round in rounds:
        for match_id in match_round:
            _refresh_bracket_match(conn, match_id)
    if not rounds:
        return None, None
    return rounds[0], rounds[-1][0]

def _build_first_round(conn, slots, bracket_type, start_score):
    settings = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    size = 1
    while size < len(slots):
        size *= 2
    slots = list(slots) + ["BYE"] * (size - len(slots))
    ids = []
    for index in range(0, size, 2):
        p1, p2 = slots[index], slots[index + 1]
        if p1 == "BYE" and p2 == "BYE":
            continue
        if p1 == "BYE" or p2 == "BYE":
            continue
        cursor = conn.execute(
            """INSERT INTO matches
               (stage, poule, p1_name, p2_name, p1_score, p2_score,
                best_of, status, round_num, bracket_type)
               VALUES (?, 'Knockout', ?, ?, ?, ?, ?, 'waiting', ?, ?)""",
            (_knockout_stage(size), p1, p2, start_score, start_score,
             settings["legs_r16"], int(math.log2(size)), bracket_type),
        )
        ids.append(cursor.lastrowid)
    return ids

def build_manual_ab_bracket(conn, players, start_score, blank_first_round=False, bracket_size=None):
    """Build a first round and linked A/B rounds for manual draw editing."""
    if len(players) < 2:
        raise ValueError("Er zijn minimaal twee spelers nodig.")
    seeded = sorted([p for p in players if p["seed"] is not None], key=lambda p: (p["seed"], p["name"]))
    unseeded = [p for p in players if p["seed"] is None]
    if len({p["seed"] for p in seeded}) != len(seeded) or any(p["seed"] <= 0 for p in seeded):
        raise ValueError("Seednummers moeten uniek en positief zijn.")
    if seeded and {p["seed"] for p in seeded} != set(range(1, len(seeded) + 1)):
        raise ValueError("Gebruik doorlopende seednummers vanaf 1 tot en met het aantal seeds.")

    if bracket_size is None:
        bracket_size = 1
        while bracket_size < len(players):
            bracket_size *= 2
    if blank_first_round:
        a_slots = ["TBD"] * bracket_size
    else:
        seed_order = _standard_seed_order(bracket_size)
        seed_to_player = {
            p["seed"]: p["name"]
            for p in seeded
        }
        remaining = iter(unseeded)
        next_seed = len(seeded) + 1
        while next_seed <= len(players):
            player = next(remaining, None)
            if player:
                seed_to_player[next_seed] = player["name"]
            next_seed += 1
        a_slots = ["BYE"] * bracket_size
        for seed_number, name in seed_to_player.items():
            if seed_number <= bracket_size:
                position = seed_order.index(seed_number)
                a_slots[position] = name

    a_first_ids, _ = _build_linked_bracket(conn, a_slots, "A", start_score)

    b_slots = [f"Verliezer #{match_id}" for match_id in a_first_ids]
    b_ids, _ = _build_linked_bracket(conn, b_slots, "B", start_score)
    for index, a1_id in enumerate(a_first_ids):
        loser_match_id = b_ids[index // 2] if b_ids else None
        if loser_match_id:
            conn.execute(
                "UPDATE matches SET loser_next_match_id = ? WHERE id = ?",
                (loser_match_id, a1_id),
            )
    for match_id in a_first_ids:
        _refresh_bracket_match(conn, match_id)
    for match_id in b_ids:
        _refresh_bracket_match(conn, match_id)
    _propagate_finished_bracket_matches(conn)
    conn.commit()

def calculate_match_stats(conn, match_id, p1_name, p2_name):
    c = conn.cursor()
    m = c.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
    
    if m and m["is_manual"] == 1:
        return {
            "p1": {"avg": m["p1_avg"], "s180": m["p1_180s"], "s140": 0, "s100": 0, "hf": m["p1_hf"], "darts": 0},
            "p2": {"avg": m["p2_avg"], "s180": m["p2_180s"], "s140": 0, "s100": 0, "hf": m["p2_hf"], "darts": 0}
        }
        
    throws = c.execute("SELECT * FROM throws WHERE match_id = ? ORDER BY id ASC", (match_id,)).fetchall()
    
    def get_player_stats(p_num):
        p_throws = [t for t in throws if t["player_num"] == p_num]
        darts = sum((t["darts_used"] or 3) for t in p_throws)
        total_score = sum(t["score"] for t in p_throws)
        avg = round(total_score * 3 / darts, 1) if darts > 0 else 0.0
        s180 = sum(1 for t in p_throws if t["score"] == 180)
        s140 = sum(1 for t in p_throws if 140 <= t["score"] < 180)
        s100 = sum(1 for t in p_throws if 100 <= t["score"] < 140)
        
        checkouts = []
        for t in p_throws:
            old_s = t["old_p1_score"] if p_num == 1 else t["old_p2_score"]
            if old_s == t["score"] and old_s <= 170:
                checkouts.append(t["score"])
        hf = max(checkouts) if checkouts else 0
        return {"avg": avg, "s180": s180, "s140": s140, "s100": s100, "hf": hf, "darts": darts}
    
    return {"p1": get_player_stats(1), "p2": get_player_stats(2)}

def get_live_turns(conn, match):
    throws = conn.execute(
        """SELECT id, player_num, score, old_p1_score, old_p2_score,
                  old_p1_legs, old_p2_legs
           FROM throws WHERE match_id = ? ORDER BY id ASC""",
        (match["id"],),
    ).fetchall()
    current_leg_throws = [
        throw for throw in throws
        if throw["old_p1_legs"] == match["p1_legs"]
        and throw["old_p2_legs"] == match["p2_legs"]
    ]
    turns = []
    for index, throw in enumerate(current_leg_throws):
        next_same_player = next(
            (candidate for candidate in current_leg_throws[index + 1:]
             if candidate["player_num"] == throw["player_num"]),
            None,
        )
        if next_same_player:
            remaining = (
                next_same_player["old_p1_score"]
                if throw["player_num"] == 1
                else next_same_player["old_p2_score"]
            )
        else:
            remaining = match["p1_score"] if throw["player_num"] == 1 else match["p2_score"]
        turns.append({
            "id": throw["id"],
            "player_num": throw["player_num"],
            "player_name": match["p1_name"] if throw["player_num"] == 1 else match["p2_name"],
            "score": throw["score"],
            "remaining": remaining,
        })
    return turns

def calculate_hall_of_fame(conn):
    c = conn.cursor()
    players = [r["name"] for r in c.execute("SELECT name FROM players").fetchall()]
    all_throws = c.execute("SELECT * FROM throws").fetchall()
    matches = c.execute("SELECT * FROM matches").fetchall()
    
    match_map = {m["id"]: (m["p1_name"], m["p2_name"]) for m in matches}
    stats_map = {p: {"name": p, "total_score": 0, "total_darts": 0, "best_avg": 0.0, "s180": 0, "hf": 0} for p in players}
    
    for t in all_throws:
        m_id = t["match_id"]
        if m_id not in match_map:
            continue
        p1_name, p2_name = match_map[m_id]
        player_name = p1_name if t["player_num"] == 1 else p2_name
        
        if player_name in stats_map:
            s = t["score"]
            stats_map[player_name]["total_score"] += s
            stats_map[player_name]["total_darts"] += t["darts_used"] or 3
            if s == 180:
                stats_map[player_name]["s180"] += 1
            
            old_s = t["old_p1_score"] if t["player_num"] == 1 else t["old_p2_score"]
            if old_s == s and old_s <= 170:
                if s > stats_map[player_name]["hf"]:
                    stats_map[player_name]["hf"] = s
                    
    for m in matches:
        if m["is_manual"] == 1:
            p1 = m["p1_name"]
            p2 = m["p2_name"]
            if p1 in stats_map:
                stats_map[p1]["best_avg"] = max(stats_map[p1]["best_avg"], float(m["p1_avg"] or 0))
                stats_map[p1]["s180"] += m["p1_180s"]
                if m["p1_hf"] > stats_map[p1]["hf"]: stats_map[p1]["hf"] = m["p1_hf"]
            if p2 in stats_map:
                stats_map[p2]["best_avg"] = max(stats_map[p2]["best_avg"], float(m["p2_avg"] or 0))
                stats_map[p2]["s180"] += m["p2_180s"]
                if m["p2_hf"] > stats_map[p2]["hf"]: stats_map[p2]["hf"] = m["p2_hf"]
        else:
            match_stats = calculate_match_stats(conn, m["id"], m["p1_name"], m["p2_name"])
            p1 = m["p1_name"]
            p2 = m["p2_name"]
            if p1 in stats_map:
                stats_map[p1]["best_avg"] = max(stats_map[p1]["best_avg"], float(match_stats["p1"]["avg"] or 0))
            if p2 in stats_map:
                stats_map[p2]["best_avg"] = max(stats_map[p2]["best_avg"], float(match_stats["p2"]["avg"] or 0))
                    
    results = []
    for p, d in stats_map.items():
        results.append({
            "name": p,
            "avg": round(d["best_avg"], 1),
            "s180": d["s180"],
            "hf": d["hf"]
        })
        
    by_avg = sorted(results, key=lambda x: (-x["avg"], x["name"]))
    by_180s = sorted(results, key=lambda x: (-x["s180"], -x["avg"], x["name"]))
    by_hf = sorted(results, key=lambda x: (-x["hf"], -x["avg"], x["name"]))
    
    return {"by_avg": by_avg, "by_180s": by_180s, "by_hf": by_hf}

def _get_state_board_ids(conn, tournament_id, settings, matches):
    paired_board_ids = get_paired_boards(conn, tournament_id)
    visible_board_ids = set(paired_board_ids)
    if not paired_board_ids and settings.get("status") in ("poules", "knockout"):
        try:
            legacy_board_count = max(0, int(settings.get("num_boards") or 0))
        except (TypeError, ValueError):
            legacy_board_count = 0
        visible_board_ids.update(range(1, legacy_board_count + 1))
    for match in matches:
        if (
            match.get("status") == "active"
            and match.get("match_started")
            and match.get("board") is not None
        ):
            visible_board_ids.add(int(match["board"]))
    return paired_board_ids, sorted(visible_board_ids)


def get_full_state():
    try:
        conn = get_db()
        c = conn.cursor()
        settings_row = c.execute("SELECT * FROM settings WHERE id = 1").fetchone()
        if not settings_row:
            conn.close()
            return {
                "settings": {},
                "players": [],
                "matches": [],
                "standings": {},
                "hof": {"by_avg": [], "by_180s": [], "by_hf": []},
            }
        settings = dict(settings_row)
        tournament = c.execute(
            "SELECT id, name, main_name, season FROM tournaments WHERE id = ?",
            (settings.get("tournament_id"),),
        ).fetchone()
        tournament = dict(tournament) if tournament else {
            "id": settings.get("tournament_id"), "name": settings.get("name") or "Toernooi",
            "main_name": None, "season": None,
        }
        players = [dict(r) for r in c.execute("SELECT * FROM players ORDER BY name").fetchall()]
        assign_match_writers(conn)
        
        matches = []
        for r in c.execute("SELECT * FROM matches ORDER BY id").fetchall():
            m = dict(r)
            if m["status"] in ("active", "finished"):
                m["stats"] = calculate_match_stats(conn, m["id"], m["p1_name"], m["p2_name"])
            if m["status"] == "active":
                last_throw = c.execute(
                    "SELECT player_num, score FROM throws WHERE match_id = ? ORDER BY id DESC LIMIT 1",
                    (m["id"],),
                ).fetchone()
                m["last_throw"] = dict(last_throw) if last_throw else None
                m["turns"] = get_live_turns(conn, m)
            matches.append(m)
            
        standings = calculate_standings(conn)
        hof = calculate_hall_of_fame(conn)
        qualified_names = set()
        knockout_preview = c.execute(
            "SELECT p1_name, p2_name FROM matches "
            "WHERE poule = 'Knockout' AND bracket_type = 'winnaars'"
        ).fetchall()
        for row in knockout_preview:
            for name in (row["p1_name"], row["p2_name"]):
                if name and name not in ("TBD", "BYE") and not name.startswith(("Winnaar #", "Verliezer #")):
                    qualified_names.add(name)
        if not qualified_names:
            qualified_per_poule = settings.get("qualified_per_poule")
            qualification_by_size = {}
            if settings.get("qualified_by_poule"):
                try:
                    qualification_by_size = json.loads(settings["qualified_by_poule"])
                except (json.JSONDecodeError, TypeError):
                    qualification_by_size = {}
            if qualified_per_poule or qualification_by_size:
                qualified_per_poule = max(1, int(qualified_per_poule or 1))
                for poule, poule_standings in standings.items():
                    qualified_count = int(
                        qualification_by_size.get(
                            str(poule),
                            qualification_by_size.get(str(len(poule_standings)), qualified_per_poule)
                        )
                    )
                    for player in poule_standings[:qualified_count]:
                        qualified_names.add(player["name"])
        poule_formats = {
            row["poule"]: row["best_of"]
            for row in c.execute(
                "SELECT poule, best_of FROM poule_formats WHERE tournament_id = ?",
                (settings.get("tournament_id"),),
            ).fetchall()
        }
        board_ids, visible_board_ids = _get_state_board_ids(
            conn, settings.get("tournament_id"), settings, matches
        )
        settings["num_boards"] = len(board_ids)
        settings["boards"] = board_ids
        conn.close()
        return {
            "settings": settings, "players": players, "matches": matches,
            "standings": standings, "hof": hof,
            "boards": visible_board_ids,
            "poule_formats": poule_formats,
            "qualified_names": sorted(qualified_names),
            "tournament_id": settings.get("tournament_id"),
            "tournament": tournament,
        }
    except Exception as e:
        init_db()
        conn = get_db()
        c = conn.cursor()
        settings = dict(c.execute("SELECT * FROM settings WHERE id = 1").fetchone())
        tournament = c.execute(
            "SELECT id, name, main_name, season FROM tournaments WHERE id = ?",
            (settings.get("tournament_id"),),
        ).fetchone()
        tournament = dict(tournament) if tournament else {
            "id": settings.get("tournament_id"), "name": settings.get("name") or "Toernooi",
            "main_name": None, "season": None,
        }
        players = [dict(r) for r in c.execute("SELECT * FROM players ORDER BY name").fetchall()]
        assign_match_writers(conn)
        matches = []
        for r in c.execute("SELECT * FROM matches ORDER BY id").fetchall():
            m = dict(r)
            if m["board"] is not None and m["status"] in ("active", "finished"):
                m["stats"] = calculate_match_stats(conn, m["id"], m["p1_name"], m["p2_name"])
            if m["status"] == "active":
                last_throw = c.execute(
                    "SELECT player_num, score FROM throws WHERE match_id = ? ORDER BY id DESC LIMIT 1",
                    (m["id"],),
                ).fetchone()
                m["last_throw"] = dict(last_throw) if last_throw else None
                m["turns"] = get_live_turns(conn, m)
            matches.append(m)
        standings = calculate_standings(conn)
        hof = calculate_hall_of_fame(conn)
        qualified_names = set()
        knockout_preview = c.execute(
            "SELECT p1_name, p2_name FROM matches "
            "WHERE poule = 'Knockout' AND bracket_type = 'winnaars'"
        ).fetchall()
        for row in knockout_preview:
            for name in (row["p1_name"], row["p2_name"]):
                if name and name not in ("TBD", "BYE") and not name.startswith(("Winnaar #", "Verliezer #")):
                    qualified_names.add(name)
        if not qualified_names:
            qualified_per_poule = settings.get("qualified_per_poule")
            qualification_by_size = {}
            if settings.get("qualified_by_poule"):
                try:
                    qualification_by_size = json.loads(settings["qualified_by_poule"])
                except (json.JSONDecodeError, TypeError):
                    qualification_by_size = {}
            if qualified_per_poule or qualification_by_size:
                qualified_per_poule = max(1, int(qualified_per_poule or 1))
                for poule, poule_standings in standings.items():
                    qualified_count = int(
                        qualification_by_size.get(
                            str(poule),
                            qualification_by_size.get(str(len(poule_standings)), qualified_per_poule)
                        )
                    )
                    for player in poule_standings[:qualified_count]:
                        qualified_names.add(player["name"])
        poule_formats = {
            row["poule"]: row["best_of"]
            for row in c.execute(
                "SELECT poule, best_of FROM poule_formats WHERE tournament_id = ?",
                (settings.get("tournament_id"),),
            ).fetchall()
        }
        board_ids, visible_board_ids = _get_state_board_ids(
            conn, settings.get("tournament_id"), settings, matches
        )
        settings["num_boards"] = len(board_ids)
        settings["boards"] = board_ids
        conn.close()
        return {
            "settings": settings, "players": players, "matches": matches,
            "standings": standings, "hof": hof,
            "boards": visible_board_ids,
            "poule_formats": poule_formats,
            "qualified_names": sorted(qualified_names),
            "tournament_id": settings.get("tournament_id"),
            "tournament": tournament,
        }
