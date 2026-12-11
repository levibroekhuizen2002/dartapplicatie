"""Persistent audit events for important tournament mutations."""

import json
import time


def record_audit_event(
    conn,
    tournament_id,
    actor_user_id,
    action,
    entity_type,
    entity_id=None,
    before=None,
    after=None,
):
    conn.execute(
        """INSERT INTO tournament_audit_log
           (tournament_id, actor_user_id, action, entity_type, entity_id,
            before_json, after_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            int(tournament_id),
            actor_user_id,
            str(action),
            str(entity_type),
            str(entity_id) if entity_id is not None else None,
            json.dumps(before, ensure_ascii=False, sort_keys=True, default=str)
            if before is not None else None,
            json.dumps(after, ensure_ascii=False, sort_keys=True, default=str)
            if after is not None else None,
            int(time.time()),
        ),
    )


def list_audit_events(conn, tournament_id, limit=100):
    return conn.execute(
        """SELECT id, actor_user_id, action, entity_type, entity_id,
                  before_json, after_json, created_at
           FROM tournament_audit_log
           WHERE tournament_id = ?
           ORDER BY created_at DESC, id DESC
           LIMIT ?""",
        (int(tournament_id), int(limit)),
    ).fetchall()
