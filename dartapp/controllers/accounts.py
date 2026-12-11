import hashlib
import io
import json
import secrets
import sqlite3
import time
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
import segno

from ..models.database import (
    BOARD_DEVICE_COOKIE,
    BOARD_TOKEN_COOKIE,
    COOKIE_SECURE,
    DB_PATH,
    SESSION_TTL_SECONDS,
    board_token_tournament_id,
    create_session,
    current_user,
    ensure_user_tournament,
    get_db,
    get_owned_tournament,
    get_tablet_pairing,
    hash_password,
    has_board_access,
    request_tournament_id,
    require_permission,
    tournament_error,
    verify_password,
    verify_board_token,
)
from ..models.tournament import calculate_match_stats, get_live_turns, manager
from ..services.audit import list_audit_events, record_audit_event
from ..services.tournaments import create_tournament as create_tournament_service
from ..services.tournaments import delete_tournament as delete_tournament_service

router = APIRouter()

@router.get("/api/auth/me")
async def auth_me(request: Request):
    conn = get_db()
    user = current_user(request, conn)
    conn.close()
    if not user:
        return {"authenticated": False, "user": None}
    return {"authenticated": True, "user": {
        "id": user["id"], "name": user["name"], "username": user["username"],
        "can_settings": bool(user["can_settings"]),
        "can_tournament": bool(user["can_tournament"]),
        "can_manage_users": bool(user["can_manage_users"]),
        "active_tournament_id": user.get("active_tournament_id"),
    }}

@router.get("/api/tournaments")
async def list_tournaments(request: Request):
    conn = get_db()
    user = current_user(request, conn)
    if not user:
        conn.close()
        return tournament_error()
    tournaments = [dict(row) for row in conn.execute(
        """SELECT t.id, t.name, t.main_name, t.season, t.status, t.created_at,
                  t.updated_at,
                  EXISTS(SELECT 1 FROM tournament_board_tokens bt
                         WHERE bt.tournament_id = t.id) AS has_board_token,
                  (SELECT COUNT(*) FROM tablet_pairings tp
                   WHERE tp.tournament_id = t.id) AS paired_board_count
           FROM tournaments t WHERE t.owner_id = ?
           ORDER BY t.updated_at DESC, t.id""",
        (user["id"],),
    ).fetchall()]
    for tournament in tournaments:
        tournament["has_board_token"] = bool(tournament["has_board_token"])
    conn.close()
    return {"tournaments": tournaments, "active_tournament_id": user.get("active_tournament_id")}


@router.post("/api/tournaments/{tournament_id}/board-token")
async def rotate_board_token(tournament_id: int, request: Request):
    conn = get_db()
    user, tournament = get_owned_tournament(request, conn, tournament_id)
    if not tournament or not user or not user["can_tournament"]:
        conn.close()
        return tournament_error("Toernooibeheerdersrechten vereist.")

    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    conn.execute(
        """INSERT INTO tournament_board_tokens (tournament_id, token_hash, created_at)
           VALUES (?, ?, ?)
           ON CONFLICT(tournament_id) DO UPDATE SET
               token_hash = excluded.token_hash,
               created_at = excluded.created_at""",
        (tournament_id, token_hash, int(time.time())),
    )
    record_audit_event(
        conn, tournament_id, user["id"], "board_token.rotated", "tournament", tournament_id
    )
    settings = conn.execute(
        "SELECT num_boards FROM settings WHERE tournament_id = ?",
        (tournament_id,),
    ).fetchone()
    num_boards = int(settings["num_boards"]) if settings else 4
    conn.commit()
    conn.close()
    return {"status": "ok", "board_token": token, "num_boards": num_boards}


@router.post("/api/tablet/pairing-claim")
async def create_tablet_pairing_claim(request: Request):
    claim = secrets.token_urlsafe(32)
    existing_device_token = request.cookies.get(BOARD_DEVICE_COOKIE)
    device_token = (
        existing_device_token
        if get_tablet_pairing(existing_device_token)
        else secrets.token_urlsafe(32)
    )
    now = int(time.time())
    claim_hash = hashlib.sha256(claim.encode("utf-8")).hexdigest()
    device_hash = hashlib.sha256(device_token.encode("utf-8")).hexdigest()
    conn = get_db()
    conn.execute(
        "DELETE FROM tablet_pairing_claims WHERE expires_at < ? "
        "AND (claimed_at IS NULL OR claimed_at < ?)",
        (now, now - 86400),
    )
    conn.execute(
        """INSERT INTO tablet_pairing_claims
           (claim_hash, device_token_hash, created_at, expires_at)
           VALUES (?, ?, ?, ?)""",
        (claim_hash, device_hash, now, now + 300),
    )
    conn.commit()
    conn.close()
    pair_url = f"{request.base_url}#pair={quote(claim, safe='')}"
    qr = segno.make(pair_url, error="m")
    svg = io.BytesIO()
    qr.save(svg, kind="svg", scale=6, border=4)
    return {
        "claim": claim,
        "device_token": device_token,
        "expires_at": now + 300,
        "qr_svg": svg.getvalue().decode("utf-8"),
    }


