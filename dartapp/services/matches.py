"""Transactional match-management use cases."""

from ..models.tournament import advance_match_result, assign_next_matches_to_boards
from .audit import record_audit_event


def override_match_result(conn, match, data, tournament_id, actor_user_id):
    match_id = match["id"]
    before = dict(match)
    p1_legs = int(data["p1_legs"])
    p2_legs = int(data["p2_legs"])
    p1_name, p2_name = match["p1_name"], match["p2_name"]
    winner = p1_name if p1_legs > p2_legs else (p2_name if p2_legs > p1_legs else None)

    conn.execute(
        """UPDATE matches
           SET p1_legs = ?, p2_legs = ?, status = 'finished', winner = ?, board = NULL,
               p1_avg = ?, p2_avg = ?, p1_180s = ?, p2_180s = ?,
               p1_hf = ?, p2_hf = ?, is_manual = 1
           WHERE id = ?""",
        (
            p1_legs, p2_legs, winner,
            float(data.get("p1_avg") or 0.0), float(data.get("p2_avg") or 0.0),
            int(data.get("p1_180s") or 0), int(data.get("p2_180s") or 0),
            int(data.get("p1_hf") or 0), int(data.get("p2_hf") or 0),
            match_id,
        ),
    )
    if p1_name:
        conn.execute(
            "UPDATE players SET total_180s = total_180s + ?, "
            "highest_finish = MAX(highest_finish, ?) WHERE name = ?",
            (int(data.get("p1_180s") or 0), int(data.get("p1_hf") or 0), p1_name),
        )
    if p2_name:
        conn.execute(
            "UPDATE players SET total_180s = total_180s + ?, "
            "highest_finish = MAX(highest_finish, ?) WHERE name = ?",
            (int(data.get("p2_180s") or 0), int(data.get("p2_hf") or 0), p2_name),
        )

    after = dict(conn.execute(
        "SELECT * FROM matches WHERE id = ?", (match_id,)
    ).fetchone())
    record_audit_event(
        conn,
        tournament_id,
        actor_user_id,
        "match.result_overridden",
        "match",
        match_id,
        before=before,
        after=after,
    )
    conn.commit()
    advance_match_result(conn, match, winner)
    assign_next_matches_to_boards(conn)
    conn.commit()
