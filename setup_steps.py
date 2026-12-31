"""The steps of the setup: their order, what is already done, and the page frame they share."""
from dataclasses import dataclass

from fastapi.responses import HTMLResponse

import config
import hdhomerun_routes
import iptv_me
import network_address
import provider_setup
from models import SessionLocal, get_app_config, set_app_config
from simple_view import templates

FINISH = "/setup/finish"
TRIED = "setup_tried"       # a channel played in the browser
TV = "setup_tv"             # the person said that the TV is connected


@dataclass
class Step:
    key: str
    name: str               # in the step bar
    title: str
    href: str
    done: bool = False


# key, name in the bar, title, and whether the step needs IPTV Me on this computer
STEPS = [
    ("provider", "Provider", "Your provider", False),
    ("channels", "Channels", "Pick your channels", False),
    ("try", "Try", "Try a channel", False),
    ("people", "People", "Who watches TV?", True),
    ("popular", "Streaming", "Popular on streaming services", True),
    ("teams", "Teams", "Your teams", True),
    ("tv", "TV", "Connect your TV", False),
]


def _href(key: str) -> str:
    return "/setup" if key == "provider" else f"/setup/{key}"


def after(key: str) -> str:
    """The page that follows a step."""
    keys = [step[0] for step in STEPS if config.IPTV_ME_URL or not step[3]]
    place = keys.index(key) + 1
    return _href(keys[place]) if place < len(keys) else FINISH


def remember(key: str) -> None:
    with SessionLocal() as db:
        set_app_config(db, key, "1")


def look(me: dict | None) -> tuple[list[Step], bool, int]:
    """The steps of this install, whether the provider is set up, and the number of picked channels."""
    with SessionLocal() as db:
        ready = provider_setup.state(db)[0] == provider_setup.DONE
        channels = len(hdhomerun_routes.load_channel_lineup(db)) if ready else 0
        done = {"provider": ready, "channels": channels > 0,
                "try": bool(get_app_config(db, TRIED)), "tv": bool(get_app_config(db, TV))}
    if me:
        done |= {"people": not me["only_me"], "popular": me["key"], "teams": me["teams"] > 0}
    steps = [Step(key, name, title, _href(key), ready and done.get(key, False))
             for key, name, title, together in STEPS if config.IPTV_ME_URL or not together]
    return steps, ready, channels


def render(template: str, current: str, status_code: int = 200, **values) -> HTMLResponse:
    """A setup page with the step bar. `current` is the key of its step, or empty on the last page."""
    me = iptv_me.overview()
    steps, ready, channels = look(me)
    keys = [step.key for step in steps]
    place = keys.index(current) if current else len(keys)
    page = {
        "steps": steps, "current": current, "number": place + 1, "set_up": ready, "me": me,
        "together": bool(config.IPTV_ME_URL), "iptv_me_page": iptv_me.page_address(),
        "phone": not current and network_address.is_known() and iptv_me.has_page(), "channel_count": channels,
        "back": steps[place - 1].href if place else "",
        "next": after(current) if current else "/",
        "done": steps[place].done if current else True,
    }
    html = templates.get_template(template).render(page | values)
    return HTMLResponse(html, status_code=status_code)
