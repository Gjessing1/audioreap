"""Why a track waits for a second look, in words for the person deciding.

The pipeline writes its reasons for the log ("Artist mismatch: expected …, similarity 0.31")
and joins several with " | ". Here each becomes a heading, a line short enough for a row in
the list, and a sentence for the review. None of them says that the track is wrong: that
is what the person is there to find out.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Reason:
    label: str      # the heading of the warning
    short: str      # on the track's row
    text: str       # in its review


def duration_words(seconds: float) -> str:
    """"37 seconds", "1 minute 44 seconds": for a sentence, where 1:44 reads as a time."""
    minutes, rest = divmod(round(abs(seconds)), 60)
    parts = [f"{count} {unit}{'' if count == 1 else 's'}"
             for count, unit in ((minutes, "minute"), (rest, "second")) if count]
    return " ".join(parts) or "0 seconds"


def length_words(delta: float) -> str:
    return f"{duration_words(delta)} {'longer' if delta > 0 else 'shorter'}"


_QUOTED = r"[\"“](.*?)[\"”]"
_LENGTHS = re.compile(r"Duration mismatch: expected (\d+):(\d\d), got (\d+):(\d\d)")
_FINGERPRINT = re.compile(rf"Fingerprint mismatch: expected {_QUOTED}, got {_QUOTED}$")
_ARTIST = re.compile(rf"Artist mismatch: expected {_QUOTED}, (?:fingerprint identified|MB matched) {_QUOTED}(?: \(|$)")
_TITLE = re.compile(rf"Title mismatch: expected {_QUOTED}, got {_QUOTED}(?: \(|$)")
_VERSION = re.compile(r"source looks like (a .+?) but matched (.+)")


def _explain(reason: str, delta: float | None) -> Reason:
    if found := _LENGTHS.match(reason):
        wanted_min, wanted_s, got_min, got_s = map(int, found.groups())
        said = (got_min * 60 + got_s) - (wanted_min * 60 + wanted_s)
        words = length_words(delta if delta else said)
        return Reason("Duration mismatch", f"{words} than expected",
                      f"Downloaded version is {words}. It may be another version of the song.")
    if found := _FINGERPRINT.match(reason):
        return Reason("Fingerprint mismatch", f"Sounds like “{found[2]}”",
                      f"The audio resembles “{found[2]}”. Listen before you approve it.")
    if found := _ARTIST.match(reason):
        return Reason("Artist mismatch", f"Matched to a track by “{found[2]}”",
                      f"It was matched to a track by “{found[2]}” instead of “{found[1]}”.")
    if found := _TITLE.match(reason):
        return Reason("Title mismatch", f"Matched to “{found[2]}”",
                      f"It was matched to “{found[2]}” instead of “{found[1]}”.")
    if found := _VERSION.match(reason):
        return Reason("Possibly another version", f"Looks like {found[1]}",
                      f"The source looks like {found[1]}, but it was matched to {found[2]}.")
    if reason.startswith("No confident YouTube match"):
        return Reason("No good source found", "Choose a source for it",
                      "None of the sources found was a good match. Search for another one, or paste a link.")
    return Reason("Check this track", reason, reason)


def explain(flag_reason: str | None, delta: float | None = None) -> list[Reason]:
    """Every reason in ``flag_reason``. ``delta`` is how many seconds longer the file is, when
    that is known better than from the reason itself: it was written when the file came."""
    return [_explain(part.strip(), delta) for part in (flag_reason or "").split(" | ") if part.strip()]
