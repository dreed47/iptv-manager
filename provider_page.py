"""Simple view's Home and Provider pages: one provider, in plain words."""
import os
import sqlite3
import urllib.parse
from contextlib import closing

from fastapi import APIRouter, Form
from fastapi.responses import HTMLResponse, RedirectResponse

import account_health
import config
import provider_login
import provider_setup
import xtream_server_routes as xtream
from models import Item, SessionLocal, get_app_config
from services import get_item_context, update_item
from simple_view import templates

router = APIRouter()


def current(db) -> Item | None:
    """The provider behind the channels: the chosen one, else the first that is on."""
    chosen = get_app_config(db, "hdhr_provider_id") or ""
    item = db.query(Item).filter(Item.id == int(chosen)).first() if chosen.isdecimal() else None
    return (item or db.query(Item).filter(Item.enabled.is_(True)).order_by(Item.id).first()
            or db.query(Item).order_by(Item.id).first())


def _titles(item_id: int) -> dict[str, int]:
    """How many movies and series the provider has, from the saved catalog if there is one."""
    path = os.path.join(config.M3U_DIR, f"catalog_{item_id}.db")
    if not os.path.exists(path):
        return {}
    try:
        with closing(sqlite3.connect(f"file:{urllib.parse.quote(path)}?mode=ro", uri=True, timeout=2)) as con:
            return dict(con.execute("SELECT stream_type, COUNT(*) FROM streams WHERE item_id = ? GROUP BY stream_type",
                                    (item_id,)))
    except sqlite3.Error:
        return {}


def home(channels: int) -> dict:
    """What Simple view's Home page shows about the provider and its lists."""
    with SessionLocal() as db:
        item = current(db)
        provider = get_item_context(db, "", config.M3U_DIR, item=item) if item else None
    return {"provider": provider, "channels": channels, "titles": _titles(provider["id"]) if provider else {},
            "ready": bool(provider) and xtream.catalog_ready(provider["id"])}


@router.get("/provider", response_class=HTMLResponse)
def provider(error: str = None, success: str = None):
    with SessionLocal() as db:
        item = current(db)
        if not item:
            return RedirectResponse("/setup", status_code=303)
        page = {
            # The password is never sent back to the page.
            "known": {"server": item.server_url, "username": item.username, "streams": item.max_sessions},
            "provider": get_item_context(db, "", config.M3U_DIR, item=item),
            "others": db.query(Item).count() - 1,
        }
    return HTMLResponse(templates.get_template("provider.html").render(
        friendly_name=config.HDHR_FRIENDLY_NAME, page_title="Provider", active_page="provider",
        error=error, success=success, **page))


def _check(item: Item, server: str, username: str, password: str):
    """Test the typed login. An empty password means the saved one."""
    typed, _ = provider_setup.read_login(server, username, password)
    return provider_setup.check(server, username, password if typed.password else item.user_pass)


@router.post("/provider/test")
def provider_test(server: str = Form(""), username: str = Form(""), password: str = Form("")):
    with SessionLocal() as db:
        item = current(db)
        if not item:
            return {"ok": False, "message": "There is no provider yet. Open the Home page."}
        answer, _ = _check(item, server, username, password)
    return {key: answer[key] for key in ("ok", "message", "streams") if key in answer}


@router.post("/provider")
def provider_save(server: str = Form(""), username: str = Form(""), password: str = Form(""),
                  streams: str = Form("1")):
    with SessionLocal() as db:
        item = current(db)
        if not item:
            return {"ok": False, "message": "There is no provider yet. Open the Home page."}
        answer, login = _check(item, server, username, password)
        if not answer["ok"]:
            return {"ok": False, "message": answer["message"]}
        old = provider_login.Login.of(item)
        most = int(streams) if streams.isdecimal() else 1
        item = update_item(db, item.id, server_url=login.server, username=login.username, user_pass=login.password,
                           max_sessions=min(max(most, 1), 50))
        if not item:
            return {"ok": False, "message": "That could not be saved. Try again."}
        item.provider_status, item.provider_exp_date = answer["status"], answer["ends"]
        db.commit()
        number, new = item.id, provider_login.Login.of(item)
    account_health.forget(number)
    # Live TV keeps working: the saved lists move to the new login.
    if not provider_login.apply_change(number, old, new):
        return {"ok": True, "next": "/provider?error=" + urllib.parse.quote(
            "Saved, but the channel lists still have the old login. Select Get the lists now.")}
    said = "Saved."
    if old.server_url != new.server_url:
        said += " If this is a different provider, select Get the lists now."
    return {"ok": True, "next": "/provider?success=" + urllib.parse.quote(said)}
