"""Movies and series picker. Add and remove save the list. Refresh writes files."""

import logging
import os
import sqlite3
import urllib.parse

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

import config
import library_picks
import xtream_server_routes as xtream
from models import DATA_DIR, Item, get_app_config, get_db

logger = logging.getLogger(__name__)
router = APIRouter()
templates = Jinja2Templates(directory="templates")

_SEED = (
    (2, 210053606, "movie"),
    (2, 220004552, "series"),
)


def picks_path() -> str:
    return os.path.join(DATA_DIR, "library_picks.db")


def library_dir() -> str:
    return os.environ.get("LIBRARY_DIR", "/app/library")


def _providers(db: Session):
    return db.query(Item).filter(Item.enabled == 1).order_by(Item.id).all()


def _selected_provider(db: Session, requested: str):
    providers = _providers(db)
    wanted = None
    if requested:
        try:
            wanted = int(requested)
        except ValueError:
            wanted = None
    if wanted is None:
        saved = get_app_config(db, "hdhr_provider_id")
        try:
            wanted = int(saved) if saved else None
        except ValueError:
            wanted = None
    for item in providers:
        if item.id == wanted:
            return item, providers
    return (providers[0] if providers else None), providers


def _kind(value: str) -> str:
    return "series" if value == "series" else "movie"


def _clean_lang(value: str) -> str:
    text = (value or "ALL").strip().upper()
    if text in ("ALL", "NONE"):
        return text
    if len(text) in (2, 3, 4) and text.isalpha():
        return text
    return "ALL"


def _seed_once(con, catalog_path: str) -> None:
    row = con.execute("SELECT value FROM meta WHERE key = 'seeded'").fetchone()
    if row:
        return
    if os.path.isfile(catalog_path):
        catalog = sqlite3.connect(catalog_path)
        try:
            for provider_id, stream_id, stream_type in _SEED:
                found = catalog.execute(
                    "SELECT name, stream_type FROM streams WHERE stream_id = ?",
                    (stream_id,),
                ).fetchone()
                if found and found[1] == stream_type:
                    library_picks.add_pick(con, provider_id, stream_id, stream_type, found[0])
        finally:
            catalog.close()
    con.execute("INSERT INTO meta (key, value) VALUES ('seeded', '1')")
    con.commit()


def _catalog_row(catalog_path: str, stream_id: int):
    con = sqlite3.connect(catalog_path)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT * FROM streams WHERE stream_id = ?", (int(stream_id),)).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def _back(provider_id: int, kind: str, **extra) -> str:
    params = {"provider": str(provider_id), "kind": kind, "lang": str(extra.pop("lang", "ALL") or "ALL")}
    for key, value in extra.items():
        if value:
            params[key] = str(value)
    return "/library?" + urllib.parse.urlencode(params)


@router.get("/library", response_class=HTMLResponse)
async def library_page(
    request: Request,
    provider: str = "",
    kind: str = "movie",
    q: str = "",
    lang: str = "ALL",
    added: str = "",
    removed: str = "",
    refreshed: str = "",
    failed: str = "",
    error: str = "",
    db: Session = Depends(get_db),
):
    item, providers = _selected_provider(db, provider)
    selected_kind = _kind(kind)
    selected_lang = _clean_lang(lang)
    selected = []
    results = []
    languages = [{"value": "ALL", "label": "Any language", "count": None}]
    if item:
        catalog_path = os.path.join(config.M3U_DIR, f"catalog_{item.id}.db")
        con = library_picks.connect(picks_path())
        try:
            _seed_once(con, catalog_path)
            selected = library_picks.list_picks(con, item.id, selected_kind)
            languages = library_picks.list_languages(catalog_path, selected_kind)
            if q:
                results = library_picks.search_catalog(
                    catalog_path,
                    selected_kind,
                    q,
                    [row[0] for row in selected],
                    language=selected_lang,
                )
        finally:
            con.close()
    rendered = templates.get_template("library.html").render({
        "request": request,
        "friendly_name": "IPTV Manager",
        "page_title": "Movies and series",
        "active_page": "library",
        "providers": providers,
        "provider": item,
        "kind": selected_kind,
        "q": q,
        "lang": selected_lang,
        "languages": languages,
        "selected": [{"id": row[0], "name": library_picks.clean_title(row[1])} for row in selected],
        "results": [{"id": row[0], "name": library_picks.clean_title(row[1])} for row in results],
        "added": added,
        "removed": removed,
        "refreshed": refreshed,
        "failed": failed,
        "error": error,
    })
    return HTMLResponse(rendered)


