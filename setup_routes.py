"""Pages that take a new person from an empty install to their provider's channels."""
import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

import channel_picker
import config
import hdhomerun_routes
import iptv_me
import m3u_browser_index
import network_address
import provider_page
import provider_setup
import setup_steps
import tvapp_routes
from models import Item, SessionLocal, get_db
from services import get_item_context
from streaming.browser_ts import BrowserResponse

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
def setup_page(success: str = ""):
    """The first step. Later it shows the provider that is already here, and changes only its login."""
    with SessionLocal() as db:
        state, item = provider_setup.state(db)
        if state == provider_setup.DONE:
            return _provider_done(db, success)
        if state not in ("", provider_setup.FAILED):
            return RedirectResponse(PROGRESS, status_code=303)
        # The password is never sent back to the page.
        known = {"server": item.server_url, "username": item.username, "streams": item.max_sessions} if item else {}
    return setup_steps.render("setup_provider.html", "provider", known=known)


def _provider_done(db: Session, success: str):
    item = provider_page.current(db)
    values = {"accounts": db.query(Item).count(), "success": success, "provider": None}
    if item:
        # The password is never sent back to the page.
        values |= {"provider": get_item_context(db, "", config.M3U_DIR, item=item),
                   "known": {"server": item.server_url, "username": item.username, "streams": item.max_sessions}}
    return setup_steps.render("setup_provider_done.html", "provider", **values)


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


@router.post("/setup/login")
def setup_login(server: str = Form(""), username: str = Form(""), password: str = Form(""), streams: str = Form("1")):
    """A new login from the first step. It stays in the setup, unless the Provider page has more to say."""
    answer = provider_page.provider_save(server, username, password, streams)
    if answer.get("next") == "/provider?success=Saved.":
        answer["next"] = "/setup?success=Saved."
    return answer


@router.get(PROGRESS, response_class=HTMLResponse)
def progress_page():
    if next_page() == "/setup":
        return RedirectResponse("/setup", status_code=303)
    provider_setup.resume()
    if not next_page():
        return RedirectResponse("/setup", status_code=303)
    return setup_steps.render("setup_progress.html", "provider")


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
    return setup_steps.render("setup_channels.html", "channels",
                              kinds=[(key, label) for key, label, _, _ in channel_picker.KINDS],
                              after_try=setup_steps.after("try"))     # without channels there is nothing to try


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
        background_tasks.add_task(iptv_me.connect)
        background_tasks.add_task(routes._do_epg_refresh)
    words = f"{added} channel{'' if added == 1 else 's'} added. The TV guide follows in a few minutes."
    return {"ok": True, "added": added, "message": words if added else "Those channels were already there."}


@router.get("/setup/try", response_class=HTMLResponse)
def try_page(db: Session = Depends(get_db)):
    if page := next_page():
        return RedirectResponse(page, status_code=303)
    channels = [{"number": c["GuideNumber"], "name": c["GuideName"]} for c in hdhomerun_routes.load_channel_lineup(db)]
    return setup_steps.render("setup_try.html", "try", channels=channels)


@router.post("/setup/tried")
def tried():
    """The page says that a channel played."""
    setup_steps.remember(setup_steps.TRIED)
    return {"ok": True}


@router.get("/setup/try/{number:path}")
async def try_channel(number: str, request: Request, db: Session = Depends(get_db)):
    """The channel for this browser. The page only sees the status: 409 means every stream is in use."""
    try:
        source = await hdhomerun_routes.stream_channel(number, request, reserve=0, db=db)
    except HTTPException as exc:
        busy = exc.status_code == 429 or "in use" in str(exc.detail)
        raise HTTPException(status_code=409 if busy else 502, detail=exc.detail)
    return BrowserResponse(source)


def _iptv_me_step(template: str, step: str, **values):
    if not config.IPTV_ME_URL:
        return RedirectResponse("/setup/tv", status_code=303)
    return setup_steps.render(template, step, **values)


@router.get("/setup/people", response_class=HTMLResponse)
def people_page():
    """Who watches TV? Only when IPTV Me came with this app."""
    if page := next_page():
        return RedirectResponse(page, status_code=303)
    return _iptv_me_step("setup_people.html", "people")


class Watcher(BaseModel):
    name: str = Field(max_length=100)
    kids: bool = False


@router.post("/setup/people")
def add_people(people: Annotated[list[Watcher], Body(min_length=1, max_length=12)]):
    if not config.IPTV_ME_URL:
        raise HTTPException(status_code=404)
    problem = iptv_me.add_people([person.model_dump() for person in people])
    return {"ok": not problem, "message": problem}


@router.get("/setup/popular", response_class=HTMLResponse)
def popular_page():
    """The free TMDB key for the streaming rows. Only when IPTV Me came with this app."""
    if page := next_page():
        return RedirectResponse(page, status_code=303)
    return _iptv_me_step("setup_popular.html", "popular")


class Key(BaseModel):
    key: str = Field(max_length=500)


@router.post("/setup/popular")
def save_key(body: Key):
    if not config.IPTV_ME_URL:
        raise HTTPException(status_code=404)
    problem = iptv_me.save_key(body.key)
    return {"ok": not problem, "message": problem}


@router.get("/setup/teams", response_class=HTMLResponse)
def teams_page():
    """The favorite teams for Games. Only when IPTV Me came with this app."""
    if page := next_page():
        return RedirectResponse(page, status_code=303)
    return _iptv_me_step("setup_teams.html", "teams", sports=iptv_me.sports())


class FavoriteTeam(BaseModel):
    sport: str = Field(max_length=20, pattern="^[a-z]+$")
    team: str = Field(max_length=20, pattern="^[A-Za-z0-9&-]+$")


@router.post("/setup/teams")
def add_teams(teams: Annotated[list[FavoriteTeam], Body(max_length=100)]):
    if not config.IPTV_ME_URL:
        raise HTTPException(status_code=404)
    problem = iptv_me.add_teams([team.model_dump() for team in teams])
    return {"ok": not problem, "message": problem}


def _set_up_iptv_me():
    """On the last page, when all channels are picked."""
    if iptv_me.connect():
        with SessionLocal() as db:
            numbers = [channel["GuideNumber"] for channel in hdhomerun_routes.load_channel_lineup(db)]
        iptv_me.first_favorites(numbers)


@router.get("/setup/tv", response_class=HTMLResponse)
def tv_page(request: Request, background_tasks: BackgroundTasks, error: str = "", success: str = ""):
    if page := next_page():
        return RedirectResponse(page, status_code=303)
    host_header = request.headers.get("host")
    network_address.learn(host_header)
    background_tasks.add_task(_set_up_iptv_me)
    page = setup_steps.render(
        "setup_tv.html", "tv", address=config.ADVERTISED_BASE_URL, host=config.HDHR_ADVERTISE_HOST,
        known=network_address.is_known(), address_question=network_address.question(host_header), address_page="tv",
        tv_address=iptv_me.tv_address(), error=error, success=success)
    page.background = background_tasks
    return page


@router.post("/setup/tv")
def tv_connected():
    setup_steps.remember(setup_steps.TV)
    return RedirectResponse(setup_steps.FINISH, status_code=303)


@router.get(setup_steps.FINISH, response_class=HTMLResponse)
def finish_page():
    if page := next_page():
        return RedirectResponse(page, status_code=303)
    return setup_steps.render("setup_finish.html", "")
