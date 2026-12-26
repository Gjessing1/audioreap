"""Settings: a list of categories, a page for each, and every value saved as it is changed.

What can be set and how it is worded is in ``service/api/preferences.py``.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from service import __version__
from service.acquisition import queue
from service.api import preferences
from service.api.shared import NOT_STORED, templates
from service.config import config_defaults, overrides_file, save_config_overrides, settings
from service.db.schema import AcquisitionJobRow
from service.db.session import get_session
from service.library import maintenance

logger = logging.getLogger(__name__)
router = APIRouter()

# Pages below a category: their address, their title, and the category they belong to.
_SUBPAGES = {
    "youtube": ("YouTube sign-in", "advanced"),
    "configuration": ("Configuration", "advanced"),
}


def _nav_ctx(q: str, shown: str) -> dict[str, Any]:
    groups: dict[str, list[preferences.Page]] = {}
    for page in preferences.PAGES:
        groups.setdefault(page.group, []).append(page)
    return {"q": q, "shown": shown, "groups": groups, "found": preferences.search(q)}


async def _pane_ctx(view: str) -> dict[str, Any]:
    """What one page shows. ``view`` is a category, or a page below one."""
    if view == "server":
        return {"task": await maintenance.view("ytdlp"), "engine_version": _engine_version()}
    if view == "advanced":
        return {"cookies": _cookies_ctx()}
    if view == "youtube":
        return _cookies_ctx()
    if view == "configuration":
        return {"changed": _changed(), "config": _configuration()}
    if view == "about":
        return {"version": __version__}
    sections = preferences.rows(view)
    if view == "downloads":
        running = await queue.running_concurrency()
        for section in sections:
            section["rows"] = [preferences.row(r["pref"], running) for r in section["rows"]]
    return {"sections": sections}


async def _page(request: Request, view: str, *, root: bool = False, q: str = "") -> HTMLResponse:
    title, category = _SUBPAGES.get(view) or (preferences.PAGES_BY_KEY[view].title, view)
    return templates.TemplateResponse(request, "settings.html", {
        "active": "settings",
        "view": view, "category": category, "title": title, "root": root,
        "template": _template(view),
        **_nav_ctx(q, view if view in preferences.PAGES_BY_KEY else category),
        **await _pane_ctx(view),
    }, headers=NOT_STORED)


def _template(view: str) -> str:
    return f"settings/{'preferences' if view in ('downloads', 'library') else view}.html"


@router.get("/settings", response_class=HTMLResponse)
async def settings_root(request: Request, q: str = "") -> HTMLResponse:
    """The categories. With room for two columns the first one is open beside them."""
    return await _page(request, preferences.PAGES[0].key, root=True, q=q)


@router.get("/admin/config")
async def old_settings_page() -> RedirectResponse:
    return RedirectResponse("/settings", status_code=301)


@router.get("/health")
async def old_status_page() -> RedirectResponse:
    return RedirectResponse("/settings/server", status_code=301)


@router.get("/settings/search", response_class=HTMLResponse)
async def settings_search(request: Request, q: str = "", view: str = "", root: bool = False) -> HTMLResponse:
    """The categories, or what matches; the address follows, so Back returns to it."""
    if view in _SUBPAGES:
        path = f"/settings/{_SUBPAGES[view][1]}/{view}"
    else:
        path = "/settings" if root or view not in preferences.PAGES_BY_KEY else f"/settings/{view}"
    shown = _SUBPAGES[view][1] if view in _SUBPAGES else view
    return templates.TemplateResponse(
        request, "partials/settings_nav.html", {**_nav_ctx(q, shown), "root": root},
        headers={"HX-Replace-Url": path + (f"?{urlencode({'q': q})}" if q.strip() else "")})


@router.get("/settings/{view}", response_class=HTMLResponse)
async def settings_page(request: Request, view: str, q: str = "") -> HTMLResponse:
    if view not in preferences.PAGES_BY_KEY:
        raise HTTPException(404)
    return await _page(request, view, q=q)


@router.get("/settings/advanced/{view}", response_class=HTMLResponse)
async def settings_subpage(request: Request, view: str, q: str = "") -> HTMLResponse:
    if view not in _SUBPAGES:
        raise HTTPException(404)
    return await _page(request, view, q=q)


# ── Saving ───────────────────────────────────────────────────────────────────


def _save(changes: dict[str, Any]) -> None:
    try:
        save_config_overrides(changes)
    except OSError as exc:
        logger.warning("settings not saved: %s", exc)
        raise HTTPException(500, "Not saved: the server can’t write its settings.") from exc


def _preference(key: str) -> preferences.Preference:
    if key not in preferences.PREFERENCES_BY_KEY:
        raise HTTPException(404)
    return preferences.PREFERENCES_BY_KEY[key]


@router.post("/settings/values/{key}", response_class=HTMLResponse)
async def save_value(request: Request, key: str) -> HTMLResponse:
    """Save one setting, and answer with its row."""
    pref = _preference(key)
    form = await request.form()
    # A switch that is off sends nothing, as any checkbox.
    value = str(form.get("value") or ("false" if pref.is_switch else ""))
    try:
        parsed = pref.parse(value, str(form.get("custom") or ""))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    _save({key: parsed})
    running = await queue.running_concurrency() if pref.restart else None
    return templates.TemplateResponse(
        request, "partials/pref_row.html", {"r": preferences.row(pref, running)})


@router.post("/settings/values/{key}/reset", response_class=HTMLResponse)
async def reset_value(request: Request, key: str) -> HTMLResponse:
    """One setting back to its default, from the list of those that differ."""
    pref = _preference(key)
    _save({key: config_defaults()[key]})
    return templates.TemplateResponse(
        request, "partials/settings_changed.html", {"changed": _changed()},
        headers={"X-Feedback-Message": f"{pref.title}: back to the default."})


@router.post("/settings/{view}/reset", response_class=HTMLResponse)
async def reset_page(request: Request, view: str) -> HTMLResponse:
    """Every setting on one page back to its default."""
    keys = [p.key for p in preferences.PREFERENCES if p.page == view]
    if not keys:
        raise HTTPException(404)
    defaults = config_defaults()
    _save({key: defaults[key] for key in keys})
    return templates.TemplateResponse(
        request, _template(view), {"view": view, **await _pane_ctx(view)},
        headers={"X-Feedback-Message": f"{preferences.PAGES_BY_KEY[view].title}: back to the defaults."})


# ── Server ───────────────────────────────────────────────────────────────────


async def _navidrome_state() -> str:
    """ok | refused (it answers, but not to this account) | unreachable"""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            answer = await client.get(
                f"{settings.navidrome_url}/rest/ping.view",
                # The real account: with placeholders, every look logs a failed login there.
                params={"u": settings.navidrome_user, "p": settings.navidrome_password,
                        "v": "1.16.1", "c": "audioreap", "f": "json"},
            )
        if answer.status_code >= 500:
            return "unreachable"
        status = answer.json().get("subsonic-response", {}).get("status")
        return "ok" if status == "ok" else "refused"
    except Exception as exc:
        # The type only: the text of some of these has the address, password included.
        logger.debug("Navidrome ping failed: %s", type(exc).__name__)
        return "unreachable"


def _engine_version() -> str:
    from service.providers import ytdlp_update

    try:
        return ytdlp_update.version()
    except Exception:
        return ""


@router.get("/settings/server/status", response_class=HTMLResponse)
async def server_status(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """The state of everything the server needs, each put in its row."""
    navidrome, (queue_ok, worker_ok) = await asyncio.gather(_navidrome_state(), queue.queue_health())
    try:
        disk = await asyncio.to_thread(shutil.disk_usage, settings.music_dir)
        free, total = disk.free / 1024**3, disk.total / 1024**3
    except OSError:
        free = total = 0.0
    jobs = (await session.execute(
        select(func.count(AcquisitionJobRow.id))
        .where(AcquisitionJobRow.state.notin_(["done", "failed", "needs_review"]))
    )).scalar_one()
    return templates.TemplateResponse(request, "partials/server_status.html", {
        "navidrome": navidrome, "queue_ok": queue_ok, "worker_ok": worker_ok,
        "free_gb": free, "total_gb": total, "jobs": jobs,
    })


# ── Advanced ─────────────────────────────────────────────────────────────────


def _cookies_ctx() -> dict[str, Any]:
    """Whether there is a sign-in, and never what is in it."""
    from service.providers.ytdlp import active_cookies_file, managed_cookies_path

    active = active_cookies_file()
    return {
        "signed_in": active is not None,
        # A file that was mounted into the container isn't ours to remove.
        "removable": active == str(managed_cookies_path()),
        "path": active or str(managed_cookies_path()),
    }


def _cookies_answer(request: Request, message: str, level: str = "") -> HTMLResponse:
    headers = {"X-Feedback-Message": message}
    if level:
        headers["X-Feedback-Level"] = level
    return templates.TemplateResponse(request, "settings/youtube.html", _cookies_ctx(), headers=headers)


@router.post("/settings/advanced/youtube", response_class=HTMLResponse)
async def save_cookies(request: Request) -> HTMLResponse:
    """Save an exported cookies.txt for age-restricted videos. The worker reads it at the
    next download."""
    from service.providers.ytdlp import managed_cookies_path

    form = await request.form()
    content = ""
    upload = form.get("file")
    if upload is not None and not isinstance(upload, str):
        content = (await upload.read()).decode("utf-8", errors="ignore")
    content = (content if content.strip() else str(form.get("cookies") or "")).strip()
    if not content:
        raise HTTPException(422, "Choose a file or paste its contents first.")

    lines = content.splitlines()
    if not any(ln.strip() and not ln.strip().startswith("#") and "\t" in ln for ln in lines):
        raise HTTPException(422, "That is not a cookies.txt file. Export it again and use the whole file.")
    if not lines[0].startswith(("# Netscape", "# HTTP Cookie")):
        content = "# Netscape HTTP Cookie File\n" + content
    path = managed_cookies_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.touch(mode=0o600)   # a signed-in Google account: nobody else on the server's business
        tmp.write_text(content + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        logger.warning("cookies not saved: %s", exc)
        raise HTTPException(500, "Not saved: the server can’t write the file.") from exc
    return _cookies_answer(request, "Saved. The next download uses it.")


@router.post("/settings/advanced/youtube/remove", response_class=HTMLResponse)
async def remove_cookies(request: Request) -> HTMLResponse:
    from service.providers.ytdlp import managed_cookies_path

    try:
        managed_cookies_path().unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("cookies not removed: %s", exc)
        raise HTTPException(500, "Not removed: the server can’t change the file.") from exc
    return _cookies_answer(request, "Sign-in removed.")


def _changed() -> list[dict[str, Any]]:
    return [r for r in map(preferences.row, preferences.PREFERENCES) if r["changed"]]


# Fields whose value may be shown. Anything not named here is only "Set" or "Not set", so
# that a password added to the configuration later doesn't appear by itself.
_READABLE = {
    "Folders": ("music_dir", "staging_dir", "tmp_acquire_dir", "data_dir", "cache_dir",
                "android_app_dir", "private_subdir"),
    "Connections": ("navidrome_url", "redis_url", "db_url"),
    "Download pacing": ("ytdlp_rate_limit_enabled", "ytdlp_min_download_interval_seconds",
                        "ytdlp_max_download_interval_seconds", "ytdlp_rate_cooldown_seconds",
                        "ytdlp_block_cooldown_seconds"),
}
_SECRET = ("navidrome_user", "navidrome_password", "ui_username", "ui_password", "api_users",
           "acoustid_api_key", "spotify_client_id", "spotify_client_secret",
           "ytdlp_cookies_file", "ytdlp_po_token", "ytdlp_player_client")


def _shown(value: Any) -> str:
    if isinstance(value, bool):
        return "On" if value else "Off"
    text = str(value)
    if "://" in text:   # an address can carry a user name and password
        parts = urlsplit(text)
        if "@" in parts.netloc:
            text = text.replace(parts.netloc, parts.netloc.rsplit("@", 1)[1], 1)
        if parts.query:
            text = text.split("?", 1)[0]
    return text or "Not set"


def _configuration() -> dict[str, Any]:
    def name(key: str) -> str:
        return f"AUDIOREAP_{key.upper()}"

    groups = {title: [(name(key), _shown(getattr(settings, key))) for key in keys]
              for title, keys in _READABLE.items()}
    groups["Accounts and keys"] = [
        (name(key), "Set" if getattr(settings, key) else "Not set") for key in _SECRET]
    return {"groups": groups, "file": str(overrides_file())}
