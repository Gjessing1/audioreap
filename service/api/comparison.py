"""What was asked for beside what was downloaded, for the review of one track."""
from __future__ import annotations

import re

from service.core.normalize import normalize
from service.providers.ytdlp import source_title_hints
from service.search.matcher import title_similarity

# How far apart two lengths may be and still be the same recording; the pipeline's
# own limits (pipeline._check_duration).
_AGREE_SECONDS = 3
_MISMATCH_SECONDS = 10
_MISMATCH_FRACTION = 0.05


def format_length(seconds: object) -> str:
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return ""
    whole = int(seconds)
    return f"{whole // 60}:{whole % 60:02d}"


def compare_lengths(wanted: float | None, got: float | None) -> tuple[str, str]:
    """(state, the difference as "+0:37") of two lengths in seconds."""
    if not wanted or not got:
        return "unknown", ""
    delta = got - wanted
    if abs(delta) <= _AGREE_SECONDS:
        return "same", ""
    text = f"{'+' if delta > 0 else '−'}{format_length(abs(delta))}"
    limit = max(_MISMATCH_SECONDS, wanted * _MISMATCH_FRACTION)
    return ("differs" if abs(delta) > limit else "close"), text


def _undecorated(title: str) -> str:
    """The title without what is in brackets: "Song (Official Video) [4K]" is "Song"."""
    return re.sub(r"\s*[(\[][^()\[\]]*[)\]]", "", title).strip() or title


def _words(text: str) -> str:
    """The text as it is compared: punctuation is spelling, not a difference."""
    return " ".join(re.findall(r"\w+", re.sub(r"['’`]", "", normalize(text))))


def _same_title(wanted: str, *sources: str) -> bool:
    return any(
        title_similarity(_words(a), _words(b)) >= 0.55
        for source in sources
        for a, b in ((wanted, source), (_undecorated(wanted), _undecorated(source)))
    )


def _split_source_title(title: str) -> tuple[str, str]:
    """("Artist", "Title") of a video called "Artist - Title", else ("", title)."""
    head, dash, tail = title.partition(" - ")
    if not dash:
        head, dash, tail = re.sub(r"\s[–—]\s", "\0", title, count=1).partition("\0")
    return (head, tail) if dash else ("", title)


def compare_recordings(
    *,
    title: str,
    artist: str,
    seconds: float | None,
    source_title: str,
    source_channel: str,
    source_seconds: float | None,
) -> list[dict[str, object]]:
    """One line per property: ``wanted``, ``got``, and a ``state``: "same", "close",
    "differs", or "unknown" when the source doesn't say. ``note`` is what differs, and ``delta`` by how much, for a length."""
    lines: list[dict[str, object]] = []
    named_artist, named_title = _split_source_title(source_title)

    if source_title:
        wanted_hints = {hint["label"] for hint in source_title_hints(title)}
        versions = [
            hint["label"].rstrip("?") for hint in source_title_hints(source_title)
            if hint["kind"] == "warn" and hint["label"] not in wanted_hints
        ]
        found = bool(_words(title)) and (
            _words(title) in _words(source_title)
            or _same_title(title, named_title, source_title)
        )
        state = "differs" if versions or not found else "same"
        note = "Looks like: " + ", ".join(versions) if versions else ""
        if not found:
            note = "Another title"
    else:
        state, note = "unknown", ""
    lines.append({"label": "Title", "wanted": title, "got": source_title, "state": state, "note": note, "delta": ""})

    wanted_artist = _words(artist)
    if wanted_artist and wanted_artist in _words(f"{source_title} {source_channel}"):
        state, note = "same", ""
    elif named_artist and _same_title(title, named_title):
        # "Somebody Else - The Right Title" names the performer, and it is another one.
        state, note = "differs", "Another artist"
    else:
        state, note = "unknown", ""
    lines.append({"label": "Artist", "wanted": artist, "got": source_channel or named_artist, "state": state, "note": note, "delta": ""})

    # The difference itself, beside the length it belongs to: 4:45 (+0:37).
    state, note = compare_lengths(seconds, source_seconds)
    lines.append({
        "label": "Duration", "wanted": format_length(seconds), "got": format_length(source_seconds),
        "state": state, "note": "", "delta": note,
    })
    return lines
