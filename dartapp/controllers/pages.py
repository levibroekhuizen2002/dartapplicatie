import html
import os
import time

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from ..models.database import get_db
from ..models.tournament import calculate_hall_of_fame, calculate_standings
from ..views.assets import LOGO_PATH, TAILWIND_PATH, VUE_PATH
from ..views.page import HTML_TEMPLATE

router = APIRouter()

@router.api_route("/favicon.ico", methods=["GET", "HEAD"])
def get_favicon():
    logo_path = LOGO_PATH
    if os.path.exists(logo_path):
        return FileResponse(logo_path, media_type="image/jpeg")
    return HTMLResponse("", status_code=204)

@router.get("/api/tournament-report")
def tournament_report(request: Request, format: str = "html"):
    conn = get_db()
    c = conn.cursor()
    settings = c.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    matches = []
    for row in c.execute(
        "SELECT id, stage, poule, p1_name, p2_name, p1_legs, p2_legs, best_of, status, winner, writer_name "
        "FROM matches WHERE status = 'finished' ORDER BY id"
    ).fetchall():
        matches.append(dict(row))
    final = next((match for match in reversed(matches) if match["stage"] == "Finale"), None)
    if not final:
        conn.close()
        if format.lower() == "json":
            return JSONResponse({"available": False, "winner": None}, status_code=404)
        return HTMLResponse(
            "<!doctype html><html lang=\"nl\"><head><meta charset=\"utf-8\"><title>Eindrapport</title>"
            "<style>body{font-family:Arial,sans-serif;background:#111;color:#eee;max-width:700px;margin:64px auto;text-align:center}</style>"
            "</head><body><h1>Het eindrapport is nog niet beschikbaar</h1>"
            "<p>Het eindrapport verschijnt nadat de finale is gespeeld.</p></body></html>",
            status_code=404,
        )
    report = {
        "tournament": dict(settings) if settings else {},
        "winner": final["winner"],
        "final": final,
        "standings": calculate_standings(conn),
        "hall_of_fame": calculate_hall_of_fame(conn),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    conn.close()
    if format.lower() == "json":
        return report
    title = html.escape(report["tournament"].get("name") or "Darttoernooi")
    winner = html.escape(report["winner"] or "Onbekend")
    hof = report["hall_of_fame"]
    highest_avg = hof["by_avg"][0] if hof["by_avg"] else {"name": "-", "avg": 0}
    highest_finish = hof["by_hf"][0] if hof["by_hf"] else {"name": "-", "hf": 0}
    most_180s = hof["by_180s"][0] if hof["by_180s"] else {"name": "-", "s180": 0}
    return HTMLResponse(
        f"""<!doctype html><html lang="nl"><head><meta charset="utf-8"><title>Eindrapport {title}</title>
        <style>body{{font-family:Arial,sans-serif;background:#111;color:#eee;max-width:1100px;margin:32px auto;padding:0 20px}}
        h1{{color:#ef4444}} .card{{padding:16px;background:#1f1f1f;border-left:4px solid #ef4444;margin:12px 0;font-size:20px}}
        .label{{display:block;color:#a1a1aa;font-size:12px;text-transform:uppercase;margin-bottom:4px}}</style></head>
        <body><h1>{title} — Eindrapport</h1>
        <div class="card"><span class="label">Winnaar</span><strong>{winner}</strong></div>
        <div class="card"><span class="label">Hoogste toernooigemiddelde</span><strong>{html.escape(highest_avg['name'])}</strong> — {highest_avg['avg']}</div>
        <div class="card"><span class="label">Hoogste finish</span><strong>{html.escape(highest_finish['name'])}</strong> — {highest_finish['hf']}</div>
        <div class="card"><span class="label">Meeste 180s</span><strong>{html.escape(most_180s['name'])}</strong> — {most_180s['s180']}</div>
        <p style="color:#888">Gegenereerd op {html.escape(report["generated_at"])}</p></body></html>"""
    )

@router.get("/logo.jpg")
def serve_logo():
    logo_path = LOGO_PATH
    if os.path.exists(logo_path):
        return FileResponse(logo_path)
    return HTMLResponse("Logo niet gevonden.", status_code=404)

@router.api_route("/vue.js", methods=["GET", "HEAD"])
def serve_vue():
    if os.path.exists(VUE_PATH):
        return FileResponse(VUE_PATH, media_type="application/javascript; charset=utf-8")
    return HTMLResponse("console.error('Vue niet lokaal gevonden');", status_code=404)

@router.api_route("/tailwind.css", methods=["GET", "HEAD"])
def serve_tailwind():
    if os.path.exists(TAILWIND_PATH):
        return FileResponse(TAILWIND_PATH, media_type="text/css; charset=utf-8")
    return HTMLResponse("/* Tailwind niet lokaal gevonden */", status_code=404)

@router.get("/")
def get_index():
    return HTMLResponse(HTML_TEMPLATE)

@router.get("/tab={tab}")
@router.get("/tab/{tab}")
def get_tab(tab: str):
    if tab not in ("setup", "schema", "tablet", "live", "stats", "players", "profile"):
        return HTMLResponse(HTML_TEMPLATE)
    return HTMLResponse(HTML_TEMPLATE)
