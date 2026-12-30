"""Pages that take a new person from an empty install to their provider's channels."""
import asyncio
import logging

from fastapi import APIRouter, BackgroundTasks, Form
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

import channel_picker
import m3u_browser_index
import provider_page
import provider_setup
import tvapp_routes
from models import SessionLocal
from simple_view import templates

logger = logging.getLogger(__name__)
router = APIRouter()
PROGRESS = "/setup/progress"


def next_page() -> str | None:
    """The setup page this install still needs, if any."""
    with SessionLocal() as db:
        state, _ = provider_setup.state(db)
    if state == provider_setup.DONE:
        return None
    return PROGRESS if state else "/setup"


@router.get("/setup", response_class=HTMLResponse)
def setup_page():
    with SessionLocal() as db:
        state, item = provider_setup.state(db)
        if state not in ("", provider_setup.FAILED):
            return RedirectResponse("/" if state == provider_setup.DONE else PROGRESS, status_code=303)
        # The password is never sent back to the page.
        known = {"server": item.server_url, "username": item.username, "streams": item.max_sessions} if item else {}
    return HTMLResponse(templates.get_template("setup_provider.html").render({"known": known}))


@router.post("/setup/test")
def setup_test(server: str = Form(""), username: str = Form(""), password: str = Form("")):
    answer, _ = provider_setup.check(server, username, password)
    return {key: answer[key] for key in ("ok", "message", "streams") if key in answer}


@router.post("/setup/provider")
def setup_provider(server: str = Form(""), username: str = Form(""), password: str = Form(""),
                   streams: str = Form("1")):
    answer, login = provider_setup.check(server, username, password)
    if not answer["ok"]:
        return {"ok": False, "message": answer["message"]}
    if not provider_setup.save_provider(login, answer, int(streams) if streams.isdecimal() else 1):
        return {"ok": False, "message": "This app already has a provider. Open the Home page."}
    return {"ok": True, "next": PROGRESS}


@router.get(PROGRESS, response_class=HTMLResponse)
def progress_page():
    if next_page() == "/setup":
        return RedirectResponse("/setup", status_code=303)
    provider_setup.resume()
    return HTMLResponse(templates.get_template("setup_progress.html").render({}))


@router.get("/setup/status")
def setup_status():
    provider_setup.resume()
    return provider_setup.progress()


@router.post("/setup/retry")
def setup_retry():
    provider_setup.retry()
    return RedirectResponse(PROGRESS, status_code=303)


@router.get("/setup/channels", response_class=HTMLResponse)
def channels_page():
    if page := next_page():
        return RedirectResponse(page, status_code=303)
    return HTMLResponse(templates.get_template("setup_channels.html").render(
        {"kinds": [(key, label) for key, label, _, _ in channel_picker.KINDS]}))


def _provider():
    """The provider to pick from, and its login, which must not reach the page inside a picture address."""
    with SessionLocal() as db:
        item = provider_page.current(db)
        return (item.id, [item.username, item.user_pass]) if item else (None, [])


async def _index(item_id: int):
    index = await m3u_browser_index.get_browser_index(item_id)
    return index.db_path, tuple(index.fingerprint)


NOT_READY = JSONResponse({"ok": False, "message": "The channel list isn't ready yet. Try again in a minute."})


@router.post("/setup/channels/find")
async def find_channels(kinds: list[str] = Form([]), local: str = Form("", max_length=200)):
    item_id, private = await asyncio.to_thread(_provider)
    try:
        path, stamp = await _index(item_id)
    except (OSError, RuntimeError) as exc:
        logger.warning(f"Channel picker: no channel index for provider {item_id}: {exc}")
        return NOT_READY
    groups = await asyncio.to_thread(channel_picker.find, path, kinds, local, stamp)
    for group in groups:
        for channel in group["channels"]:
            channel["logo"] = tvapp_routes._picture(channel["logo"], private)
    return {"ok": True, "groups": groups}


class Chosen(BaseModel):
    name: str = Field(min_length=1, max_length=300)
    number: int = Field(ge=1, le=9999)


@router.post("/setup/channels")
async def add_channels(chosen: list[Chosen], background_tasks: BackgroundTasks):
    item_id, _ = await asyncio.to_thread(_provider)
    try:
        path, stamp = await _index(item_id)
        added = await channel_picker.add(path, [channel.model_dump() for channel in chosen], stamp)
    except (OSError, RuntimeError) as exc:
        logger.error(f"Channel picker: could not add channels: {exc}")
        return NOT_READY
    if added:
        import routes       # routes imports this module
        background_tasks.add_task(routes._do_epg_refresh)
    words = f"{added} channel{'' if added == 1 else 's'} added. The TV guide follows in a few minutes."
    return {"ok": True, "added": added, "message": words if added else "Those channels were already there."}
