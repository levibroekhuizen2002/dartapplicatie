import json
import math
import re
import sqlite3
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..models.database import (
    get_db,
    get_owned_tournament,
    get_paired_boards,
    init_db,
    invalidate_state_cache,
    mutation_lock,
    request_tournament_id,
    require_permission,
    tournament_error,
    current_user,
)
from ..models.tournament import (
    _build_linked_bracket,
    _is_bracket_placeholder,
    assign_match_writers,
    assign_next_matches_to_boards,
    build_group_aware_bracket_slots,
    build_manual_ab_bracket,
    calculate_standings,
    circle_round_robin_pairs,
    fixed_poule_schedule,
    get_full_state,
    manager,
    poule_best_of,
    rebalance_poule_schedule,
)
from ..services.audit import record_audit_event

router = APIRouter()

@router.get("/api/state")
def get_state_endpoint(request: Request):
    conn = get_db()
    user, tournament = get_owned_tournament(request, conn)
    if user and not tournament:
        conn.close()
        return tournament_error("Selecteer een eigen toernooi.")
    conn.close()
    tournament_id = request_tournament_id.get()
    state = get_full_state()
    state = dict(state)
    state["tournament_id"] = tournament_id
    if tournament:
        state["tournament"] = tournament
        state["tournament_id"] = tournament["id"]
    return state

@router.post("/api/poule-format")
async def update_poule_format(request: Request, poule: str, best_of: int):
    user = require_permission(request, "can_tournament")
    if not user:
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    poule = str(poule).strip().upper()
    best_of = int(best_of)
    if best_of < 1 or best_of % 2 == 0:
        return JSONResponse({"error": "Best-of moet een positief oneven aantal legs zijn."}, status_code=400)
    tournament_id = int(user["active_tournament_id"])
    conn = get_db()
    conn.execute(
        "INSERT INTO poule_formats(tournament_id, poule, best_of) VALUES (?, ?, ?) "
        "ON CONFLICT(tournament_id, poule) DO UPDATE SET best_of = excluded.best_of",
        (tournament_id, poule, best_of),
    )
    conn.execute(
        "UPDATE matches SET best_of = ? "
        "WHERE stage = 'Poule' AND poule = ? AND status != 'finished'",
        (best_of, poule),
    )
    conn.commit()
    conn.close()
    invalidate_state_cache(tournament_id)
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/rebuild-bracket")
async def rebuild_bracket(request: Request):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    data = await request.json()
    participant_count = int(data.get("participant_count") or 0)
    bracket_type = str(data.get("bracket_type") or "both").lower()
    if bracket_type not in ("both", "winnaars", "verliezers", "A", "B"):
        return JSONResponse({"error": "Ongeldig brackettype."}, status_code=400)
    if participant_count not in (2, 4, 8, 16, 32, 64):
        return JSONResponse({"error": "Kies een geldige bracketronde van 2 tot 64 spelers."}, status_code=400)
    blank = bool(data.get("blank"))

    normalized_type = (
        "winnaars" if bracket_type in ("winnaars", "A") else
        "verliezers" if bracket_type in ("verliezers", "B") else
        "both"
    )
    with mutation_lock:
        result = _rebuild_bracket_data(participant_count, normalized_type, blank)
    if isinstance(result, JSONResponse):
        return result
    await manager.broadcast()
    return result

