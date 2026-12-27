"""
update_routes.py — Tells the dashboard when a newer release is on GitHub. Nothing here installs it.
"""
import os

from fastapi import APIRouter

from updates import Updates

router = APIRouter()
updates = Updates(on=os.getenv("UPDATE_CHECK", "on").strip().lower() != "off")


@router.get("/api/update")
def api_update():
    return updates.state()
