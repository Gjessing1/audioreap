"""Who is calling the JSON API: the caller's own Navidrome sign-in, checked there.

    Authorization: Subsonic u=<username>&t=<token>&s=<salt>

The same username, salt and salted token a Subsonic client already holds, URL-encoded,
in a header rather than the query string so it stays out of access logs. audioreap
stores none of it. It asks Navidrome which music folders the account may see, which
settles two questions at once: is the sign-in valid, and may this person know about the
private library.

Every route depends on ``current_user``, unconditionally: the path is exempt from the
app's basic auth and from the SSO proxy, so this check is the only gate. The one
exception is images and staged audio, which an ``<img>`` or ``<audio>`` element fetches
without headers — those carry a signature minted for a caller who had signed in
(``signed_url``).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode

import httpx
from fastapi import HTTPException, Request

from service.config import settings
from service.library import visibility

logger = logging.getLogger(__name__)

_CHECKED_TTL = 600.0  # a changed Navidrome password takes at most this long to bite
_CHECKED_MAX = 256
_checked: dict[str, tuple[float, ApiUser]] = {}


@dataclass(frozen=True)
class ApiUser:
    name: str
    # Whether Navidrome shows this account the private library. When False, the API
    # must not mention what is in it — see library/visibility.py.
    sees_private: bool


class _BadSignInError(Exception):
    pass


async def _music_folders(params: dict[str, str]) -> set[str]:
    """The music folder IDs an account may see. Raises _BadSignInError, or 503."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{settings.navidrome_url}/rest/getMusicFolders.view",
                params={**params, "v": "1.16.1", "c": "audioreap", "f": "json"},
            )
            resp.raise_for_status()
            body = resp.json()["subsonic-response"]
            if body.get("status") == "ok":
                folders = (body.get("musicFolders") or {}).get("musicFolder") or []
                return {str(folder["id"]) for folder in folders}
            code = (body.get("error") or {}).get("code")
    except Exception as exc:
        # Not 401: the client must not discard a good sign-in over an outage.
        logger.warning("Navidrome sign-in check unavailable: %s", type(exc).__name__)
        raise HTTPException(503, "Navidrome can't be reached to check the sign-in") from exc
    raise _BadSignInError(str(code))


async def _sees_private(folders: set[str]) -> bool:
    """True when the account sees every folder audioreap's own account sees.

    Fails closed: if audioreap's own sign-in can't be checked, nothing is revealed.
    """
    if not visibility.enabled():
        return True
    try:
        everything = await _music_folders(
            {"u": settings.navidrome_user, "p": settings.navidrome_password}
        )
    except (_BadSignInError, HTTPException):
        return False
    return len(everything) > 1 and folders >= everything


def _allowed_users() -> set[str]:
    names = {n.strip().lower() for n in settings.api_users.split(",") if n.strip()}
    return names or {settings.navidrome_user.strip().lower()}


async def current_user(request: Request) -> ApiUser:
    scheme, _, value = (request.headers.get("authorization") or "").partition(" ")
    fields = parse_qs(value.strip())
    user, token, salt = (fields.get(key, [""])[0] for key in ("u", "t", "s"))
    if scheme.lower() != "subsonic" or not (user and token and salt):
        # No WWW-Authenticate: a browser must not answer this with a password prompt.
        raise HTTPException(401, "Sign in with your Navidrome account")

    key = hashlib.sha256("\0".join((user, token, salt)).encode()).hexdigest()
    now = time.monotonic()
    hit = _checked.get(key)
    if hit is not None and now - hit[0] < _CHECKED_TTL:
        return hit[1]

    try:
        folders = await _music_folders({"u": user, "t": token, "s": salt})
    except _BadSignInError as exc:
        _checked.pop(key, None)
        raise HTTPException(401, "Navidrome refused this sign-in") from exc
    if user.lower() not in _allowed_users():
        raise HTTPException(403, "This account can't use audioreap")

    checked = ApiUser(name=user, sees_private=await _sees_private(folders))
    if len(_checked) >= _CHECKED_MAX:
        _checked.clear()
    _checked[key] = (now, checked)
    return checked


# ── Signed URLs ───────────────────────────────────────────────────────────────

_secret: tuple[Path, bytes] | None = None


def _signing_key() -> bytes:
    """A random key kept in /data, so signed image URLs survive a restart (and a
    browser cache keyed on them stays useful)."""
    global _secret
    path = settings.data_dir / "api_signing_key"
    if _secret is not None and _secret[0] == path:
        return _secret[1]
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "wb") as handle:
            handle.write(secrets.token_bytes(32))
    key = path.read_bytes()
    if len(key) < 32:
        raise RuntimeError(f"{path} is damaged — delete it to create a new key")
    _secret = (path, key)
    return key


def _signature(path: str, params: dict[str, str]) -> str:
    message = f"{path}?{urlencode(sorted(params.items()))}"
    return hmac.new(_signing_key(), message.encode(), hashlib.sha256).hexdigest()[:40]


def signed_url(path: str, *, expires: bool = False, **params: str) -> str:
    """A root-relative URL that works without a sign-in header.

    ``expires`` rounds up to the end of tomorrow, so polling a list keeps returning
    the same URL instead of making the client load everything again.
    """
    if expires:
        params["exp"] = str((int(time.time()) // 86400 + 2) * 86400)
    query = {**params, "sig": _signature(path, params)}
    return f"/api/v1{path}?{urlencode(query)}"


def require_signature(path: str, request: Request) -> None:
    """Reject a request whose query isn't exactly what ``signed_url`` signed."""
    params = dict(request.query_params)
    given = params.pop("sig", "")
    # Compared as bytes: compare_digest refuses non-ASCII text.
    if not hmac.compare_digest(_signature(path, params).encode(), given.encode()):
        raise HTTPException(403, "Bad signature")
    expiry = params.get("exp")
    if expiry is not None and int(expiry) < time.time():
        raise HTTPException(403, "This link has expired")
