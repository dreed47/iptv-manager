"""
update_routes.py — Tells the dashboard when a newer release is on GitHub. Nothing here installs it.
"""
import os

from fastapi import APIRouter

from updates import Updates

router = APIRouter()
updates = Updates(on=os.getenv("UPDATE_CHECK", "on").strip().lower() != "off",
                  beta=os.getenv("UPDATE_BETA", "").strip().lower() == "on")


@router.get("/api/update")
def api_update():
    # The command that updates this install, when IPTV Me came with it.
    return {**updates.state(), "command": os.getenv("UPDATE_COMMAND", "")}
