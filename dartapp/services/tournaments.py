"""Transactional tournament-directory use cases."""

import time

from .audit import record_audit_event


def create_tournament(conn, user, name, main_name, season):
    now = int(time.time())
    cursor = conn.execute(
        """INSERT INTO tournaments
           (owner_id, name, main_name, season, status, created_at, updated_at)
           VALUES (?, ?, ?, ?, 'setup', ?, ?)""",
        (user["id"], name[:120], main_name[:120] or None, season[:80] or None, now, now),
    )
    tournament_id = cursor.lastrowid
    conn.execute(
        """INSERT INTO settings
           (id, tournament_id, name, num_boards, num_poules, legs_poule,
            legs_r16, legs_r8, legs_qf, legs_sf, legs_final, start_score, status)
           VALUES (?, ?, ?, 0, 8, 3, 3, 5, 5, 7, 7, 501, 'setup')""",
        (tournament_id, tournament_id, name[:120]),
    )
    conn.execute(
        "UPDATE users SET active_tournament_id = ? WHERE id = ?",
        (tournament_id, user["id"]),
    )
    record_audit_event(
        conn,
        tournament_id,
        user["id"],
        "tournament.created",
        "tournament",
        tournament_id,
        after={"name": name[:120], "main_name": main_name[:120] or None, "season": season[:80] or None},
    )
    conn.commit()
    return dict(conn.execute(
        "SELECT * FROM tournaments WHERE id = ?", (tournament_id,)
    ).fetchone())


def delete_tournament(conn, tournament_id, owner_id, actor_user_id, tournament):
    conn.execute("BEGIN IMMEDIATE")
    try:
        counts = {
            table: conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE tournament_id = ?",
                (tournament_id,),
            ).fetchone()[0]
            for table in ("throws", "matches", "players", "settings")
        }
        record_audit_event(
            conn,
            tournament_id,
            actor_user_id,
            "tournament.deleted",
            "tournament",
            tournament_id,
            before={"tournament": tournament, "counts": counts},
            after=None,
        )
        conn.execute(
            "DELETE FROM tournament_board_tokens WHERE tournament_id = ?",
            (tournament_id,),
        )
        for table in ("throws", "matches", "players", "settings"):
            conn.execute(f"DELETE FROM {table} WHERE tournament_id = ?", (tournament_id,))
        conn.execute(
            "DELETE FROM tournaments WHERE id = ? AND owner_id = ?",
            (tournament_id, owner_id),
        )
        replacement = conn.execute(
            "SELECT id FROM tournaments WHERE owner_id = ? "
            "ORDER BY updated_at DESC, id LIMIT 1",
            (owner_id,),
        ).fetchone()
        replacement_id = replacement["id"] if replacement else None
        conn.execute(
            "UPDATE users SET active_tournament_id = ? WHERE id = ?",
            (replacement_id, owner_id),
        )
        conn.commit()
        return replacement_id
    except Exception:
        conn.rollback()
        raise
