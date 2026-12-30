"""Pages that take a new person from an empty install to their provider's channels."""
from fastapi import APIRouter, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

import provider_setup
from models import SessionLocal

router = APIRouter()
templates = Jinja2Templates(directory="templates")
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
