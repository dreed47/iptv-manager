"""
update_routes.py — Tells the dashboard when a newer release is on GitHub. Nothing here installs it.
"""
import os

from fastapi import APIRouter

from updates import Updates

router = APIRouter()
BETA = os.getenv("UPDATE_BETA", "").strip().lower()
updates = {name: Updates(on=os.getenv("UPDATE_CHECK", "on").strip().lower() != "off", beta=name == "on") for name in ("on", "off")}


@router.get("/api/update")
def api_update(beta: str = ""):
    # IPTV Me has the switch for beta versions, and says how it is set when it asks for both apps.
    kind = beta if beta in updates else "on" if BETA == "on" else "off"
    # The command that updates this install, when IPTV Me came with it.
    return {**updates[kind].state(), "command": os.getenv("UPDATE_COMMAND", "")}