@router.post("/api/tablet/pair")
async def pair_tablet(request: Request):
    try:
        payload = await request.json()
        claim = str(payload.get("claim") or "")
        tournament_id = int(payload.get("tournament_id"))
        replace_existing = payload.get("replace_existing") is True
        raw_board = payload.get("board")
        if isinstance(raw_board, bool):
            raise ValueError
        board = int(raw_board)
    except (AttributeError, TypeError, ValueError):
        return JSONResponse({"error": "Ongeldige tabletkoppeling."}, status_code=400)
    if not claim or len(claim) > 256 or board < 1 or board > 999:
        return JSONResponse({"error": "Ongeldige tabletkoppeling."}, status_code=400)

    conn = get_db()
    user = current_user(request, conn)
    tournament = conn.execute(
        "SELECT id FROM tournaments WHERE id = ? AND owner_id = ?",
        (tournament_id, user["id"] if user else -1),
    ).fetchone()
    if not user or not user["can_tournament"] or not tournament:
        conn.close()
        return tournament_error("Selecteer een eigen toernooi met beheerdersrechten.")

    claim_hash = hashlib.sha256(claim.encode("utf-8")).hexdigest()
    now = int(time.time())
    scope = request_tournament_id.set(tournament_id)
    conn.execute("BEGIN IMMEDIATE")
    try:
        claim_row = conn.execute(
            "SELECT * FROM tablet_pairing_claims WHERE claim_hash = ?",
            (claim_hash,),
        ).fetchone()
        if not claim_row or claim_row["expires_at"] < now:
            conn.rollback()
            conn.close()
            request_tournament_id.reset(scope)
            return JSONResponse({"error": "Deze QR-code is verlopen. Maak op de tablet een nieuwe QR-code."}, status_code=410)
        if claim_row["claimed_at"] is not None:
            conn.rollback()
            conn.close()
            request_tournament_id.reset(scope)
            return JSONResponse({"error": "Deze QR-code is al gebruikt. Maak op de tablet een nieuwe QR-code."}, status_code=409)

        device_hash = claim_row["device_token_hash"]
        previous = conn.execute(
            "SELECT tournament_id, board FROM tablet_pairings WHERE device_token_hash = ?",
            (device_hash,),
        ).fetchone()
        changing = not previous or (
            int(previous["tournament_id"]) != tournament_id
            or int(previous["board"]) != board
        )
        occupied = conn.execute(
            "SELECT device_token_hash FROM tablet_pairings WHERE tournament_id = ? AND board = ?",
            (tournament_id, board),
        ).fetchone()
        replaced_device_hash = None
        if occupied and occupied["device_token_hash"] != device_hash:
            if not replace_existing:
                conn.rollback()
                conn.close()
                request_tournament_id.reset(scope)
                return JSONResponse(
                    {
                        "error": f"Baan {board} is al gekoppeld aan een andere tablet. Bevestig als u die tablet wilt vervangen.",
                        "replace_existing_required": True,
                    },
                    status_code=409,
                )
            replaced_device_hash = occupied["device_token_hash"]

        def active_match_for(assigned_tournament, assigned_board):
            check_scope = request_tournament_id.set(int(assigned_tournament))
            try:
                return conn.execute(
                    """SELECT id, match_started FROM matches
                       WHERE tournament_id = ? AND board = ? AND status = 'active'
                       LIMIT 1""",
                    (assigned_tournament, assigned_board),
                ).fetchone()
            finally:
                request_tournament_id.reset(check_scope)

        previous_active = (
            active_match_for(previous["tournament_id"], previous["board"])
            if changing and previous else None
        )
        target_active = active_match_for(tournament_id, board) if changing else None
        moving_started_match = bool(previous_active and previous_active["match_started"])
        if moving_started_match:
            if int(previous["tournament_id"]) != tournament_id:
                conn.rollback()
                conn.close()
                request_tournament_id.reset(scope)
                return JSONResponse(
                    {"error": "Maak de begonnen wedstrijd af voordat u deze tablet aan een ander toernooi koppelt."},
                    status_code=409,
                )
            if (
                target_active
                and target_active["match_started"]
                and target_active["id"] != previous_active["id"]
            ):
                conn.rollback()
                conn.close()
                request_tournament_id.reset(scope)
                return JSONResponse(
                    {"error": f"Baan {board} heeft al een andere begonnen wedstrijd. Kies een vrije baan."},
                    status_code=409,
                )

        if previous and changing:
            previous_scope = request_tournament_id.set(int(previous["tournament_id"]))
            try:
                if moving_started_match:
                    if target_active:
                        conn.execute(
                            """UPDATE matches
                               SET board = NULL, planned_board = NULL, status = 'queued'
                               WHERE tournament_id = ? AND id = ? AND status = 'active'
                                 AND match_started = 0""",
                            (tournament_id, target_active["id"]),
                        )
                    conn.execute(
                        """UPDATE matches SET board = ?, planned_board = ?
                           WHERE tournament_id = ? AND id = ? AND status = 'active'
                             AND match_started = 1""",
                        (board, board, tournament_id, previous_active["id"]),
                    )
                else:
                    conn.execute(
                        """UPDATE matches SET board = NULL, status = 'queued'
                           WHERE tournament_id = ? AND board = ? AND status = 'active'
                             AND match_started = 0""",
                        (previous["tournament_id"], previous["board"]),
                    )
            finally:
                request_tournament_id.reset(previous_scope)
        if replaced_device_hash:
            conn.execute(
                "DELETE FROM tablet_pairings WHERE device_token_hash = ?",
                (replaced_device_hash,),
            )
        conn.execute(
            """INSERT INTO tablet_pairings
               (device_token_hash, tournament_id, board, paired_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(device_token_hash) DO UPDATE SET
                   tournament_id = excluded.tournament_id,
                   board = excluded.board,
                   paired_at = excluded.paired_at""",
            (device_hash, tournament_id, board, now),
        )
        conn.execute(
            """UPDATE tablet_pairing_claims
               SET claimed_at = ?, tournament_id = ?, board = ?
               WHERE claim_hash = ? AND claimed_at IS NULL""",
            (now, tournament_id, board, claim_hash),
        )
        record_audit_event(
            conn,
            tournament_id,
            user["id"],
            "tablet.reassigned" if previous or replaced_device_hash else "tablet.paired",
            "tablet_board",
            f"{tournament_id}:{board}",
            before=(
                {"tournament_id": previous["tournament_id"], "board": previous["board"]}
                if previous else None
            ),
            after={"tournament_id": tournament_id, "board": board},
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        conn.close()
        request_tournament_id.reset(scope)
        return JSONResponse({"error": "Deze baan is inmiddels aan een andere tablet gekoppeld."}, status_code=409)
    except Exception:
        conn.rollback()
        conn.close()
        request_tournament_id.reset(scope)
        raise

    from ..models.tournament import assign_next_matches_to_boards, rebalance_poule_schedule, manager
    try:
        rebalance_poule_schedule(conn)
        assign_next_matches_to_boards(conn)
    finally:
        request_tournament_id.reset(scope)
    conn.close()
    await manager.broadcast()
    return {"status": "ok", "tournament_id": tournament_id, "board": board}


@router.post("/api/tablet/pairing-status")
async def tablet_pairing_status(request: Request):
    try:
        payload = await request.json()
        claim = str(payload.get("claim") or "")
        device_token = str(payload.get("device_token") or "")
    except (AttributeError, TypeError):
        return JSONResponse({"error": "Ongeldige koppelaanvraag."}, status_code=400)
    if not claim or not device_token or len(claim) > 256 or len(device_token) > 256:
        return JSONResponse({"error": "Ongeldige koppelaanvraag."}, status_code=400)
    claim_hash = hashlib.sha256(claim.encode("utf-8")).hexdigest()
    device_hash = hashlib.sha256(device_token.encode("utf-8")).hexdigest()
    conn = get_db()
    claim_row = conn.execute(
        "SELECT * FROM tablet_pairing_claims WHERE claim_hash = ? AND device_token_hash = ?",
        (claim_hash, device_hash),
    ).fetchone()
    if not claim_row:
        conn.close()
        return JSONResponse({"error": "Koppelsessie niet gevonden. Vernieuw de QR-code."}, status_code=404)
    if claim_row["claimed_at"] is None:
        expired = claim_row["expires_at"] < int(time.time())
        conn.close()
        if expired:
            return JSONResponse({"error": "QR-code verlopen. Maak een nieuwe QR-code."}, status_code=410)
        return {"paired": False}
    pairing = get_tablet_pairing(device_token)
    conn.close()
    if not pairing or (
        pairing["tournament_id"] != claim_row["tournament_id"]
        or pairing["board"] != claim_row["board"]
    ):
        return JSONResponse({"error": "Tablet is opnieuw gekoppeld; vernieuw de QR-code."}, status_code=409)
    response = JSONResponse({
        "paired": True,
        "tournament_id": pairing["tournament_id"],
        "board": pairing["board"],
    })
    response.set_cookie(
        BOARD_DEVICE_COOKIE,
        device_token,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        max_age=SESSION_TTL_SECONDS * 30,
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@router.post("/api/tournaments/{tournament_id}/board-qr")
async def create_board_qr(tournament_id: int, request: Request):
    conn = get_db()
    user, tournament = get_owned_tournament(request, conn, tournament_id)
    if not tournament or not user or not user["can_tournament"]:
        conn.close()
        return tournament_error("Toernooibeheerdersrechten vereist.")
    try:
        payload = await request.json()
        raw_board = payload.get("board")
        if isinstance(raw_board, bool) or not isinstance(raw_board, (int, str)):
            raise ValueError
        board = int(raw_board)
        token = str(payload.get("token") or "")
    except (AttributeError, TypeError, ValueError):
        conn.close()
        return JSONResponse({"error": "Ongeldige QR-aanvraag."}, status_code=400)
    settings = conn.execute(
        "SELECT num_boards FROM settings WHERE tournament_id = ?",
        (tournament_id,),
    ).fetchone()
    conn.close()
    num_boards = int(settings["num_boards"]) if settings else 4
    if board < 1 or board > num_boards:
        return JSONResponse({"error": "Deze baan bestaat niet in dit toernooi."}, status_code=400)
    if not verify_board_token(tournament_id, token):
        return JSONResponse({"error": "Ongeldig scorebord-token."}, status_code=401)

    origin = request.headers.get("origin")
    if origin:
        parsed_origin = urlsplit(origin)
        if (
            parsed_origin.scheme not in {"http", "https"}
            or parsed_origin.netloc.casefold() != request.headers.get("host", "").casefold()
            or parsed_origin.path
            or parsed_origin.query
            or parsed_origin.fragment
        ):
            return JSONResponse({"error": "Ongeldige QR-bestemming."}, status_code=400)
        base_url = origin.rstrip("/")
    else:
        base_url = str(request.base_url).rstrip("/")
    tablet_url = (
        f"{base_url}/?tab=tablet&board={board}"
        f"#board-token={quote(token, safe='')}"
    )
    qr = segno.make(tablet_url, error="m")
    svg = io.BytesIO()
    qr.save(svg, kind="svg", scale=6, border=4)
    return Response(
        content=svg.getvalue(),
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete("/api/tournaments/{tournament_id}/board-token")
async def revoke_board_token(tournament_id: int, request: Request):
    conn = get_db()
    user, tournament = get_owned_tournament(request, conn, tournament_id)
    if not tournament or not user or not user["can_tournament"]:
        conn.close()
        return tournament_error("Toernooibeheerdersrechten vereist.")
    removed = conn.execute(
        "DELETE FROM tournament_board_tokens WHERE tournament_id = ?", (tournament_id,)
    ).rowcount
    if removed:
        record_audit_event(
            conn, tournament_id, user["id"], "board_token.revoked", "tournament", tournament_id
        )
    conn.commit()
    conn.close()
    return {"status": "ok"}


@router.get("/api/board-auth")
async def board_auth_status(request: Request):
    tournament_id = request.query_params.get("tournament_id")
    try:
        tournament_id = int(tournament_id) if tournament_id else None
    except (TypeError, ValueError):
        tournament_id = None
    pairing = get_tablet_pairing(
        request.cookies.get(BOARD_DEVICE_COOKIE) if request.cookies else None
    )
    if not tournament_id and pairing:
        tournament_id = int(pairing["tournament_id"])
    if not tournament_id:
        token = request.cookies.get(BOARD_TOKEN_COOKIE)
        tournament_id = board_token_tournament_id(token)
    if not tournament_id:
        tournament_id = request_tournament_id.get()
    manager_access = require_permission(request, "can_tournament")
    if pairing and (not tournament_id or pairing["tournament_id"] == int(tournament_id)):
        return {
            "authenticated": True,
            "tournament_id": pairing["tournament_id"],
            "board": pairing["board"],
            "paired_device": True,
            "legacy_access": False,
        }
    legacy_access = has_board_access(request, tournament_id)
    return {
        "authenticated": bool(manager_access or legacy_access),
        "manager_access": bool(manager_access),
        "legacy_access": bool(legacy_access),
        "tournament_id": tournament_id,
    }


@router.post("/api/board-auth")
async def board_authenticate(request: Request):
    try:
        payload = await request.json()
        raw_tournament_id = payload.get("tournament_id")
        tournament_id = int(raw_tournament_id) if raw_tournament_id else None
        token = str(payload.get("token") or "")
    except (AttributeError, TypeError, ValueError):
        return JSONResponse({"error": "Ongeldige scorebordaanvraag."}, status_code=400)
    if tournament_id is None:
        tournament_id = board_token_tournament_id(token)
        if not tournament_id:
            return JSONResponse({"error": "Ongeldig scorebord-token."}, status_code=401)
    if not verify_board_token(tournament_id, token):
        return JSONResponse({"error": "Ongeldig scorebord-token."}, status_code=401)

    response = JSONResponse({"status": "ok", "tournament_id": tournament_id})
    response.set_cookie(
        BOARD_TOKEN_COOKIE,
        token,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        max_age=SESSION_TTL_SECONDS,
        path="/",
    )
    return response


@router.post("/api/board-auth/logout")
async def board_logout():
    response = JSONResponse({"status": "ok"})
    response.delete_cookie(
        BOARD_TOKEN_COOKIE, path="/", secure=COOKIE_SECURE, httponly=True, samesite="lax"
    )
    response.delete_cookie(
        BOARD_DEVICE_COOKIE, path="/", secure=COOKIE_SECURE, httponly=True, samesite="lax"
    )
    return response


@router.get("/api/tournaments/{tournament_id}/audit")
async def get_tournament_audit(tournament_id: int, request: Request, limit: int = 100):
    conn = get_db()
    user, tournament = get_owned_tournament(request, conn, tournament_id)
    if not tournament or not user or not user["can_tournament"]:
        conn.close()
        return tournament_error("Toernooibeheerdersrechten vereist.")
    events = []
    for row in list_audit_events(conn, tournament_id, max(1, min(limit, 500))):
        event = dict(row)
        event["before"] = json.loads(event.pop("before_json")) if event["before_json"] else None
        event["after"] = json.loads(event.pop("after_json")) if event["after_json"] else None
        events.append(event)
    conn.close()
    return {"events": events}

def _finish_label(match):
    if match["winner"] is None:
        return "Niet afgerond"
    loser = match["p2_name"] if match["winner"] == match["p1_name"] else match["p1_name"]
    if loser == match["player_name"]:
        labels = {
            "1/16 Finale": "Laatste 32", "1/8 Finale": "Kwartfinale",
            "Kwartfinale": "Halve finale", "Halve Finale": "Finalist",
            "Finale": "Winnaar",
        }
        return labels.get(match["stage"], "Uitgeschakeld")
    return None

@router.get("/api/player-directory")
async def player_directory():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, name FROM player_directory ORDER BY name COLLATE NOCASE"
    ).fetchall()
    conn.close()
    return {"players": [dict(row) for row in rows]}

@router.get("/api/player-directory/by-name/{player_name:path}")
async def player_directory_by_name(player_name: str):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    player = conn.execute(
        "SELECT id, name FROM player_directory WHERE name = ? COLLATE NOCASE",
        (player_name.strip(),),
    ).fetchone()
    if not player:
        player = conn.execute(
            """SELECT name FROM players WHERE name = ? COLLATE NOCASE
               ORDER BY tournament_id DESC LIMIT 1""",
            (player_name.strip(),),
        ).fetchone()
        if player:
            now = int(time.time())
            conn.execute(
                "INSERT INTO player_directory (name, created_at, updated_at) VALUES (?, ?, ?)",
                (player["name"], now, now),
            )
            conn.commit()
            player = conn.execute(
                "SELECT id, name FROM player_directory WHERE name = ? COLLATE NOCASE",
                (player["name"],),
            ).fetchone()
    conn.close()
    if not player:
        return JSONResponse({"error": "Spelerprofiel niet gevonden."}, status_code=404)
    return dict(player)

@router.get("/api/player-directory/{player_id}")
async def player_directory_profile(player_id: int):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    player = conn.execute("SELECT id, name FROM player_directory WHERE id = ?", (player_id,)).fetchone()
    if not player:
        conn.close()
        return JSONResponse({"error": "Speler niet gevonden."}, status_code=404)
    name = player["name"]
    tournaments = conn.execute(
        """SELECT t.id, t.name, t.main_name, t.season, t.status, t.created_at
           FROM tournaments t
           JOIN players p ON p.tournament_id = t.id AND p.name = ?
           ORDER BY t.created_at DESC, t.id DESC""", (name,)
    ).fetchall()
    history = []
    for tournament in tournaments:
        matches = conn.execute(
            """SELECT m.id, m.stage, m.poule, m.p1_name, m.p2_name, m.p1_legs,
                      m.p2_legs, m.winner, m.round_num, m.p1_avg, m.p2_avg
               FROM matches m WHERE m.tournament_id = ?
                 AND (m.p1_name = ? OR m.p2_name = ?) AND m.status = 'finished'
               ORDER BY m.id""",
            (tournament["id"], name, name),
        ).fetchall()
        replay_matches = conn.execute(
            """SELECT id, stage, poule, p1_name, p2_name, p1_legs, p2_legs,
                      winner, status, round_num, board
               FROM matches WHERE tournament_id = ? ORDER BY id""",
            (tournament["id"],),
        ).fetchall()
        totals = conn.execute(
            """SELECT COALESCE(SUM(th.score), 0), COUNT(th.id)
               FROM throws th JOIN matches m ON m.id = th.match_id
               WHERE m.tournament_id = ? AND m.status = 'finished'
                 AND ((m.p1_name = ? AND th.player_num = 1)
                   OR (m.p2_name = ? AND th.player_num = 2))""",
            (tournament["id"], name, name),
        ).fetchone()
        tournament_throws = conn.execute(
            """SELECT th.player_num, th.score, th.old_p1_score, th.old_p2_score
               FROM throws th JOIN matches m ON m.id = th.match_id
               WHERE m.tournament_id = ? AND m.status = 'finished'
                 AND ((m.p1_name = ? AND th.player_num = 1)
                   OR (m.p2_name = ? AND th.player_num = 2))""",
            (tournament["id"], name, name),
        ).fetchall()
        tournament_180s = sum(1 for throw in tournament_throws if throw["score"] == 180)
        tournament_finishes = [
            throw["score"] for throw in tournament_throws
            if throw["score"] == (
                throw["old_p1_score"] if throw["player_num"] == 1 else throw["old_p2_score"]
            ) and throw["score"] <= 170
        ]
        avg = round(totals[0] / totals[1], 1) if totals[1] else 0.0
        if not avg:
            manual = []
            for match in matches:
                manual_avg = match["p1_avg"] if match["p1_name"] == name else match["p2_avg"]
                if manual_avg:
                    manual.append(manual_avg)
            avg = round(sum(manual) / len(manual), 1) if manual else 0.0
        result = "Deelnemer"
        for match in reversed(matches):
            match_data = dict(match)
            match_data["player_name"] = name
            label = _finish_label(match_data)
            if label:
                result = label
                break
        if any(match["winner"] == name and match["stage"] == "Finale" for match in matches):
            result = "Winnaar"
        history.append({
            "id": tournament["id"], "name": tournament["name"],
            "main_name": tournament["main_name"], "season": tournament["season"],
            "status": tournament["status"], "average": avg, "result": result,
            "180s": tournament_180s,
            "highest_finish": max(tournament_finishes, default=0),
            "matches": [dict(match) for match in matches],
            "replay_matches": [dict(match) for match in replay_matches],
        })
    current = conn.execute(
        """SELECT t.id, t.name, t.main_name, t.season, t.status, p.poule,
                  s.status AS tournament_status
           FROM tournaments t
           JOIN players p ON p.tournament_id = t.id AND p.name = ?
           LEFT JOIN settings s ON s.tournament_id = t.id
           ORDER BY CASE WHEN s.status IN ('poules', 'knockout') THEN 0 ELSE 1 END,
                    t.updated_at DESC, t.id DESC
           LIMIT 1""",
        (name,),
    ).fetchone()
    current_data = None
    if current:
        current_matches = conn.execute(
            """SELECT id, stage, poule, board, p1_name, p2_name, p1_legs, p2_legs,
                      p1_score, p2_score, status, winner, round_num
               FROM matches
               WHERE tournament_id = ? AND (p1_name = ? OR p2_name = ?)
               ORDER BY id""",
            (current["id"], name, name),
        ).fetchall()
        current_match_dicts = [dict(match) for match in current_matches]
        live_match = next((match for match in current_matches if match["status"] == "active"), None)
        live_match_data = None
        if live_match:
            live_match_data = dict(live_match)
            live_match_data["stats"] = calculate_match_stats(conn, live_match["id"], live_match["p1_name"], live_match["p2_name"])
            live_match_data["turns"] = get_live_turns(conn, live_match)
        throw_rows = conn.execute(
            """SELECT th.player_num, th.score, th.old_p1_score, th.old_p2_score
               FROM throws th JOIN matches m ON m.id = th.match_id
               WHERE m.tournament_id = ? AND
                     ((m.p1_name = ? AND th.player_num = 1) OR
                      (m.p2_name = ? AND th.player_num = 2))""",
            (current["id"], name, name),
        ).fetchall()
        player_num_conditions = []
        for throw in throw_rows:
            old_score = throw["old_p1_score"] if throw["player_num"] == 1 else throw["old_p2_score"]
            player_num_conditions.append((throw["score"], old_score))
        current_stats = {
            "s180": sum(1 for score, _ in player_num_conditions if score == 180),
            "highest_finish": max(
                (score for score, old_score in player_num_conditions
                 if score == old_score and score <= 170),
                default=0,
            ),
        }
        manual_stats = conn.execute(
            """SELECT p1_name, p1_180s, p1_hf, p2_name, p2_180s, p2_hf
               FROM matches WHERE tournament_id = ? AND status = 'finished'
                 AND (p1_name = ? OR p2_name = ?)""",
            (current["id"], name, name),
        ).fetchall()
        for match in manual_stats:
            if match["p1_name"] == name:
                current_stats["s180"] += match["p1_180s"] or 0
                current_stats["highest_finish"] = max(current_stats["highest_finish"], match["p1_hf"] or 0)
            if match["p2_name"] == name:
                current_stats["s180"] += match["p2_180s"] or 0
                current_stats["highest_finish"] = max(current_stats["highest_finish"], match["p2_hf"] or 0)
        current_data = {
            "id": current["id"],
            "name": current["name"],
            "main_name": current["main_name"],
            "season": current["season"],
            "status": current["status"],
            "tournament_status": current["tournament_status"],
            "poule": current["poule"],
            "matches": current_match_dicts,
            "stats": current_stats,
            "live_match": live_match_data,
        }
    conn.close()
    summary = {
        "tournaments": len(history),
        "highest_finish": max([item["highest_finish"] for item in history] + [current_data["stats"]["highest_finish"] if current_data else 0]),
        "180s": sum(item["180s"] for item in history) + (current_data["stats"]["s180"] if current_data else 0),
        "best_result": next((item["result"] for item in history if item["result"] == "Winnaar"), history[0]["result"] if history else "Geen resultaat"),
        "average": round(sum(item["average"] for item in history if item["average"]) / max(1, sum(1 for item in history if item["average"])), 1),
    }
    return {"player": dict(player), "history": history, "current": current_data, "summary": summary}

@router.get("/api/live-tournaments")
async def list_live_tournaments():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    tournaments = [
        dict(row) for row in conn.execute(
            """SELECT t.id, t.name, t.main_name, t.season, s.status
               FROM tournaments t
               JOIN settings s ON s.tournament_id = t.id
               WHERE s.status IN ('poules', 'knockout')
               ORDER BY t.updated_at DESC, t.id"""
        ).fetchall()
    ]
    conn.close()
    return {"tournaments": tournaments}

@router.post("/api/tournaments")
async def create_tournament(request: Request):
    conn = get_db()
    user = current_user(request, conn)
    if not user or not user["can_tournament"]:
        conn.close()
        return tournament_error("Toernooibeheerdersrechten vereist.")
    payload = await request.json()
    name = str(payload.get("name", "")).strip()
    main_name = str(payload.get("main_name", "")).strip()
    season = str(payload.get("season", "")).strip()
    if not name:
        conn.close()
        return JSONResponse({"error": "Een naam is verplicht."}, status_code=400)
    tournament = create_tournament_service(conn, user, name, main_name, season)
    conn.close()
    return {"status": "ok", "tournament": tournament}

@router.patch("/api/tournaments/{tournament_id}")
async def update_tournament(tournament_id: int, request: Request):
    conn = get_db()
    user, tournament = get_owned_tournament(request, conn, tournament_id)
    if not tournament or not user or not user["can_tournament"]:
        conn.close()
        return tournament_error("Toernooibeheerdersrechten vereist.")
    payload = await request.json()
    tournament = dict(tournament)
    names = str(payload.get("name", tournament["name"])).strip()
    main_name = str(payload.get("main_name", tournament.get("main_name") or "")).strip()
    season = str(payload.get("season", tournament.get("season") or "")).strip()
    if not names:
        conn.close()
        return JSONResponse({"error": "Een toernooinaam is verplicht."}, status_code=400)
    scope_token = request_tournament_id.set(tournament_id)
    try:
        conn.execute(
            "UPDATE tournaments SET name = ?, main_name = ?, season = ?, updated_at = ? WHERE id = ?",
            (names[:120], main_name[:120] or None, season[:80] or None, int(time.time()), tournament_id),
        )
        conn.execute(
            "UPDATE settings SET name = ? WHERE tournament_id = ?",
            (names[:120], tournament_id),
        )
        conn.commit()
        updated = dict(conn.execute(
            "SELECT * FROM tournaments WHERE id = ?", (tournament_id,)
        ).fetchone())
    finally:
        request_tournament_id.reset(scope_token)
    conn.close()
    return {"status": "ok", "tournament": updated}

@router.post("/api/tournaments/{tournament_id}/select")
async def select_tournament(tournament_id: int, request: Request):
    conn = get_db()
    user, tournament = get_owned_tournament(request, conn, tournament_id)
    if not tournament:
        conn.close()
        return tournament_error("Toernooi niet gevonden of geen toegang.")
    conn.execute("UPDATE users SET active_tournament_id = ? WHERE id = ?", (tournament_id, user["id"]))
    conn.commit()
    conn.close()
    return {"status": "ok", "active_tournament_id": tournament_id}

@router.delete("/api/tournaments/{tournament_id}")
async def delete_tournament(tournament_id: int, request: Request):
    conn = get_db()
    user, tournament = get_owned_tournament(request, conn, tournament_id)
    if not tournament or not user or not user["can_tournament"]:
        conn.close()
        return tournament_error("Toernooibeheerdersrechten vereist.")
    scope_token = request_tournament_id.set(tournament_id)
    try:
        replacement_id = delete_tournament_service(
            conn, tournament_id, user["id"], user["id"], tournament
        )
    except Exception:
        conn.rollback()
        conn.close()
        raise
    finally:
        request_tournament_id.reset(scope_token)
    conn.close()
    await manager.broadcast()
    return {"status": "ok", "active_tournament_id": replacement_id}

@router.patch("/api/auth/profile")
async def update_profile(request: Request):
    conn = get_db()
    user = current_user(request, conn)
    if not user:
        conn.close()
        return tournament_error()
    payload = await request.json()
    name = str(payload.get("name", user["name"])).strip()
    if not name:
        conn.close()
        return JSONResponse({"error": "Naam is verplicht."}, status_code=400)
    if "password" in payload and payload["password"]:
        password = str(payload["password"])
        if len(password) < 8:
            conn.close()
            return JSONResponse({"error": "Een wachtwoord moet minimaal 8 tekens bevatten."}, status_code=400)
        salt, digest = hash_password(password)
        conn.execute("UPDATE users SET name = ?, password_salt = ?, password_hash = ? WHERE id = ?",
                     (name, salt, digest, user["id"]))
    else:
        conn.execute("UPDATE users SET name = ? WHERE id = ?", (name, user["id"]))
    conn.commit()
    conn.close()
    return {"status": "ok"}

@router.post("/api/auth/login")
async def auth_login(request: Request):
    payload = await request.json()
    username = str(payload.get("username", "")).strip().lower()
    password = str(payload.get("password", ""))
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE username = ? AND is_active = 1", (username,)).fetchone()
    if not user or not verify_password(password, user["password_salt"], user["password_hash"]):
        conn.close()
        return JSONResponse({"error": "Onjuiste gebruikersnaam of wachtwoord."}, status_code=401)
    user = ensure_user_tournament(conn, dict(user))
    token = create_session(conn, user["id"])
    conn.commit()
    conn.close()
    response = JSONResponse({"status": "ok"})
    response.set_cookie(
        "darts_session", token, httponly=True, secure=COOKIE_SECURE,
        samesite="lax", max_age=SESSION_TTL_SECONDS, path="/",
    )
    return response

@router.post("/api/auth/logout")
async def auth_logout(request: Request):
    token = request.cookies.get("darts_session")
    conn = get_db()
    if token:
        conn.execute("DELETE FROM auth_sessions WHERE token = ?", (token,))
        conn.commit()
    conn.close()
    response = JSONResponse({"status": "ok"})
    response.delete_cookie(
        "darts_session", path="/", secure=COOKIE_SECURE, httponly=True, samesite="lax"
    )
    return response

@router.get("/api/auth/users")
async def list_users(request: Request):
    if not require_permission(request, "can_manage_users"):
        return JSONResponse({"error": "Geen rechten."}, status_code=403)
    conn = get_db()
    users = [dict(row) for row in conn.execute(
        "SELECT id, name, username, can_settings, can_tournament, can_manage_users, is_active FROM users ORDER BY name"
    ).fetchall()]
    conn.close()
    for item in users:
        for field in ("can_settings", "can_tournament", "can_manage_users", "is_active"):
            item[field] = bool(item[field])
    return {"users": users}

@router.post("/api/auth/users")
async def create_user(request: Request):
    if not require_permission(request, "can_manage_users"):
        return JSONResponse({"error": "Geen rechten."}, status_code=403)
    payload = await request.json()
    name, username, password = (str(payload.get(key, "")).strip() for key in ("name", "username", "password"))
    if not name or not username or len(password) < 8:
        return JSONResponse({"error": "Naam, gebruikersnaam en een wachtwoord van minimaal 8 tekens zijn verplicht."}, status_code=400)
    salt, digest = hash_password(password)
    conn = get_db()
    can_settings = bool(payload.get("can_settings"))
    can_tournament = bool(payload.get("can_tournament")) or can_settings
    try:
        conn.execute(
            """INSERT INTO users (name, username, password_salt, password_hash, can_settings,
               can_tournament, can_manage_users, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (name, username.lower(), salt, digest, int(can_settings),
             int(can_tournament), int(bool(payload.get("can_manage_users"))), int(time.time())),
        )
        user_id = conn.execute("SELECT id FROM users WHERE username = ?", (username.lower(),)).fetchone()["id"]
        now = int(time.time())
        tournament_cursor = conn.execute(
            """INSERT INTO tournaments
               (owner_id, name, main_name, season, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'setup', ?, ?)""",
            (user_id, f"{name} Toernooi", name, None, now, now),
        )
        tournament_id = tournament_cursor.lastrowid
        conn.execute(
            """INSERT INTO settings
               (id, tournament_id, name, num_boards, num_poules, legs_poule,
                legs_r16, legs_r8, legs_qf, legs_sf, legs_final, start_score, status)
               VALUES (?, ?, ?, 4, 8, 3, 3, 5, 5, 7, 7, 501, 'setup')""",
            (tournament_id, tournament_id, f"{name} Toernooi"),
        )
        conn.execute("UPDATE users SET active_tournament_id = ? WHERE id = ?", (tournament_id, user_id))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return JSONResponse({"error": "Deze gebruikersnaam bestaat al."}, status_code=409)
    conn.close()
    return {"status": "ok"}

@router.patch("/api/auth/users/{user_id}")
async def update_user(user_id: int, request: Request):
    actor = require_permission(request, "can_manage_users")
    if not actor:
        return JSONResponse({"error": "Geen rechten."}, status_code=403)
    payload = await request.json()
    if user_id == actor["id"] and payload.get("can_manage_users") is False:
        return JSONResponse({"error": "Je kunt je eigen beheerdersrecht niet intrekken."}, status_code=400)
    names = [field for field in ("can_settings", "can_tournament", "can_manage_users", "is_active") if field in payload]
    if not names:
        return {"status": "ok"}
    conn = get_db()
    conn.execute(
        f"UPDATE users SET {', '.join(field + ' = ?' for field in names)} WHERE id = ?",
        (*[int(bool(payload[field])) for field in names], user_id),
    )
    conn.commit()
    conn.close()
    return {"status": "ok"}
