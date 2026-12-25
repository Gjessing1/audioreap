"""The review's comparison of what was asked for with what was downloaded."""
import pytest

from service.api.comparison import compare_lengths, compare_recordings, format_length


def _states(**over) -> dict[str, tuple[str, str]]:
    given = {
        "title": "Around the World", "artist": "Daft Punk", "seconds": 429,
        "source_title": "Daft Punk - Around the World", "source_channel": "Daft Punk - Topic",
        "source_seconds": 429, **over,
    }
    return {str(line["label"]): (str(line["state"]), str(line["note"])) for line in compare_recordings(**given)}


def test_the_same_recording_has_no_differences() -> None:
    assert _states() == {"Title": ("same", ""), "Artist": ("same", ""), "Length": ("same", "")}


@pytest.mark.parametrize("wanted, source", [
    ("Around the World", "Around the World (Official Video — Remastered) [4K]"),
    ("Harder, Better, Faster, Stronger (Extended Version)", "Harder Better Faster Stronger (Official Audio)"),
])
def test_decorations_are_not_another_title(wanted, source) -> None:
    assert _states(title=wanted, source_title=source)["Title"][0] == "same"


def test_a_live_recording_is_a_difference_unless_it_was_asked_for() -> None:
    live = "Daft Punk - Around the World (Live 2007)"
    assert _states(source_title=live)["Title"] == ("differs", "Looks like: live / cover")
    assert _states(title="Around the World (Live 2007)", source_title=live)["Title"][0] == "same"


def test_another_song_and_another_performer() -> None:
    assert _states(source_title="Daft Punk - Veridis Quo")["Title"] == ("differs", "Another title")
    covered = _states(source_title="Somebody Else - Around the World", source_channel="Somebody Else")
    assert covered["Artist"] == ("differs", "Another artist")


def test_what_the_source_does_not_say_is_not_a_difference() -> None:
    states = _states(source_title="", source_channel="", seconds=None)
    assert {state for state, _note in states.values()} == {"unknown"}
    assert _states(source_title="Around the World", source_channel="Some uploads")["Artist"][0] == "unknown"


def test_lengths_use_the_pipelines_limits() -> None:
    assert compare_lengths(200, 203) == ("same", "")
    assert compare_lengths(200, 208) == ("close", "0:08 longer")
    assert compare_lengths(224, 150) == ("differs", "1:14 shorter")
    assert compare_lengths(1000, 1040)[0] == "close"  # 5 % of a long one
    assert format_length(None) == "" and format_length(61) == "1:01"
