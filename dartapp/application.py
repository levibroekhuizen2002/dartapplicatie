"""FastAPI application composition and process entry point."""

import os
import uvicorn

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from .controllers import accounts, matches, pages, tournaments
from .models.database import init_db, request_tournament_id, set_request_tournament
from .models.tournament import normalize_existing_loser_brackets
from .views.assets import STATIC_DIR, ensure_local_scripts

ensure_local_scripts()
init_db()

app = FastAPI()
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
allowed_origins = [
    origin.strip().rstrip("/")
    for origin in os.environ.get("DARTAPP_CORS_ORIGINS", "").split(",")
    if origin.strip()
]
if "*" in allowed_origins:
    raise RuntimeError("DARTAPP_CORS_ORIGINS must list explicit origins; '*' is not allowed.")
if allowed_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Content-Type"],
    )

async def add_no_cache_headers(request: Request, call_next):
    token = request_tournament_id.set(set_request_tournament(request))
    try:
        response = await call_next(request)
    finally:
        request_tournament_id.reset(token)
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

app.middleware("http")(add_no_cache_headers)

app.include_router(pages.router)
app.include_router(accounts.router)
app.include_router(tournaments.router)
app.include_router(matches.router)

@app.on_event("startup")
def startup_maintenance():
    normalize_existing_loser_brackets()


def run():
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        lokaal_ip = s.getsockname()[0]
        s.close()
        print(f"\n==================================================")
        print(f"  DEVIL DARTS LOPIK - SERVER ONLINE")
        print(f"  > PC / Hoofdscherm: http://localhost:8000")
        print(f"  > Baan 1 Terminal:  http://{lokaal_ip}:8000/?board=1")
        print(f"  > Baan 2 Terminal:  http://{lokaal_ip}:8000/?board=2")
        print(f"  > Live TV-Scherm:   http://{lokaal_ip}:8000/?tab=live")
        print(f"==================================================\n")
    except:
        pass
    uvicorn.run(app, host="0.0.0.0", port=8000)
