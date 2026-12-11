import asyncio
import json
import random
import sqlite3
import time

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from ..models.database import (
    get_db,
    get_paired_boards,
    get_tablet_pairing_for_request,
    invalidate_state_cache,
    mutation_lock,
    payload_int,
    request_tournament_id,
    require_permission,
    has_board_access,
    current_user,
)
from ..models.tournament import (
    _is_bracket_placeholder,
    _refresh_bracket_match,
    advance_match_result,
    assign_match_writers,
    assign_next_matches_to_boards,
    get_full_state,
    manager,
    restore_cleared_bye_from_previous_match,
)
from ..services.audit import record_audit_event
from ..services.matches import override_match_result as override_match_result_service

router = APIRouter()

BOARD_TOKEN_ACTIONS = {
    "START_MATCH",
    "SET_BULL_WINNER",
    "CONFIRM_CHECKOUT",
    "SCORE",
    "ASSIGN_BOARD",
    "NEXT_MATCH",
    "SWITCH_TURN",
    "UNDO",
}

@router.post("/api/update-match-draw")
async def update_match_draw(request: Request):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    data = await request.json()
    conn = get_db()
    match_id = int(data["match_id"])
    match = conn.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
    settings = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    if not match:
        conn.close()
        return JSONResponse({"error": "Wedstrijd niet gevonden."}, status_code=404)
    if match["status"] == "finished":
        conn.close()
        return JSONResponse({"error": "Een gespeelde wedstrijd kan niet meer worden gewijzigd."}, status_code=409)

    before_match = dict(match)
    actor = current_user(request, conn)
    p1_name = str(data.get("p1_name") or "").strip()
    p2_name = str(data.get("p2_name") or "").strip()
    p1_name = "TBD" if p1_name in ("", "TBD") else p1_name
    p2_name = "TBD" if p2_name in ("", "TBD") else p2_name
    allowed_placeholders = {"BYE", "TBD"}
    player_names = {
        row["name"] for row in conn.execute("SELECT name FROM players").fetchall()
    }
    for name in (p1_name, p2_name):
        if name not in player_names and name not in allowed_placeholders and not _is_bracket_placeholder(name):
            conn.close()
            return JSONResponse({"error": "Ongeldige speler voor deze loting."}, status_code=400)
    if p1_name == p2_name and p1_name not in allowed_placeholders:
        conn.close()
        return JSONResponse({"error": "Een speler kan niet tegen zichzelf worden geloot."}, status_code=400)
    bracket_rows = conn.execute(
        "SELECT id, p1_name, p2_name FROM matches "
        "WHERE poule = 'Knockout' AND status != 'finished'"
    ).fetchall()
    proposed = {}
    for row in bracket_rows:
        names = [p1_name if row["id"] == match_id else row["p1_name"],
                 p2_name if row["id"] == match_id else row["p2_name"]]
        for name in names:
            if name in player_names:
                proposed[name] = proposed.get(name, 0) + 1
    duplicates = [name for name, count in proposed.items() if count > 1]
    if duplicates:
        conn.close()
        return JSONResponse({
            "error": f"{duplicates[0]} komt meer dan één keer in de bracket voor."
        }, status_code=400)
    old_names = (match["p1_name"], match["p2_name"])
    eligible = conn.execute(
        "SELECT id, p1_name, p2_name FROM matches "
        "WHERE status IN ('queued', 'waiting') AND status != 'finished'"
    ).fetchall()
    replacements = {p1_name: old_names[0], p2_name: old_names[1]}
    for other in eligible:
        if other["id"] == match_id:
            continue
        values = [replacements.get(other["p1_name"], other["p1_name"]),
                  replacements.get(other["p2_name"], other["p2_name"])]
        if values != [other["p1_name"], other["p2_name"]]:
            conn.execute(
                "UPDATE matches SET p1_name = ?, p2_name = ? WHERE id = ?",
                (values[0], values[1], other["id"]),
            )
    conn.execute("DELETE FROM throws WHERE match_id = ?", (match_id,))
    conn.execute(
        """UPDATE matches
           SET p1_name = ?, p2_name = ?, p1_score = ?, p2_score = ?,
               p1_legs = 0, p2_legs = 0, winner = NULL, board = NULL,
               planned_board = NULL, status = 'waiting', queue_order = 0,
               current_turn = 1, match_started = 0, bull_winner = NULL,
               leg_starter = NULL, pending_checkout_player = NULL,
               pending_checkout_throw_id = NULL, p1_avg = 0.0, p2_avg = 0.0,
               p1_180s = 0, p2_180s = 0, p1_hf = 0, p2_hf = 0
           WHERE id = ?""",
        (p1_name, p2_name, settings["start_score"], settings["start_score"], match_id),
    )
    if old_names[0] == "BYE" and p1_name == "TBD":
        restore_cleared_bye_from_previous_match(conn, match_id, "p1_name")
    if old_names[1] == "BYE" and p2_name == "TBD":
        restore_cleared_bye_from_previous_match(conn, match_id, "p2_name")
    _refresh_bracket_match(conn, match_id)
    after_match = dict(conn.execute(
        "SELECT * FROM matches WHERE id = ?", (match_id,)
    ).fetchone())
    record_audit_event(
        conn,
        request_tournament_id.get(),
        actor["id"] if actor else None,
        "match.draw_updated",
        "match",
        match_id,
        before=before_match,
        after=after_match,
    )
    conn.commit()
    if settings["status"] != "setup":
        assign_next_matches_to_boards(conn)
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/match-override")
async def override_match_result(request: Request):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    data = await request.json()
    conn = get_db()
    match_id = int(data["match_id"])
    m = conn.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
    if not m:
        conn.close()
        return {"error": "Match niet gevonden"}
    actor = current_user(request, conn)
    override_match_result_service(
        conn,
        m,
        data,
        request_tournament_id.get(),
        actor["id"] if actor else None,
    )
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/assign-boards")
async def assign_boards_endpoint(request: Request):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    conn = get_db()
    assign_next_matches_to_boards(conn)
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/simulate-poules")
async def simulate_poules(request: Request, seed: int | None = None):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    rng = _simulation_rng(seed)
    conn = get_db()
    c = conn.cursor()
    open_matches = c.execute("SELECT * FROM matches WHERE status IN ('active', 'queued') AND poule != 'Knockout'").fetchall()
    for m in open_matches:
        winner = rng.choice([m["p1_name"], m["p2_name"]])
        legs_needed = (m["best_of"] // 2) + 1
        loser_legs = rng.randint(0, legs_needed - 1)
        p1_legs = legs_needed if winner == m["p1_name"] else loser_legs
        p2_legs = legs_needed if winner == m["p2_name"] else loser_legs
        c.execute("UPDATE matches SET p1_legs=?, p2_legs=?, p1_score=0, p2_score=0, status='finished', winner=?, board=NULL WHERE id=?",
                  (p1_legs, p2_legs, winner, m["id"]))
    conn.commit()
    assign_next_matches_to_boards(conn)
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/simulate-knockout-round")
async def simulate_knockout_round(request: Request, seed: int | None = None):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    rng = _simulation_rng(seed)
    conn = get_db()
    c = conn.cursor()
    active_matches = c.execute("SELECT * FROM matches WHERE status = 'active' AND poule = 'Knockout'").fetchall()
    for m in active_matches:
        winner = rng.choice([m["p1_name"], m["p2_name"]])
        legs_needed = (m["best_of"] // 2) + 1
        loser_legs = rng.randint(0, legs_needed - 1)
        p1_legs = legs_needed if winner == m["p1_name"] else loser_legs
        p2_legs = legs_needed if winner == m["p2_name"] else loser_legs
        c.execute("UPDATE matches SET p1_legs=?, p2_legs=?, p1_score=0, p2_score=0, status='finished', winner=?, board=NULL WHERE id=?",
                  (p1_legs, p2_legs, winner, m["id"]))
        conn.commit()
        advance_match_result(conn, m, winner)
    assign_next_matches_to_boards(conn)
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/simulate-tournament")
async def simulate_tournament(request: Request, seed: int | None = None):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    tournament_id = request_tournament_id.get()
    result = await asyncio.to_thread(
        _simulate_tournament,
        tournament_id,
        _simulation_rng(seed),
    )
    if isinstance(result, JSONResponse):
        return result
    invalidate_state_cache(request_tournament_id.get())
    await manager.broadcast()
    return result

def _simulation_rng(seed):
    return random.Random(seed) if seed is not None else random

def _simulate_tournament(tournament_id, rng=None):
    rng = rng or random
    token = request_tournament_id.set(tournament_id)
    try:
        with mutation_lock:
            conn = get_db()
            c = conn.cursor()
            open_poule_matches = c.execute(
                "SELECT * FROM matches WHERE status IN ('active', 'queued') AND poule != 'Knockout'"
            ).fetchall()
            for m in open_poule_matches:
                winner = rng.choice([m["p1_name"], m["p2_name"]])
                legs_needed = (m["best_of"] // 2) + 1
                loser_legs = rng.randint(0, legs_needed - 1)
                p1_legs = legs_needed if winner == m["p1_name"] else loser_legs
                p2_legs = legs_needed if winner == m["p2_name"] else loser_legs
                c.execute(
                    "UPDATE matches SET p1_legs=?, p2_legs=?, p1_score=0, p2_score=0, "
                    "status='finished', winner=?, board=NULL WHERE id=?",
                    (p1_legs, p2_legs, winner, m["id"]),
                )
            conn.commit()
            settings = c.execute("SELECT * FROM settings WHERE id = 1").fetchone()
            if settings["status"] == "poules":
                unfinished = c.execute(
                    "SELECT COUNT(*) FROM matches WHERE stage = 'Poule' AND status != 'finished'"
                ).fetchone()[0]
                if unfinished:
                    conn.close()
                    return JSONResponse(
                        {"error": "Alle poulewedstrijden moeten eerst zijn uitgespeeld."},
                        status_code=400,
                    )
                conn.execute("UPDATE settings SET status = 'knockout' WHERE id = 1")
                conn.execute(
                    "UPDATE tournaments SET status = 'knockout', updated_at = ? WHERE id = ?",
                    (int(time.time()), settings["tournament_id"]),
                )
                conn.commit()

            knockout_match_count = c.execute(
                "SELECT COUNT(*) FROM matches WHERE poule = 'Knockout'"
            ).fetchone()[0]
            max_rounds = max(1, knockout_match_count + 2)
            completed_round = 0
            for _ in range(max_rounds):
                assign_next_matches_to_boards(conn)
                active_matches = c.execute(
                    "SELECT * FROM matches WHERE status = 'active' AND poule = 'Knockout'"
                ).fetchall()
                if not active_matches:
                    remaining = c.execute(
                        "SELECT COUNT(*) FROM matches "
                        "WHERE poule = 'Knockout' AND status IN ('queued', 'waiting', 'active')"
                    ).fetchone()[0]
                    if remaining == 0:
                        break
                    if completed_round >= max_rounds:
                        conn.close()
                        return JSONResponse(
                            {"error": "De knock-outronde kon niet binnen de veilige limiet worden doorgeladen."},
                            status_code=409,
                        )
                before_finished = c.execute(
                    "SELECT COUNT(*) FROM matches WHERE poule = 'Knockout' AND status = 'finished'"
                ).fetchone()[0]
                for m in active_matches:
                    winner = rng.choice([m["p1_name"], m["p2_name"]])
                    legs_needed = (m["best_of"] // 2) + 1
                    loser_legs = rng.randint(0, legs_needed - 1)
                    p1_legs = legs_needed if winner == m["p1_name"] else loser_legs
                    p2_legs = legs_needed if winner == m["p2_name"] else loser_legs
                    c.execute(
                        "UPDATE matches SET p1_legs=?, p2_legs=?, p1_score=0, p2_score=0, "
                        "status='finished', winner=?, board=NULL WHERE id=?",
                        (p1_legs, p2_legs, winner, m["id"]),
                    )
                    conn.commit()
                    advance_match_result(conn, m, winner)
                after_finished = c.execute(
                    "SELECT COUNT(*) FROM matches WHERE poule = 'Knockout' AND status = 'finished'"
                ).fetchone()[0]
                if after_finished == before_finished:
                    conn.close()
                    return JSONResponse(
                        {"error": "De knock-outronde kwam niet verder. Controleer de bracket-linking."},
                        status_code=409,
                    )
                completed_round += 1

            assign_next_matches_to_boards(conn)
            conn.commit()
            conn.close()
            return {"status": "ok"}
    finally:
        request_tournament_id.reset(token)

@router.post("/api/action")
async def process_action(request: Request):
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"error": "Ongeldige JSON-aanvraag."}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "Ongeldige actie-aanvraag."}, status_code=400)
    action = str(payload.get("action") or "").strip()
    if not action:
        return JSONResponse({"error": "Actie ontbreekt."}, status_code=400)
    query_params = getattr(request, "query_params", {})
    query_value = query_params.get("tournament_id") or query_params.get("tournament")
    try:
        query_tournament_id = int(query_value) if query_value is not None else None
        payload_tournament_id = (
            payload_int(payload, "tournament_id", minimum=1)
            if payload.get("tournament_id") is not None else None
        )
    except (TypeError, ValueError) as error:
        return JSONResponse({"error": str(error)}, status_code=400)
    if query_tournament_id is not None and query_tournament_id < 1:
        return JSONResponse({"error": "tournament_id moet positief zijn."}, status_code=400)
    if (
        query_tournament_id is not None
        and payload_tournament_id is not None
        and query_tournament_id != payload_tournament_id
    ):
        return JSONResponse(
            {"error": "De toernooi-ID in de URL en aanvraag komen niet overeen."},
            status_code=400,
        )

    tournament_id = payload_tournament_id or query_tournament_id or request_tournament_id.get()
    if tournament_id is None:
        return JSONResponse({"error": "Toernooi niet gevonden."}, status_code=404)
    token = request_tournament_id.set(int(tournament_id))
    try:
        access = (
            "manager" if require_permission(request, "can_tournament")
            else "board" if has_board_access(request)
            else None
        )
        if not access:
            return JSONResponse(
                {"error": "Een geldig toernooibeheerdersaccount of scorebord-token is vereist."},
                status_code=403,
            )
        if access == "board" and action not in BOARD_TOKEN_ACTIONS:
            return JSONResponse(
                {"error": "Deze actie is niet toegestaan vanaf een scorebord."},
                status_code=403,
            )
        pairing = get_tablet_pairing_for_request(request) if access == "board" else None
        if pairing:
            requested_board = payload.get("board")
            if requested_board is not None and str(requested_board) != str(pairing["board"]):
                return JSONResponse({"error": "Deze tablet is gekoppeld aan een andere baan."}, status_code=403)
            match_id = payload.get("match_id")
            if match_id is not None:
                try:
                    match_id = int(match_id)
                except (TypeError, ValueError):
                    return JSONResponse({"error": "Ongeldig wedstrijdnummer."}, status_code=400)
                pairing_conn = get_db()
                match = pairing_conn.execute(
                    "SELECT board FROM matches WHERE id = ?", (match_id,)
                ).fetchone()
                pairing_conn.close()
                if not match or match["board"] != pairing["board"]:
                    return JSONResponse({"error": "Deze wedstrijd staat niet op de gekoppelde baan."}, status_code=403)
        with mutation_lock:
            try:
                return await _process_action(request, payload)
            except sqlite3.OperationalError:
                return JSONResponse(
                    {"error": "De database is tijdelijk bezet. Probeer de actie opnieuw."},
                    status_code=503,
                )
            except (KeyError, TypeError, ValueError) as error:
                return JSONResponse(
                    {"error": str(error) or "Ongeldige actiegegevens."},
                    status_code=400,
                )
    finally:
        request_tournament_id.reset(token)

async def _process_action(request: Request, payload):
    conn = get_db()
    try:
        return await _process_action_with_connection(request, payload, conn)
    finally:
        conn.close()


async def _process_action_with_connection(request: Request, payload, conn):
    c = conn.cursor()
    c.execute("BEGIN IMMEDIATE")
    settings = c.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    start_score = settings["start_score"] if settings else 501
    action = str(payload.get("action") or "")

    if action == "START_MATCH":
        match_id = payload_int(payload, "match_id", minimum=1)
        m = c.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
        if not m:
            conn.close()
            return JSONResponse({"error": "Wedstrijd niet gevonden."}, status_code=404)
        if m["status"] != "active" or m["match_started"]:
            conn.close()
            return JSONResponse(
                {"error": "Deze wedstrijd kan niet opnieuw worden gestart."},
                status_code=409,
            )
        c.execute(
            "UPDATE matches SET match_started = 1, bull_winner = NULL, leg_starter = NULL, current_turn = 0 "
            "WHERE id = ?",
            (match_id,),
        )
        conn.commit()

    elif action == "SET_BULL_WINNER":
        match_id = payload_int(payload, "match_id", minimum=1)
        winner_num = payload_int(payload, "player", minimum=1, maximum=2)
        m = c.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
        if not m:
            conn.close()
            return JSONResponse({"error": "Wedstrijd niet gevonden."}, status_code=404)
        if not (
            m["status"] == "active"
            and m["match_started"]
            and m["p1_legs"] == 0
            and m["p2_legs"] == 0
            and m["bull_winner"] is None
            and m["pending_checkout_player"] is None
            and winner_num in (1, 2)
            and m["current_turn"] == 0
        ):
            conn.close()
            return JSONResponse(
                {"error": "De bull-winnaar kan alleen vóór de eerste leg worden vastgelegd."},
                status_code=409,
            )
        c.execute(
            "UPDATE matches SET bull_winner = ?, leg_starter = ?, current_turn = ? WHERE id = ?",
            (winner_num, winner_num, winner_num, match_id),
        )
        conn.commit()

    elif action == "CONFIRM_CHECKOUT":
        match_id = payload_int(payload, "match_id", minimum=1)
        darts_used = payload_int(payload, "darts_used", minimum=1, maximum=3)
        m = c.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
        if not m:
            conn.close()
            return JSONResponse({"error": "Wedstrijd niet gevonden."}, status_code=404)
        if not (
            m["status"] == "active"
            and m["pending_checkout_player"] in (1, 2)
            and m["pending_checkout_throw_id"]
            and darts_used in (1, 2, 3)
        ):
            conn.close()
            return JSONResponse(
                {"error": "Er is geen geldige uitgooi om te bevestigen."},
                status_code=409,
            )
        player_num = m["pending_checkout_player"]
        player_name = m["p1_name"] if player_num == 1 else m["p2_name"]
        throw_id = m["pending_checkout_throw_id"]
        c.execute("UPDATE throws SET darts_used = ? WHERE id = ?", (darts_used, throw_id))
        leg_col = "p1_legs" if player_num == 1 else "p2_legs"
        new_legs = m[leg_col] + 1
        checkout_score = c.execute("SELECT score FROM throws WHERE id = ?", (throw_id,)).fetchone()["score"]
        c.execute(
            "UPDATE players SET highest_finish = MAX(highest_finish, ?) WHERE name = ?",
            (checkout_score, player_name),
        )
        legs_needed = (m["best_of"] // 2) + 1
        if new_legs >= legs_needed:
            c.execute(
                f"UPDATE matches SET {leg_col} = ?, p1_score = 0, p2_score = 0, "
                "status = 'finished', winner = ?, pending_checkout_player = NULL, "
                "pending_checkout_throw_id = NULL WHERE id = ?",
                (new_legs, player_name, match_id),
            )
            conn.commit()
            advance_match_result(conn, m, player_name)
        else:
            next_starter = 2 if m["leg_starter"] == 1 else 1
            c.execute(
                f"UPDATE matches SET {leg_col} = ?, p1_score = ?, p2_score = ?, "
                "current_turn = ?, leg_starter = ?, pending_checkout_player = NULL, "
                "pending_checkout_throw_id = NULL WHERE id = ?",
                (new_legs, start_score, start_score, next_starter, next_starter, match_id),
            )
            conn.commit()

    elif action == "SCORE":
        match_id = payload_int(payload, "match_id", minimum=1)
        player_num = payload_int(payload, "player", minimum=1, maximum=2)
        score = payload_int(payload, "score", minimum=0, maximum=180)
        
        m = c.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
        if (
            m and m["status"] == "active" and m["match_started"]
            and m["current_turn"] in (1, 2) and player_num == m["current_turn"]
            and 0 <= score <= 180
        ):
            current_score = m["p1_score"] if player_num == 1 else m["p2_score"]
            player_name = m["p1_name"] if player_num == 1 else m["p2_name"]
            new_score = current_score - score
            
            c.execute('''INSERT INTO throws
                         (match_id, board, player_num, score, old_p1_score, old_p2_score, old_p1_legs, old_p2_legs,
                          old_turn, old_leg_starter, old_status, old_winner)
                         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                      (match_id, m["board"], player_num, score, m["p1_score"], m["p2_score"], m["p1_legs"],
                       m["p2_legs"], m["current_turn"], m["leg_starter"], m["status"], m["winner"]))
            
            if score == 180:
                c.execute("UPDATE players SET total_180s = total_180s + 1 WHERE name = ?", (player_name,))
            
            if new_score < 0 or new_score == 1:
                next_turn = 2 if player_num == 1 else 1
                c.execute("UPDATE matches SET current_turn = ? WHERE id = ?", (next_turn, match_id))
                conn.commit()
            elif new_score == 0:
                throw_id = c.lastrowid
                score_col = "p1_score" if player_num == 1 else "p2_score"
                c.execute(
                    f"UPDATE matches SET {score_col} = 0, pending_checkout_player = ?, "
                    "pending_checkout_throw_id = ?, current_turn = 0 WHERE id = ?",
                    (player_num, throw_id, match_id),
                )
                conn.commit()
            else:
                score_col = "p1_score" if player_num == 1 else "p2_score"
                next_turn = 2 if player_num == 1 else 1
                c.execute(f"UPDATE matches SET {score_col} = ?, current_turn = ? WHERE id = ?", (new_score, next_turn, match_id))
                conn.commit()
        else:
            conn.close()
            return JSONResponse(
                {"error": "Score niet verwerkt: de wedstrijd of beurt is inmiddels gewijzigd. De actuele stand is opnieuw geladen."},
                status_code=409,
            )

    elif action == "ASSIGN_BOARD":
        match_id = payload_int(payload, "match_id", minimum=1)
        board_num = payload_int(payload, "board", minimum=1) if payload.get("board") else None
        m_target = c.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
        if not m_target:
            conn.close()
            return JSONResponse({"error": "Wedstrijd niet gevonden."}, status_code=404)
        if (
            m_target["status"] == "active"
            and m_target["match_started"]
            and board_num != m_target["board"]
        ):
            conn.close()
            return JSONResponse(
                {"error": "Een begonnen wedstrijd kan niet van baan of naar de wachtrij worden verplaatst."},
                status_code=409,
            )
        if board_num:
            board_ids = get_paired_boards(conn, settings["tournament_id"] if settings else None)
            if board_num not in board_ids:
                conn.close()
                return JSONResponse({"error": f"Baan {board_num} bestaat niet."}, status_code=400)
            if m_target["status"] != "finished":
                board_match = c.execute(
                    "SELECT id, poule, match_started FROM matches "
                    "WHERE board = ? AND status = 'active' LIMIT 1",
                    (board_num,)
                ).fetchone()
                if (
                    board_match
                    and board_match["id"] != match_id
                    and board_match["match_started"]
                ):
                    conn.close()
                    return JSONResponse(
                        {"error": "Deze baan heeft al een begonnen wedstrijd. Maak die eerst af."},
                        status_code=409,
                    )
                if (
                    m_target["stage"] == "Poule"
                    and board_match
                    and board_match["id"] != match_id
                    and board_match["poule"] != m_target["poule"]
                ):
                    conn.close()
                    return JSONResponse(
                        {"error": f"Baan {board_num} speelt al poule {board_match['poule']}"},
                        status_code=409,
                    )
                c.execute(
                    "UPDATE matches SET board = NULL, status = 'queued' "
                    "WHERE board = ? AND status = 'active' AND id != ?",
                    (board_num, match_id),
                )
                if m_target["stage"] == "Poule":
                    c.execute(
                        "UPDATE matches SET planned_board = ? WHERE stage = 'Poule' AND poule = ? "
                        "AND status = 'queued'",
                        (board_num, m_target["poule"])
                    )
                if m_target["match_started"]:
                    c.execute(
                        "UPDATE matches SET board = ?, planned_board = ?, status = 'active' WHERE id = ?",
                        (board_num, board_num, match_id),
                    )
                else:
                    c.execute(
                        "UPDATE matches SET board = ?, planned_board = ?, status = 'active', "
                        "match_started = 0, bull_winner = NULL, leg_starter = NULL, current_turn = 0 "
                        "WHERE id = ?",
                        (board_num, board_num, match_id),
                    )
        else:
            c.execute(
                "UPDATE matches SET board = NULL, planned_board = NULL, status = 'waiting' "
                "WHERE id = ? AND status != 'finished' AND match_started = 0",
                (match_id,),
            )
        conn.commit()
        assign_next_matches_to_boards(conn)

    elif action == "MOVE_MATCH":
        match_id = payload_int(payload, "match_id", minimum=1)
        direction = -1 if payload_int(payload, "direction", default=0) < 0 else 1
        match = c.execute(
            "SELECT id, poule, planned_board, queue_order, status FROM matches "
            "WHERE id = ? AND status IN ('queued', 'active') AND stage = 'Poule'",
            (match_id,)
        ).fetchone()
        if match and match["planned_board"]:
            queued = c.execute(
                "SELECT id, queue_order FROM matches "
                "WHERE status != 'finished' AND stage = 'Poule' AND poule = ? "
                "ORDER BY queue_order ASC, id ASC",
                (match["poule"],)
            ).fetchall()
            index = next((i for i, item in enumerate(queued) if item["id"] == match_id), None)
            target_index = index + direction if index is not None else -1
            if payload.get("target_id"):
                target_id = payload_int(payload, "target_id", minimum=1)
                target_index = next((i for i, item in enumerate(queued) if item["id"] == target_id), -1)
            if index is not None and 0 <= target_index < len(queued):
                current = queued[index]
                target = queued[target_index]
                c.execute("UPDATE matches SET queue_order = ? WHERE id = ?", (target["queue_order"], current["id"]))
                c.execute("UPDATE matches SET queue_order = ? WHERE id = ?", (current["queue_order"], target["id"]))
                conn.commit()
                assign_match_writers(conn)
        assign_next_matches_to_boards(conn)

    elif action == "SET_WRITER":
        match_id = payload_int(payload, "match_id", minimum=1)
        writer_name = str(payload.get("writer_name") or "").strip()
        match = c.execute("SELECT stage, poule FROM matches WHERE id = ?", (match_id,)).fetchone()
        writer = c.execute("SELECT name, poule FROM players WHERE name = ?", (writer_name,)).fetchone() if writer_name else None
        if match and match["stage"] == "Poule":
            writer_allowed = (
                not writer_name
                or (
                    writer is not None
                    and writer["poule"] == match["poule"]
                    and writer_name not in (match["p1_name"], match["p2_name"])
                )
            )
        else:
            writer_allowed = (
                not writer_name
                or writer_name == "Wedstrijdleiding"
                or (writer is not None and match is not None)
            )
        if not writer_allowed:
            conn.close()
            return JSONResponse(
                {"error": "Een poulewedstrijd mag uitsluitend door een niet-spelende speler uit dezelfde poule worden geschreven."},
                status_code=400,
            )
        c.execute(
            "UPDATE matches SET writer_name = ?, writer_manual = 1 WHERE id = ?",
            (writer_name or None, match_id),
        )
        conn.commit()

    elif action == "NEXT_MATCH":
        board_num = payload_int(payload, "board", minimum=1)
        board_ids = get_paired_boards(conn, settings["tournament_id"] if settings else None)
        if board_num not in board_ids:
            conn.close()
            return JSONResponse({"error": f"Baan {board_num} bestaat niet."}, status_code=400)
        match_id = payload_int(payload, "match_id", minimum=1) if payload.get("match_id") else None
        if match_id:
            match = c.execute(
                "SELECT id, status FROM matches WHERE id = ? AND board = ?",
                (match_id, board_num),
            ).fetchone()
            if not match:
                conn.close()
                return JSONResponse({"error": "Wedstrijd niet op deze baan gevonden."}, status_code=404)
            if match["status"] != "finished":
                conn.close()
                return JSONResponse(
                    {"error": "De huidige wedstrijd is nog niet afgelopen."},
                    status_code=409,
                )
            c.execute(
                "UPDATE matches SET board = NULL WHERE id = ? AND board = ? AND status = 'finished'",
                (match_id, board_num),
            )
        else:
            c.execute("UPDATE matches SET board = NULL WHERE board = ? AND status = 'finished'", (board_num,))
        conn.commit()
        assign_next_matches_to_boards(conn)

    elif action == "SWITCH_TURN":
        match_id = payload_int(payload, "match_id", minimum=1)
        m = c.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
        if not m:
            conn.close()
            return JSONResponse({"error": "Wedstrijd niet gevonden."}, status_code=404)
        if not (
            m["status"] == "active"
            and m["match_started"]
            and m["current_turn"] in (1, 2)
            and m["pending_checkout_player"] is None
        ):
            conn.close()
            return JSONResponse(
                {"error": "De beurt kan op dit moment niet worden gewisseld."},
                status_code=409,
            )
        new_turn = 2 if m["current_turn"] == 1 else 1
        c.execute("UPDATE matches SET current_turn = ? WHERE id = ?", (new_turn, match_id))
        conn.commit()

    elif action == "UNDO":
        board_num = payload_int(payload, "board", minimum=1)
        board_ids = get_paired_boards(conn, settings["tournament_id"] if settings else None)
        if board_num not in board_ids:
            conn.close()
            return JSONResponse({"error": f"Baan {board_num} bestaat niet."}, status_code=400)
        if board_num:
            last_throw = c.execute("SELECT * FROM throws WHERE board = ? ORDER BY id DESC LIMIT 1", (board_num,)).fetchone()
            if not last_throw:
                conn.close()
                return JSONResponse(
                    {"error": "Er is geen worp op deze baan om te herstellen."},
                    status_code=409,
                )
            current_board_match = c.execute(
                "SELECT id FROM matches WHERE board = ? AND status IN ('active', 'finished') LIMIT 1",
                (board_num,),
            ).fetchone()
            if current_board_match and current_board_match["id"] != last_throw["match_id"]:
                conn.close()
                return JSONResponse(
                    {"error": "Deze baan is al aan een volgende wedstrijd begonnen; herstel de vorige uitslag via de wedstrijdleiding."},
                    status_code=409,
                )
            m_id = last_throw["match_id"]
            m = c.execute("SELECT * FROM matches WHERE id = ?", (m_id,)).fetchone()
            if not m:
                c.execute("DELETE FROM throws WHERE id = ?", (last_throw["id"],))
                conn.commit()
            else:
                before_match = dict(m)
                before_throw = dict(last_throw)
                
                if m["status"] == "finished":
                    if m["next_match_id"] and m["winner"]:
                        next_m = c.execute("SELECT * FROM matches WHERE id = ?", (m["next_match_id"],)).fetchone()
                        if next_m:
                            if next_m["p1_name"] == m["winner"]:
                                c.execute("UPDATE matches SET p1_name = ?, status = 'waiting', board = NULL WHERE id = ?", ("Winnaar (hersteld)", m["next_match_id"]))
                            elif next_m["p2_name"] == m["winner"]:
                                c.execute("UPDATE matches SET p2_name = ?, status = 'waiting', board = NULL WHERE id = ?", ("Winnaar (hersteld)", m["next_match_id"]))

                c.execute('''UPDATE matches
                             SET p1_score = ?, p2_score = ?, p1_legs = ?, p2_legs = ?, current_turn = ?,
                                 leg_starter = ?, pending_checkout_player = NULL,
                                 pending_checkout_throw_id = NULL, status = 'active', winner = NULL,
                                 board = ?, match_started = 1
                             WHERE id = ?''',
                          (last_throw["old_p1_score"], last_throw["old_p2_score"], last_throw["old_p1_legs"],
                           last_throw["old_p2_legs"], last_throw["old_turn"], last_throw["old_leg_starter"],
                           board_num, m_id))

                if last_throw["score"] == 180:
                    player_name = m["p1_name"] if last_throw["player_num"] == 1 else m["p2_name"]
                    c.execute("UPDATE players SET total_180s = MAX(0, total_180s - 1) WHERE name = ?", (player_name,))

                c.execute("DELETE FROM throws WHERE id = ?", (last_throw["id"],))
                after_match = dict(c.execute(
                    "SELECT * FROM matches WHERE id = ?", (m_id,)
                ).fetchone())
                actor = current_user(request, conn)
                record_audit_event(
                    conn,
                    request_tournament_id.get(),
                    actor["id"] if actor else None,
                    "match.throw_undone",
                    "match",
                    m_id,
                    before={"match": before_match, "throw": before_throw},
                    after={"match": after_match},
                )
                conn.commit()

    else:
        conn.close()
        return JSONResponse({"error": f"Onbekende actie: {action}"}, status_code=400)
    conn.close()
    invalidate_state_cache(request_tournament_id.get())
    if action in ("SCORE", "UNDO", "SWITCH_TURN", "CONFIRM_CHECKOUT"):
        manager.schedule_broadcast()
        return {"status": "ok", "action": action}
    await manager.broadcast()
    return get_full_state()

@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            message = await websocket.receive_text()
            if message == "PING":
                await websocket.send_text(json.dumps({"type": "PONG"}))
    except WebSocketDisconnect:
        manager.disconnect(websocket)
