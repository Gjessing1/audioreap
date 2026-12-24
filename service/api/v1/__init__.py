"""JSON API for other apps — today Jellysonic, on the web, the phone and the TV.

audioreap stays the engine: it owns discovery, downloads and the review gate, and its
own web UI stays the place for the detailed work. This is the part a music player needs
to start a download and follow it. The contract is documented in docs/API.md.

A sub-application rather than another router, because its rules differ from the web
UI's: it signs callers in itself (see auth.py) and answers any origin. The wildcard is
safe *here* because no cookie is ever consulted — a page that doesn't hold a Navidrome
token gets nothing — and it must never spread to the HTMX routes, which rely on the
proxy in front of them. The TV app runs from ``file://``, whose origin is ``null``, so
there is no list of origins to write down instead.
"""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from service.api.v1 import discovery, downloads, images, queue, replacements
from service.metadata.revalidate import StillLookingUpError

API_PREFIX = "/api/v1"

api_app = FastAPI(title="audioreap API", docs_url=None, redoc_url=None, openapi_url=None)
api_app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
    expose_headers=["Retry-After"],
    max_age=86400,
)


@api_app.exception_handler(StillLookingUpError)
async def still_looking_up(request: Request, exc: StillLookingUpError) -> JSONResponse:
    return JSONResponse(
        {"detail": "Still looking this up in MusicBrainz"},
        status_code=503,
        headers={"Retry-After": "5"},
    )


ROUTERS = (
    discovery.router, downloads.router, queue.router, replacements.router, images.router,
)
for _router in ROUTERS:
    api_app.include_router(_router)
