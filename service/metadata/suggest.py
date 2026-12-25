"""Suggestions of artists the library doesn't have, each with the reason why.

Two sources, kept apart because they answer different questions:

1. **Similar artists** (Deezer, ``metadata/similar.py``): what to listen to next. One
   that is similar to several of ours is a recommendation of its own; the rest are
   grouped under the artist they are similar to.
2. **MusicBrainz**: who else the people in our bands have played with
   (``build_connected``), and who shares the library's genres. True, but often obscure.

``build_for_you`` ranks the MusicBrainz side into one list for the JSON API, whose
callers need a MusicBrainz ID for every artist.

Everything is cached for 60 days, so only the first build is slow. The callers pick the
seeds from the database and run these functions in a thread.
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from service.core.normalize import normalize
from service.metadata.backoff import TransientError
from service.metadata.musicbrainz import get_related_artists, search_artists_by_tag
from service.metadata.similar import get_similar_artists

logger = logging.getLogger(__name__)

# Bound MB traffic on a cold cache: at 1 req/s a full build costs at most
# MAX_SEED_ARTISTS + MAX_SEED_GENRES requests (~11 s worst case, then cached).
MAX_SEED_ARTISTS = 8
MAX_SEED_GENRES = 3

_RELATION_WEIGHT = 2.0
_GUEST_WEIGHT = 0.5  # having played on somebody's record says little about taste
_TAG_BASE_WEIGHT = 0.4
_TAG_SCORE_WEIGHT = 0.6

_SECTIONS = 3        # "Because you have …"
_SECTION_SIZE = 12


@dataclass
class Suggestion:
    artist_id: str  # empty when only the name is known (similar artists)
    name: str
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)  # human "why", the strongest first


@dataclass
class Recommendations:
    top: list[Suggestion]                          # similar to more than one of ours
    sections: list[tuple[str, list[Suggestion]]]   # one of ours → what is similar to it
    unreachable: bool = False                      # nothing could be asked


def _listing(names: list[str]) -> str:
    if len(names) > 3:
        return f"{', '.join(names[:2])} and {len(names) - 2} more"
    return " and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)


def build_recommendations(
    seed_names: list[str],
    owned_names: set[str],
    cache_dir: Path | None,
    limit: int = 12,
) -> Recommendations:
    """What to listen to next. ``seed_names``: our artists, the most-owned first.
    ``owned_names``: normalized names of all our artists, which are never suggested."""
    # The library can list one artist twice.
    distinct: dict[str, str] = {}
    for name in seed_names:
        distinct.setdefault(normalize(name), name)
    seeds = list(distinct.values())[:MAX_SEED_ARTISTS]

    def similar(name: str) -> list[str] | None:
        try:
            return get_similar_artists(name, cache_dir)
        except TransientError as exc:
            logger.warning("No similar artists for %r: %s", name, exc)
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        answers = list(pool.map(similar, seeds))

    because: dict[str, tuple[str, list[str], float]] = {}  # key → (name, our artists, score)
    for seed, names in zip(seeds, answers, strict=True):
        for position, name in enumerate(names or []):
            key = normalize(name)
            if not key or key in owned_names:
                continue
            known, ours, score = because.get(key, (name, [], 0.0))
            because[key] = (known, [*ours, seed], score + 1 / (position + 5))

    shared = sorted(
        ((key, *entry) for key, entry in because.items() if len(entry[1]) > 1),
        key=lambda item: (len(item[2]), item[3]), reverse=True,
    )[:limit]
    shown = {key for key, *_ in shared}
    top = [
        Suggestion("", name, score, [f"Similar to {_listing(ours)}"])
        for _key, name, ours, score in shared
    ]

    sections: list[tuple[str, list[Suggestion]]] = []
    for seed, names in zip(seeds, answers, strict=True):
        rest = []
        for name in names or []:
            key = normalize(name)
            if key and key not in owned_names and key not in shown:
                shown.add(key)
                rest.append(Suggestion("", name, 0.0, [f"Similar to {seed}"]))
        if rest:
            sections.append((seed, rest[:_SECTION_SIZE]))
        if len(sections) == _SECTIONS:
            break
    return Recommendations(
        top, sections, unreachable=bool(seeds) and all(names is None for names in answers)
    )


def build_connected(
    seed_artists: list[tuple[str, str]],
    owned_names: set[str],
    cache_dir: Path | None,
    limit: int = 12,
) -> list[Suggestion]:
    """The bands, members and side projects around our artists, by MusicBrainz ID."""
    seed_ids = {mbid for mbid, _ in seed_artists}
    pool: dict[str, Suggestion] = {}
    for mbid, _name in seed_artists[:MAX_SEED_ARTISTS]:
        for rel in get_related_artists(mbid, cache_dir):
            if rel.kind != "group" or rel.artist_id in seed_ids or normalize(rel.name) in owned_names:
                continue
            s = pool.setdefault(rel.artist_id, Suggestion(rel.artist_id, rel.name))
            s.score += 1
            s.reasons.append(rel.description or rel.relation.capitalize())
    return sorted(pool.values(), key=lambda s: s.score, reverse=True)[:limit]


def build_for_you(
    seed_artists: list[tuple[str, str]],
    seed_genres: list[str],
    owned_names: set[str],
    cache_dir: Path | None,
    limit: int = 16,
) -> list[Suggestion]:
    """Rank un-owned MB artists connected to the library.

    seed_artists: (mb_artist_id, name) of the owned artists to expand from
    (caller picks the most-listened few). seed_genres: the library's top genre
    strings. owned_names: normalized names of ALL owned artists — exclusion set,
    so suggestions never include something already in the library.
    """
    seed_ids = {mbid for mbid, _ in seed_artists}
    pool: dict[str, Suggestion] = {}

    def _entry(artist_id: str, name: str) -> Suggestion:
        return pool.setdefault(artist_id, Suggestion(artist_id=artist_id, name=name))

    for mbid, seed_name in seed_artists[:MAX_SEED_ARTISTS]:
        for rel in get_related_artists(mbid, cache_dir):
            if rel.artist_id in seed_ids or normalize(rel.name) in owned_names:
                continue
            s = _entry(rel.artist_id, rel.name)
            s.score += _RELATION_WEIGHT if rel.kind == "group" else _GUEST_WEIGHT
            s.reasons.append(rel.description or f"{rel.relation} · {seed_name}")

    for genre in seed_genres[:MAX_SEED_GENRES]:
        tag = genre.strip().lower()
        if not tag:
            continue
        for a in search_artists_by_tag(tag, limit=15, cache_dir=cache_dir):
            if a.artist_id in seed_ids or normalize(a.name) in owned_names:
                continue
            s = _entry(a.artist_id, a.name)
            s.score += _TAG_BASE_WEIGHT + _TAG_SCORE_WEIGHT * a.score
            s.reasons.append(f"Plays {tag}, like much of your library")

    ranked = sorted(pool.values(), key=lambda s: s.score, reverse=True)
    return ranked[:limit]
