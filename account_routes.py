"""
account_routes.py — Says which provider accounts are refused, for the Home page and IPTV Me.
"""
from fastapi import APIRouter

import account_health

router = APIRouter()


@router.get("/api/accounts/problems")
def account_problems():
    return {"problems": account_health.problems()}