def _rebuild_bracket_data(participant_count, normalized_type, blank):
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        settings = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
        if not settings:
            conn.rollback()
            return JSONResponse({"error": "Toernooi-instellingen ontbreken."}, status_code=409)

        bracket_filter = "poule = 'Knockout'"
        bracket_params = ()
        if normalized_type != "both":
            bracket_filter += " AND bracket_type IN (?, ?)"
            bracket_params = (
                normalized_type,
                "A" if normalized_type == "winnaars" else "B",
            )
        progressed = conn.execute(
            f"SELECT 1 FROM matches WHERE {bracket_filter} AND "
            "(status = 'finished' OR match_started = 1 OR p1_legs > 0 OR p2_legs > 0 "
            "OR p1_score != ? OR p2_score != ? "
            "OR EXISTS (SELECT 1 FROM throws WHERE throws.match_id = matches.id)) "
            "LIMIT 1",
            bracket_params + (settings["start_score"], settings["start_score"]),
        ).fetchone()
        if progressed:
            conn.rollback()
            return JSONResponse(
                {"error": "Een bracket met begonnen of gespeelde wedstrijden kan niet opnieuw worden ingedeeld."},
                status_code=409,
            )

        match_ids = [
            row["id"] for row in conn.execute(
                f"SELECT id FROM matches WHERE {bracket_filter}",
                bracket_params,
            ).fetchall()
        ]
        if match_ids:
            placeholders = ",".join("?" for _ in match_ids)
            conn.execute(
                f"DELETE FROM throws WHERE match_id IN ({placeholders})",
                match_ids,
            )
            conn.execute(
                f"DELETE FROM matches WHERE id IN ({placeholders})",
                match_ids,
            )
        if normalized_type == "verliezers":
            conn.execute(
                "UPDATE matches SET loser_next_match_id = NULL "
                "WHERE poule = 'Knockout' AND bracket_type IN ('winnaars', 'A')"
            )

        if blank:
            players = []
        else:
            players = conn.execute(
                "SELECT name FROM players ORDER BY seed IS NULL, seed, name"
            ).fetchall()
            players = [row["name"] for row in players]

        if normalized_type in ("both", "winnaars"):
            winner_slots = (["TBD"] * participant_count) if blank else (
                players[:participant_count] + ["TBD"] * max(0, participant_count - len(players))
            )
            winner_round_ids, _ = _build_linked_bracket(
                conn, winner_slots, "winnaars", settings["start_score"]
            )
            winner_round_ids = winner_round_ids or []
        else:
            winner_round_ids = []

        if normalized_type in ("both", "verliezers"):
            loser_slots = ["TBD"] * participant_count
            _build_linked_bracket(conn, loser_slots, "verliezers", settings["start_score"])
            if winner_round_ids:
                loser_matches = conn.execute(
                    "SELECT id FROM matches "
                    "WHERE bracket_type = 'verliezers' AND round_num = ? "
                    "ORDER BY id",
                    (int(math.log2(participant_count)),),
                ).fetchall()
                loser_first_ids = [row["id"] for row in loser_matches]
                for index, winner_match_id in enumerate(winner_round_ids):
                    loser_match_id = (
                        loser_first_ids[index // 2]
                        if index // 2 < len(loser_first_ids)
                        else None
                    )
                    if loser_match_id:
                        conn.execute(
                            "UPDATE matches SET loser_next_match_id = ? WHERE id = ?",
                            (loser_match_id, winner_match_id),
                        )

        winner_max_round = conn.execute(
            "SELECT COALESCE(MAX(round_num), 0) FROM matches "
            "WHERE bracket_type IN ('winnaars','A')"
        ).fetchone()[0]
        loser_max_round = conn.execute(
            "SELECT COALESCE(MAX(round_num), 0) FROM matches "
            "WHERE bracket_type IN ('verliezers','B')"
        ).fetchone()[0]
        winner_first_round = conn.execute(
            "SELECT id FROM matches "
            "WHERE bracket_type IN ('winnaars','A') AND round_num = ? "
            "ORDER BY id ASC",
            (winner_max_round,),
        ).fetchall()
        loser_first_round = conn.execute(
            "SELECT id FROM matches "
            "WHERE bracket_type IN ('verliezers','B') AND round_num = ? "
            "ORDER BY id ASC",
            (loser_max_round,),
        ).fetchall()
        winner_first_ids = [row["id"] for row in winner_first_round]
        loser_first_ids = [row["id"] for row in loser_first_round]
        if winner_first_ids and loser_first_ids:
            conn.execute(
                "UPDATE matches SET loser_next_match_id = NULL "
                "WHERE bracket_type IN ('winnaars','A')"
            )
            for index, winner_match_id in enumerate(winner_first_ids):
                loser_match_id = loser_first_ids[index // 2] if index // 2 < len(loser_first_ids) else None
                if loser_match_id:
                    conn.execute(
                        "UPDATE matches SET loser_next_match_id = ? WHERE id = ?",
                        (loser_match_id, winner_match_id),
                    )

        conn.execute("UPDATE settings SET status = 'knockout' WHERE id = 1")
        if not blank:
            assign_match_writers(conn)
        conn.commit()
        return {"status": "ok"}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

@router.post("/api/poule-qualification")
async def update_poule_qualification(request: Request, poule: str, qualified: int):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    poule = str(poule).strip().upper()
    qualified = int(qualified)
    conn = get_db()
    c = conn.cursor()
    standings = calculate_standings(conn)
    if poule not in standings:
        conn.close()
        return JSONResponse({"error": "Poule niet gevonden."}, status_code=404)
    poule_size = len(standings[poule])
    if qualified < 1 or qualified > poule_size:
        conn.close()
        return JSONResponse({"error": f"Een poule van {poule_size} spelers heeft 1 tot {poule_size} doorgangers."}, status_code=400)

    settings = c.execute("SELECT qualified_per_poule, qualified_by_poule FROM settings WHERE id = 1").fetchone()
    qualification_by_poule = {}
    if settings["qualified_by_poule"]:
        try:
            qualification_by_poule = json.loads(settings["qualified_by_poule"])
        except (json.JSONDecodeError, TypeError):
            qualification_by_poule = {}
    qualification_by_poule[str(poule)] = qualified
    qualified_per_poule = max(1, int(settings["qualified_per_poule"] or 1))
    c.execute(
        "UPDATE settings SET qualified_per_poule = ?, qualified_by_poule = ? WHERE id = 1",
        (qualified_per_poule, json.dumps(qualification_by_poule, ensure_ascii=False)),
    )
    conn.commit()
    conn.close()
    await manager.broadcast()
    return {"status": "ok", "poule": poule, "qualified": qualified}

@router.post("/api/round-format")
async def update_round_format(request: Request, stage: str, best_of: int):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    best_of = int(best_of)
    if best_of < 1 or best_of % 2 == 0:
        return JSONResponse({"error": "Best-of moet een positief oneven aantal legs zijn."}, status_code=400)
    conn = get_db()
    settings = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    field_map = {
        "1/32 Finale": "legs_r32", "1/16 Finale": "legs_r16",
        "1/8 Finale": "legs_r8", "Kwartfinale": "legs_qf",
        "Halve Finale": "legs_sf", "Finale": "legs_final",
    }
    field = field_map.get(stage)
    if not field:
        conn.close()
        return JSONResponse({"error": "Ongeldige knock-outronde."}, status_code=400)
    conn.execute(f"UPDATE settings SET {field} = ? WHERE id = 1", (best_of,))
    conn.execute(
        "UPDATE matches SET best_of = ? "
        "WHERE stage = ? AND poule = 'Knockout' AND status != 'finished'",
        (best_of, stage),
    )
    conn.commit()
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/match-format")
async def update_match_format(request: Request, match_id: int, best_of: int):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    best_of = int(best_of)
    if best_of < 1 or best_of % 2 == 0:
        return JSONResponse({"error": "Best-of moet een positief oneven aantal legs zijn."}, status_code=400)
    conn = get_db()
    match = conn.execute(
        "SELECT id FROM matches WHERE id = ? AND status != 'finished'",
        (int(match_id),),
    ).fetchone()
    if not match:
        conn.close()
        return JSONResponse({"error": "Wedstrijd niet gevonden of al voltooid."}, status_code=404)
    conn.execute("UPDATE matches SET best_of = ? WHERE id = ?", (best_of, int(match_id)))
    conn.commit()
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/settings")
async def update_settings(request: Request, num_poules: int, legs_poule: int, legs_r32: int = 3, legs_r16: int = 3, legs_r8: int = 5, legs_qf: int = 5, legs_sf: int = 7, legs_final: int = 7, start_score: int = 501, tournament_mode: str = "poules_knockout", site_theme: str | None = None):
    if not require_permission(request, "can_settings"):
        return JSONResponse({"error": "Inloggen met instellingenrechten vereist."}, status_code=403)
    conn = get_db()
    c = conn.cursor()
    current_settings = c.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    status = current_settings["status"] if current_settings else "setup"
    current_theme = (current_settings["site_theme"] if current_settings else None) or "professional"
    if site_theme is None:
        site_theme = current_theme
    elif site_theme not in ("professional", "devil"):
        conn.close()
        return JSONResponse({"error": "Ongeldige kleurstijl."}, status_code=400)
    if status != "setup" and site_theme != current_theme:
        conn.close()
        return JSONResponse({"error": "De kleurstijl kan alleen vóór de start van het toernooi worden gewijzigd."}, status_code=409)
    if tournament_mode not in ("knockout", "poules_knockout"):
        conn.close()
        return JSONResponse({"error": "Ongeldige toernooimodus."}, status_code=400)
    if status == "setup":
        if num_poules < 1 or num_poules > 16:
            conn.close()
            return JSONResponse({"error": "Het aantal poules moet tussen 1 en 16 liggen."}, status_code=400)
    
    if status != "setup":
        num_poules = current_settings["num_poules"]
        tournament_mode = current_settings["tournament_mode"] or "poules_knockout"
    all_legs = [legs_poule, legs_r32, legs_r16, legs_r8, legs_qf, legs_sf, legs_final]
    if any(value < 1 or value % 2 == 0 for value in all_legs):
        conn.close()
        return JSONResponse({"error": "Best-of moet een positief oneven aantal legs zijn."}, status_code=400)
    c.execute("UPDATE settings SET num_poules=?, legs_poule=?, legs_r32=?, legs_r16=?, legs_r8=?, legs_qf=?, legs_sf=?, legs_final=?, start_score=?, tournament_mode=?, site_theme=? WHERE id=1",
              (num_poules, legs_poule, legs_r32, legs_r16, legs_r8, legs_qf, legs_sf, legs_final, start_score, tournament_mode, site_theme))
              
    if status in ("poules", "knockout"):
        poule_rows = c.execute(
            "SELECT id, poule FROM matches WHERE stage='Poule' AND status != 'finished'"
        ).fetchall()
        for row in poule_rows:
            override = c.execute(
                "SELECT best_of FROM poule_formats WHERE tournament_id = ? AND poule = ?",
                (current_settings["tournament_id"], row["poule"]),
            ).fetchone()
            best_of = override["best_of"] if override else legs_poule
            c.execute(
                "UPDATE matches SET best_of=? WHERE id = ?",
                (best_of, row["id"]),
            )
        c.execute("UPDATE matches SET best_of=? WHERE stage='1/32 Finale' AND status != 'finished'", (legs_r32,))
        c.execute("UPDATE matches SET best_of=? WHERE stage='1/16 Finale' AND status != 'finished'", (legs_r16,))
        c.execute("UPDATE matches SET best_of=? WHERE stage='1/8 Finale' AND status != 'finished'", (legs_r8,))
        c.execute("UPDATE matches SET best_of=? WHERE stage='Kwartfinale' AND status != 'finished'", (legs_qf,))
        c.execute("UPDATE matches SET best_of=? WHERE stage='Halve Finale' AND status != 'finished'", (legs_sf,))
        c.execute("UPDATE matches SET best_of=? WHERE stage='Finale' AND status != 'finished'", (legs_final,))
        
    conn.commit()
    assign_next_matches_to_boards(conn)
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/player")
async def add_player(request: Request, name: str):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    conn = get_db()
    name = name.strip()
    if not name:
        conn.close()
        return JSONResponse({"error": "Vul een spelersnaam in."}, status_code=400)
    try:
        conn.execute("INSERT INTO players (name) VALUES (?)", (name,))
        now = int(time.time())
        conn.execute(
            "INSERT INTO player_directory (name, created_at, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET updated_at = excluded.updated_at",
            (name, now, now),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return JSONResponse({"error": "Deze speler staat al in dit toernooi."}, status_code=409)
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.delete("/api/player/{name}")
async def delete_player(request: Request, name: str):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    conn = get_db()
    conn.execute("DELETE FROM players WHERE name=?", (name,))
    conn.commit()
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/player-poule")
async def update_player_poule(request: Request):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    data = await request.json()
    conn = get_db()
    settings = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    player = conn.execute("SELECT name FROM players WHERE name = ?", (data["name"],)).fetchone()
    if not player:
        conn.close()
        return JSONResponse({"error": "Speler niet gevonden."}, status_code=404)
    poule = str(data["poule"] or "").strip().upper()
    if poule and not re.fullmatch(r"[A-Z]", poule):
        conn.close()
        return JSONResponse({"error": "Ongeldige poule."}, status_code=400)
    if settings["status"] not in ("setup", "poules"):
        conn.close()
        return JSONResponse({"error": "Poules kunnen niet meer worden gewijzigd nadat de knock-outfase is gestart."}, status_code=409)
    if settings["status"] == "poules":
        played = conn.execute(
            "SELECT 1 FROM matches WHERE stage='Poule' AND status IN ('active','finished') LIMIT 1"
        ).fetchone()
        if played:
            conn.close()
            return JSONResponse({"error": "Poules kunnen niet meer worden gewijzigd nadat wedstrijden zijn gespeeld."}, status_code=409)

    conn.execute("UPDATE players SET poule = ? WHERE name = ?", (poule or None, data["name"]))

    if settings["status"] == "poules":
        poule_sizes = {}
        poule_names = [
            row["poule"] for row in conn.execute(
                "SELECT DISTINCT poule FROM players WHERE poule IS NOT NULL ORDER BY poule"
            ).fetchall()
        ]
        for poule_name in poule_names:
            size = conn.execute(
                "SELECT COUNT(*) AS count FROM players WHERE poule = ?",
                (poule_name,),
            ).fetchone()["count"]
            poule_sizes[poule_name] = size
        if any(size < 2 or size > 64 for size in poule_sizes.values()):
            conn.close()
            return JSONResponse({"error": "Iedere poule moet minimaal 2 spelers bevatten."}, status_code=400)

        conn.execute("DELETE FROM throws")
        conn.execute("DELETE FROM matches WHERE stage = 'Poule'")
        queue_order = 0
        board_ids = get_paired_boards(conn, settings["tournament_id"])
        for poule_index, poule_name in enumerate(poule_names):
            poule_players = [
                row["name"] for row in conn.execute(
                    "SELECT name FROM players WHERE poule = ? ORDER BY name COLLATE NOCASE",
                    (poule_name,),
                ).fetchall()
            ]
            planned_board = board_ids[poule_index % len(board_ids)] if board_ids else None
            fixed_schedule = fixed_poule_schedule(poule_players)
            fixtures = (
                [(index + 1, p1, p2) for index, (p1, p2, writer) in enumerate(fixed_schedule)]
                if fixed_schedule
                else [
                    fixture
                    for round_fixtures in circle_round_robin_pairs(poule_players)
                    for fixture in round_fixtures
                ]
            )
            for round_num, p1, p2 in fixtures:
                conn.execute(
                    """INSERT INTO matches
                       (stage,poule,board,planned_board,p1_name,p2_name,
                        p1_score,p2_score,best_of,status,round_num,queue_order)
                       VALUES ('Poule',?,NULL,?,?,?,?,?,?, 'queued',?,?)""",
                    (
                        poule_name, planned_board, p1, p2,
                        settings["start_score"], settings["start_score"],
                        poule_best_of(len(poule_players)),
                        round_num, queue_order,
                    ),
                )
                queue_order += 1
        conn.commit()
        rebalance_poule_schedule(conn)
        assign_match_writers(conn)
        assign_next_matches_to_boards(conn)
    conn.commit()
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/player-seed")
async def update_player_seed(request: Request):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    data = await request.json()
    conn = get_db()
    player = conn.execute("SELECT id FROM players WHERE name = ?", (data["name"],)).fetchone()
    if not player:
        conn.close()
        return JSONResponse({"error": "Speler niet gevonden."}, status_code=404)
    seeded = bool(data.get("seeded", data.get("seed")))
    if seeded:
        max_seed = conn.execute("SELECT COALESCE(MAX(seed), 0) FROM players").fetchone()[0]
        seed = max_seed + 1
        conn.execute("UPDATE players SET seed = ? WHERE name = ?", (seed, data["name"]))
    else:
        conn.execute("UPDATE players SET seed = NULL WHERE name = ?", (data["name"],))
    seeded_players = conn.execute("SELECT id FROM players WHERE seed IS NOT NULL ORDER BY seed, id").fetchall()
    for index, row in enumerate(seeded_players, 1):
        conn.execute("UPDATE players SET seed = ? WHERE id = ?", (index, row["id"]))
    conn.commit()
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/clear-db")
async def clear_db(request: Request):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    init_db()
    conn = get_db()
    c = conn.cursor()
    tournament_id = request_tournament_id.get()
    actor = current_user(request, conn)
    counts = {
        table: c.execute(
            f"SELECT COUNT(*) FROM {table} WHERE tournament_id = ?", (tournament_id,)
        ).fetchone()[0]
        for table in ("players", "matches", "throws")
    }
    record_audit_event(
        conn,
        tournament_id,
        actor["id"] if actor else None,
        "tournament.cleared",
        "tournament",
        tournament_id,
        before={"counts": counts},
        after={"players": 0, "matches": 0, "throws": 0, "status": "setup"},
    )
    c.execute("DELETE FROM players")
    c.execute("DELETE FROM player_directory")
    c.execute("DELETE FROM matches")
    c.execute("DELETE FROM throws")
    c.execute("UPDATE settings SET status = 'setup' WHERE id = 1")
    conn.commit()
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/start-poules")
async def start_poules(request: Request, distribution_mode: str = "balanced"):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    conn = get_db()
    c = conn.cursor()
    settings = c.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    board_ids = get_paired_boards(conn, settings["tournament_id"] if settings else None)
    if not board_ids:
        conn.close()
        return JSONResponse(
            {"error": "Koppel eerst minimaal één tablet aan een toernooi en baan voordat u start."},
            status_code=409,
        )
    if (settings["tournament_mode"] or "poules_knockout") != "poules_knockout":
        conn.close()
        return {"error": "Dit toernooi is ingesteld als alleen knock-out."}
    tournament = c.execute(
        "SELECT id, name FROM tournaments WHERE id = ?",
        (settings["tournament_id"],),
    ).fetchone()
    # Manual tournaments do not use seeding. Preserve the order in which the
    # tournament director entered the players and distribute them in a snake
    # pattern so adjacent entries are spread across the groups.
    players = [dict(p) for p in c.execute(
        "SELECT * FROM players ORDER BY id ASC"
    ).fetchall()]
    
    if len(players) < 2:
        return {"error": "Te weinig spelers"}

    c.execute("DELETE FROM matches")
    c.execute("DELETE FROM throws")
    
    num_poules = settings["num_poules"]
    poule_names = [chr(65 + i) for i in range(num_poules)]
    if distribution_mode not in {"balanced", "front_loaded", "back_loaded"}:
        distribution_mode = "balanced"
    
    player_count = len(players)
    if player_count < 4 or player_count > 64:
        conn.close()
        return {
            "error": (
                f"Een toernooi moet 4 tot 64 spelers bevatten; {player_count} spelers zijn ontvangen."
            )
        }
    if num_poules < 1 or num_poules > 16 or num_poules > player_count:
        conn.close()
        return {"error": "Het aantal poules moet tussen 1 en 16 liggen en mag niet groter zijn dan het aantal spelers."}
    if num_poules > player_count // 2:
        conn.close()
        return {"error": "Ieder aantal poules moet minimaal 2 spelers per poule krijgen."}

    manually_assigned = sum(1 for player in players if player["poule"])
    if manually_assigned == player_count:
        manual_sizes = {}
        for player in players:
            manual_sizes[player["poule"]] = manual_sizes.get(player["poule"], 0) + 1
        if any(poule not in poule_names for poule in manual_sizes):
            conn.close()
            return {"error": "De handmatige poule-indeling gebruikt een poule die niet bestaat."}
        if any(size < 2 for size in manual_sizes.values()):
            conn.close()
            return {"error": "Iedere handmatig ingestelde poule moet minimaal 2 spelers bevatten."}
        if len(manual_sizes) > num_poules:
            conn.close()
            return {"error": "De handmatige poule-indeling gebruikt meer poules dan ingesteld."}
    else:
        manual_sizes = None

    if manual_sizes is not None:
        poule_sizes = manual_sizes
        for poule in poule_names:
            continue
    else:
        base_size, remainder = divmod(player_count, num_poules)
        poule_sizes = {
            poule: base_size + (1 if index < remainder else 0)
            for index, poule in enumerate(poule_names)
        }
        c.execute("UPDATE players SET poule = NULL")
        ordered_poules = list(reversed(poule_names)) if distribution_mode == "back_loaded" else poule_names
        assigned = {poule: 0 for poule in poule_names}
        direction = 1
        group_index = 0
        for player in players:
            while assigned[ordered_poules[group_index]] >= poule_sizes[ordered_poules[group_index]]:
                group_index += direction
                if group_index < 0 or group_index >= len(ordered_poules):
                    direction *= -1
                    group_index += direction
            poule = ordered_poules[group_index]
            c.execute("UPDATE players SET poule = ? WHERE name = ?", (poule, player["name"]))
            assigned[poule] += 1
            next_index = group_index + direction
            if next_index < 0 or next_index >= len(ordered_poules):
                direction *= -1
                next_index = group_index + direction
            group_index = next_index

    if any(size < 2 for size in poule_sizes.values()):
        conn.close()
        return {"error": "Iedere poule moet minimaal 2 spelers bevatten."}
    
    queue_order = 0
    board_ids = get_paired_boards(conn, settings["tournament_id"])
    for poule_index, poule in enumerate(poule_names):
        poule_players = [p["name"] for p in c.execute(
            "SELECT name FROM players WHERE poule = ? ORDER BY name COLLATE NOCASE", (poule,)
        ).fetchall()]
        if len(poule_players) < 2:
            continue

        planned_board = board_ids[poule_index % len(board_ids)] if board_ids else None
        fixed_schedule = fixed_poule_schedule(poule_players)
        fixtures = (
            [(index + 1, p1, p2) for index, (p1, p2, writer) in enumerate(fixed_schedule)]
            if fixed_schedule
            else [
                fixture
                for round_fixtures in circle_round_robin_pairs(poule_players)
                for fixture in round_fixtures
            ]
        )
        for round_num, p1, p2 in fixtures:
            c.execute('''INSERT INTO matches
                         (stage, poule, board, planned_board, p1_name, p2_name,
                          p1_score, p2_score, best_of, status, round_num, queue_order)
                         VALUES ('Poule', ?, NULL, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)''',
                      (poule, planned_board, p1, p2, settings["start_score"],
                       settings["start_score"], poule_best_of(len(poule_players)), round_num,
                       queue_order))
            queue_order += 1
            
    if tournament and tournament["name"]:
        c.execute("UPDATE settings SET name = ?, status = 'poules' WHERE id = 1", (tournament["name"],))
    else:
        c.execute("UPDATE settings SET status = 'poules' WHERE id = 1")
    c.execute("UPDATE tournaments SET status = 'poules', updated_at = ? WHERE id = ?", (int(time.time()), settings["tournament_id"]))
    conn.commit()
    rebalance_poule_schedule(conn)
    assign_match_writers(conn)
    assign_next_matches_to_boards(conn)
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/start-knockout")
async def start_knockout(request: Request, qualified_per_poule: int = 3, send_losers: int = 1, qualified_by_poule: str = ""):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    conn = get_db()
    c = conn.cursor()
    settings = c.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    if not get_paired_boards(conn, settings["tournament_id"] if settings else None):
        conn.close()
        return JSONResponse(
            {"error": "Koppel eerst minimaal één tablet aan een toernooi en baan voordat u start."},
            status_code=409,
        )
    if (settings["tournament_mode"] or "poules_knockout") != "poules_knockout":
        conn.close()
        return {"error": "Gebruik voor dit toernooi de directe knock-outstart."}
    standings = calculate_standings(conn)

    sorted_poules = sorted(standings.keys())
    if not sorted_poules:
        conn.close()
        return {"error": "Er zijn nog geen poules met spelers."}

    unfinished = c.execute(
        "SELECT COUNT(*) FROM matches WHERE stage = 'Poule' AND status != 'finished'"
    ).fetchone()[0]
    if unfinished:
        conn.close()
        return {"error": "Alle poulewedstrijden moeten eerst zijn uitgespeeld."}

    qualification_by_size = {}
    if qualified_by_poule:
        try:
            qualification_by_size = json.loads(qualified_by_poule)
        except json.JSONDecodeError:
            conn.close()
            return {"error": "Ongeldige keuze voor het aantal doorgangers."}

    qualified_per_poule = max(1, int(qualified_per_poule))
    qualification_by_size = {
        str(size): max(1, int(count))
        for size, count in qualification_by_size.items()
    }
    for poule in sorted_poules:
        poule_size = len(standings[poule])
        qualified_count = qualification_by_size.get(str(poule), qualification_by_size.get(str(poule_size), qualified_per_poule))
        if qualified_count > poule_size:
            conn.close()
            return {"error": f"Een poule van {poule_size} spelers heeft maximaal {poule_size} doorgangers."}

    send_losers = bool(int(send_losers))
    total_qualified = sum(
        qualification_by_size.get(str(poule), qualification_by_size.get(str(len(standings[poule])), qualified_per_poule))
        for poule in sorted_poules
    )
    if total_qualified < 2:
        conn.close()
        return {"error": "Er zijn minimaal twee doorgangers nodig voor een knock-outfase."}

    c.execute("DELETE FROM matches WHERE status != 'finished'")
    conn.commit()
    c.execute(
        "UPDATE settings SET qualified_per_poule = ?, qualified_by_poule = ?, send_losers_to_bracket = ? WHERE id = 1",
        (
            qualified_per_poule,
            json.dumps(qualification_by_size, ensure_ascii=False) if qualification_by_size else None,
            1 if send_losers else 0,
        ),
    )

    # Build each bracket in ranking blocks.  First all rank-one players,
    # then rank-two players, then rank-three/lower players.  This gives
    # conventional rank 1 against the lowest seeded cross-poule opponent.
    winners_pool = []
    losers_pool = []
    winners_ranks = {}
    losers_ranks = {}
    for poule in sorted_poules:
        poule_size = len(standings[poule])
        qualified_count = qualification_by_size.get(str(poule), qualification_by_size.get(str(poule_size), qualified_per_poule))
        for rank in range(qualified_count):
            if rank >= poule_size:
                continue
            name = standings[poule][rank]["name"]
            winners_pool.append(name)
            winners_ranks[name] = rank + 1
    if send_losers:
        for poule in sorted_poules:
            poule_size = len(standings[poule])
            qualified_count = qualification_by_size.get(str(poule), qualification_by_size.get(str(poule_size), qualified_per_poule))
            for rank in range(qualified_count, poule_size):
                name = standings[poule][rank]["name"]
                losers_pool.append(name)
                losers_ranks[name] = rank + 1
    winners_slots = build_group_aware_bracket_slots(conn, winners_pool, winners_ranks)
    losers_slots = build_group_aware_bracket_slots(conn, losers_pool, losers_ranks) if losers_pool else []
    winner_round_ids, _ = _build_linked_bracket(
        conn, winners_slots, "winnaars", settings["start_score"]
    )
    winner_round_ids = winner_round_ids or []
    if losers_slots:
        loser_round_ids, _ = _build_linked_bracket(
            conn, losers_slots, "verliezers", settings["start_score"]
        )

    conn.execute("UPDATE settings SET status = 'knockout' WHERE id = 1")
    conn.execute(
        "UPDATE tournaments SET status = 'knockout', updated_at = ? WHERE id = ?",
        (int(time.time()), settings["tournament_id"]),
    )
    conn.commit()
    assign_match_writers(conn)
    assign_next_matches_to_boards(conn)
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

@router.post("/api/confirm-knockout")
async def confirm_knockout(request: Request):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    conn = get_db()
    settings = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    if (settings["tournament_mode"] or "poules_knockout") != "poules_knockout":
        conn.close()
        return {"error": "Deze bevestiging geldt alleen voor een poule + knock-outtoernooi."}
    if settings["status"] != "poules":
        conn.close()
        return {"error": "Het knock-outtoernooi kan alleen na de poulefase worden gemaakt."}
    incomplete = None
    bracket_types = conn.execute(
        "SELECT DISTINCT bracket_type FROM matches "
        "WHERE poule = 'Knockout' AND bracket_type IS NOT NULL"
    ).fetchall()
    for bracket in bracket_types:
        bracket_type = bracket["bracket_type"]
        max_round = conn.execute(
            "SELECT MAX(round_num) FROM matches WHERE poule = 'Knockout' AND bracket_type = ?",
            (bracket_type,),
        ).fetchone()[0]
        if not max_round:
            continue
        first_round_matches = conn.execute(
            "SELECT p1_name, p2_name FROM matches "
            "WHERE poule = 'Knockout' AND bracket_type = ? AND round_num = ? "
            "ORDER BY id",
            (bracket_type, max_round),
        ).fetchall()
        for match in first_round_matches:
            for name in (match["p1_name"], match["p2_name"]):
                if name in ("TBD", None) or (
                    name and (
                        name.startswith("Winnaar #")
                        or name.startswith("Verliezer #")
                    )
                ):
                    incomplete = match
                    break
            if incomplete:
                break
        if incomplete:
            break
    if incomplete:
        conn.close()
        return {"error": "Vul eerst alle eerste-rondewedstrijden van de bracket in."}
    conn.execute("UPDATE settings SET status = 'knockout' WHERE id = 1")
    conn.execute(
        "UPDATE tournaments SET status = 'knockout', updated_at = ? WHERE id = ?",
        (int(time.time()), settings["tournament_id"]),
    )
    conn.commit()
    assign_match_writers(conn)
    assign_next_matches_to_boards(conn)
    conn.close()
    await manager.broadcast()
    return {"status": "ok"}

async def _prepare_direct_knockout(conn, settings, blank_first_round=False, bracket_size=None):
    players = conn.execute("SELECT * FROM players ORDER BY seed IS NULL, seed, name").fetchall()
    if len(players) < 2:
        return "Er zijn minimaal twee spelers nodig voor een knock-outtoernooi."
    seeds = [p["seed"] for p in players if p["seed"] is not None]
    if len(seeds) != len(set(seeds)) or any(seed <= 0 for seed in seeds):
        return "Seednummers moeten uniek en positief zijn."
    conn.execute("DELETE FROM throws")
    conn.execute("DELETE FROM matches")
    try:
        build_manual_ab_bracket(
            conn, players, settings["start_score"],
            blank_first_round=blank_first_round,
            bracket_size=bracket_size,
        )
    except ValueError as error:
        return str(error)
    return None

@router.post("/api/start-knockout-direct")
async def start_knockout_direct(request: Request):
    if not require_permission(request, "can_tournament"):
        return JSONResponse({"error": "Toernooi-beheerdersrechten vereist."}, status_code=403)
    conn = get_db()
    settings = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    if not get_paired_boards(conn, settings["tournament_id"] if settings else None):
        conn.close()
        return JSONResponse(
            {"error": "Koppel eerst minimaal één tablet aan een toernooi en baan voordat u start."},
            status_code=409,
        )
    try:
        data = await request.json()
    except Exception:
        data = {}
    requested_size = int(data.get("participant_count") or 0)
    if requested_size not in (0, 2, 4, 8, 16, 32, 64):
        conn.close()
        return JSONResponse({"error": "Kies een geldige bracketronde van 2 tot 64 spelers."}, status_code=400)
    blank_bracket = bool(data.get("blank"))
    if (settings["tournament_mode"] or "poules_knockout") != "knockout":
        conn.close()
        return {"error": "Kies eerst de modus 'Alleen knock-out' in de instellingen."}
    if settings["status"] == "setup":
        has_bracket = conn.execute("SELECT 1 FROM matches WHERE poule = 'Knockout' LIMIT 1").fetchone()
        if not has_bracket:
            error = await _prepare_direct_knockout(
                conn,
                settings,
                blank_first_round=blank_bracket or bool(requested_size),
                bracket_size=requested_size or None,
            )
            if error:
                conn.close()
                return {"error": error}
        first_round = conn.execute(
            "SELECT p1_name, p2_name FROM matches "
            "WHERE bracket_type = 'A' AND loser_next_match_id IS NOT NULL"
        ).fetchall()
        names = [name for match in first_round for name in (match["p1_name"], match["p2_name"])]
        if "TBD" in names or any(_is_bracket_placeholder(name) and name != "BYE" for name in names):
            conn.close()
            return {"error": "Vul eerst alle eerste-rondeplaatsen in en kies waar BYE’s komen."}
        player_names = [name for name in names if name != "BYE"]
        expected_names = [row["name"] for row in conn.execute("SELECT name FROM players").fetchall()]
        if len(player_names) != len(set(player_names)) or set(player_names) != set(expected_names):
            conn.close()
            return {"error": "Iedere speler moet precies één keer in de eerste ronde staan."}
        conn.execute("UPDATE settings SET status = 'knockout' WHERE id = 1")
        conn.execute("UPDATE tournaments SET status = 'knockout', updated_at = ? WHERE id = ?",
                     (int(time.time()), settings["tournament_id"]))
        conn.commit()
        assign_match_writers(conn)
        assign_next_matches_to_boards(conn)
        conn.close()
        await manager.broadcast()
        return {"status": "ok"}
    conn.close()
    return {"error": "Dit knock-outtoernooi is al gestart."}
