"""Simple view: a short menu for homes with one provider. It only hides pages. Nothing is
deleted, and every page still opens at its own address."""
from fastapi import APIRouter, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.exc import OperationalError

import config
import iptv_me
import vpn_manager
from models import SessionLocal, get_app_config, set_app_config

KEY = "simple_view"
# key (a page's active_page), address, icon, name, short name for phones
MENU = (
    ("dashboard", "/", "🏠", "Home", "Home"),
    ("channels", "/channels", "📺", "Channels", "Channels"),
    ("library", "/library", "🎬", "Movies and series", "Movies"),
    ("provider", "/provider", "📡", "Provider", "Provider"),
    ("more", "/more", "✨", "What else it can do", "More"),
)
_NEXT = ("/", "/providers", "/providers/new")

router = APIRouter()


def is_on() -> bool:
    """Off unless someone turned it on, or the install began with the setup pages."""
    try:
        with SessionLocal() as db:
            return get_app_config(db, KEY) == "1"
    except OperationalError:
        return False


# Every page uses these templates, so each one can ask which view is on.
templates = Jinja2Templates(directory="templates")
templates.env.globals.update(simple_view=is_on, simple_menu=MENU)


@router.get("/more", response_class=HTMLResponse)
def more():
    """What the full view adds, in plain words. The page is in both menus."""
    together = bool(config.IPTV_ME_URL)
    return HTMLResponse(templates.get_template("more.html").render(
        friendly_name=config.HDHR_FRIENDLY_NAME, page_title="What else it can do", active_page="more",
        address=config.ADVERTISED_BASE_URL, together=together, vpn_ready=vpn_manager.device_ready(),
        iptv_me_page=iptv_me.page_address() if together else ""))


@router.post("/view")
def change_view(simple: str = Form("0"), next: str = Form("/")):
    with SessionLocal() as db:
        set_app_config(db, KEY, "1" if simple == "1" else "0")
    return RedirectResponse(next if next in _NEXT else "/", status_code=303)