@router.post("/library/add")
async def library_add(
    provider_id: int = Form(...),
    kind: str = Form(...),
    stream_id: int = Form(...),
    q: str = Form(""),
    lang: str = Form("ALL"),
    db: Session = Depends(get_db),
):
    selected_kind = _kind(kind)
    selected_lang = _clean_lang(lang)
    item = db.query(Item).filter(Item.id == provider_id, Item.enabled == 1).first()
    if not item:
        return RedirectResponse("/library?error=Provider+not+found", status_code=303)
    row = _catalog_row(os.path.join(config.M3U_DIR, f"catalog_{item.id}.db"), stream_id)
    if not row or row.get("stream_type") != selected_kind:
        return RedirectResponse(_back(item.id, selected_kind, error="Title+not+found", lang=selected_lang), status_code=303)
    con = library_picks.connect(picks_path())
    try:
        library_picks.add_pick(con, item.id, stream_id, selected_kind, row["name"])
    finally:
        con.close()
    return RedirectResponse(_back(item.id, selected_kind, q=q, lang=selected_lang, added="1"), status_code=303)


@router.post("/library/remove")
async def library_remove(
    provider_id: int = Form(...),
    kind: str = Form(...),
    stream_id: int = Form(...),
    lang: str = Form("ALL"),
    db: Session = Depends(get_db),
):
    con = library_picks.connect(picks_path())
    try:
        library_picks.remove_pick(con, provider_id, stream_id)
    finally:
        con.close()
    return RedirectResponse(_back(provider_id, _kind(kind), lang=_clean_lang(lang), removed="1"), status_code=303)


def _movie_ext(stream_id: int, tvg_id: str, item_id: int, db: Session) -> str:
    upstream = xtream._fetch_vod_url(stream_id, tvg_id, item_id, db)
    if not upstream or "." not in upstream.rsplit("/", 1)[-1]:
        return ""
    return library_picks.safe_ext(upstream.rsplit(".", 1)[-1])


@router.post("/library/refresh")
async def library_refresh(
    provider_id: int = Form(...),
    kind: str = Form("movie"),
    lang: str = Form("ALL"),
    db: Session = Depends(get_db),
):
    item = db.query(Item).filter(Item.id == provider_id, Item.enabled == 1).first()
    if not item or not item.slug or not item.proxy_username or not item.proxy_password:
        return RedirectResponse("/library?error=Provider+is+missing+a+proxy+login", status_code=303)
    catalog_path = os.path.join(config.M3U_DIR, f"catalog_{item.id}.db")
    con = library_picks.connect(picks_path())
    try:
        movies = library_picks.list_picks(con, item.id, "movie")
        series = library_picks.list_picks(con, item.id, "series")
    finally:
        con.close()

    files = {}
    keep = []
    failed = 0
    base = config.ADVERTISED_BASE_URL
    for stream_id, name in movies:
        row = _catalog_row(catalog_path, stream_id)
        ext = ""
        if row:
            try:
                ext = _movie_ext(stream_id, row.get("tvg_id") or "", row.get("item_id") or item.id, db)
            except Exception:
                logger.warning("movie refresh failed for stream %s", stream_id)
                ext = ""
        if not ext:
            failed += 1
            keep.append(os.path.dirname(library_picks.movie_relpath(name)))
            continue
        files[library_picks.movie_relpath(name)] = library_picks.movie_stream_url(
            base, item.slug, item.proxy_username, item.proxy_password, stream_id, ext
        )
    for stream_id, name in series:
        row = _catalog_row(catalog_path, stream_id)
        episodes = {}
        if row:
            try:
                info = xtream._fetch_series_info_from_row(row, db)
                episodes = info.get("episodes") or {}
            except Exception:
                logger.warning("series refresh failed for stream %s", stream_id)
                episodes = {}
        if isinstance(episodes, list):
            episodes = {"1": episodes}
        if not episodes:
            failed += 1
            keep.append(f"TV/{library_picks.series_folder(name)}")
            continue
        for season, eps in episodes.items():
            for ep in eps:
                episode_num = ep.get("episode_num")
                season_num = ep.get("season") or season
                episode_id = ep.get("id")
                if episode_num in (None, "") or not episode_id:
                    continue
                ext = library_picks.safe_ext(ep.get("container_extension") or "mp4")
                rel = library_picks.episode_relpath(name, season_num, episode_num)
                files[rel] = library_picks.episode_stream_url(
                    base, item.slug, item.proxy_username, item.proxy_password, episode_id, ext
                )
    try:
        stats = library_picks.write_tree(library_dir(), files, keep_prefixes=keep)
    except Exception:
        logger.exception("library refresh write failed")
        return RedirectResponse(_back(item.id, _kind(kind), lang=_clean_lang(lang), error="Refresh+failed"), status_code=303)
    logger.info(
        "library refresh provider=%s written=%s removed=%s failed=%s",
        item.id, stats["written"], stats["removed"], failed,
    )
    return RedirectResponse(
        _back(item.id, _kind(kind), lang=_clean_lang(lang), refreshed=str(stats["written"]), failed=str(failed) if failed else ""),
        status_code=303,
    )
