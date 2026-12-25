"""How MusicBrainz lookups behave when it is busy: one retry layer that waits as asked,
nobody else held up meanwhile, and no page fetched twice."""
from __future__ import annotations

import threading
from email.message import Message
from urllib.error import HTTPError

import musicbrainzngs
import pytest

from service.metadata import backoff, musicbrainz

ARTIST = "8bfac288-ccc5-448d-9573-c33ea2aa5c30"


def _refusal(code: int = 503, retry_after: str | None = "1") -> HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError("https://musicbrainz.org", code, "busy", headers, None)


class _Response:
    def __init__(self, name: str) -> None:
        self._name = name

    def read(self) -> bytes:
        return (
            '<metadata xmlns="http://musicbrainz.org/ns/mmd-2.0#">'
            f'<artist id="{ARTIST}"><name>{self._name}</name></artist></metadata>'
        ).encode()


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    """The waits between attempts, without the waiting."""
    seen: list[float] = []
    monkeypatch.setattr(backoff.time, "sleep", seen.append)
    monkeypatch.setattr(musicbrainzngs.musicbrainz, "do_rate_limit", False)
    monkeypatch.setattr(backoff, "backoff_delay", lambda attempt: 100.0 + attempt)
    return seen


def _answers(monkeypatch, *answers) -> list[object]:
    """Lets musicbrainzngs' own request code run, down to the opener."""
    left = list(answers)

    def open_(self, req, *args, **kwargs):
        answer = left.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr("urllib.request.OpenerDirector.open", open_)
    return left


def _get_name() -> str:
    result = musicbrainz._mb_call("test", lambda: musicbrainzngs.get_artist_by_id(ARTIST))
    return result["artist"]["name"]


def test_waits_exactly_as_long_as_asked(monkeypatch, waits) -> None:
    left = _answers(monkeypatch, _refusal(), _refusal(retry_after="3"), _Response("RHCP"))
    assert _get_name() == "RHCP"
    assert waits == [1.0, 3.0]
    assert left == []


@pytest.mark.parametrize("header", [None, "Wed, 21 Oct 2026 07:28:00 GMT"])
def test_backs_off_when_not_told_how_long(monkeypatch, waits, header) -> None:
    _answers(monkeypatch, _refusal(retry_after=header), _Response("RHCP"))
    assert _get_name() == "RHCP"
    assert waits == [100.0]


def test_does_not_ask_again_sooner_than_told(monkeypatch, waits) -> None:
    left = _answers(monkeypatch, _refusal(retry_after="600"), _Response("RHCP"))
    with pytest.raises(musicbrainzngs.NetworkError):
        _get_name()
    assert waits == [] and len(left) == 1


def test_retries_are_not_multiplied(monkeypatch, waits) -> None:
    left = _answers(monkeypatch, *[_refusal() for _ in range(50)])
    with pytest.raises(musicbrainzngs.NetworkError):
        _get_name()
    assert 50 - len(left) == musicbrainz._MB_RETRIES + 1


@pytest.mark.parametrize("code", [403, 404])
def test_a_real_no_is_not_retried(monkeypatch, waits, code) -> None:
    left = _answers(monkeypatch, _refusal(code), _Response("RHCP"))
    with pytest.raises(musicbrainzngs.WebServiceError):
        _get_name()
    assert waits == [] and len(left) == 1


def test_others_go_on_while_one_waits(monkeypatch) -> None:
    monkeypatch.setattr(musicbrainzngs.musicbrainz, "do_rate_limit", False)
    waiting, go_on = threading.Event(), threading.Event()

    def sleep(seconds: float) -> None:
        waiting.set()
        go_on.wait(10)

    monkeypatch.setattr(backoff.time, "sleep", sleep)
    _answers(monkeypatch, _refusal(), _Response("Second"), _Response("First"))
    names: list[str] = []
    first = threading.Thread(target=lambda: names.append(_get_name()))
    first.start()
    assert waiting.wait(5)
    second = threading.Thread(target=lambda: names.append(_get_name()), daemon=True)
    second.start()
    second.join(5)
    assert names == ["Second"]
    go_on.set()
    first.join(5)
    assert names == ["Second", "First"]


# ── Discographies ─────────────────────────────────────────────────────────────

class _MusicBrainz:
    """An artist with 250 releases, of which every tenth is an official album."""

    def __init__(self, monkeypatch, count: int = 250) -> None:
        self.groups = [
            {"id": f"rg-{n:03}", "title": f"Title {n:03}", "type": "Album" if n % 10 == 0 else "Live"}
            for n in range(count)
        ]
        self.requests: list[tuple[str, int]] = []
        self.fail_at: tuple[str, int] | None = None
        monkeypatch.setattr(musicbrainz, "_mb_call", lambda label, fn: fn())
        monkeypatch.setattr(musicbrainzngs, "get_artist_by_id", self._artist)
        monkeypatch.setattr(musicbrainz, "_browse_all", lambda mbid, offset: self._page("all", offset))
        monkeypatch.setattr(musicbrainz, "_browse_albums", lambda mbid, offset: self._page("albums", offset))

    def _artist(self, mbid):
        self.requests.append(("artist", 0))
        return {"artist": {"name": "Prolific"}}

    def _page(self, kind: str, offset: int) -> dict:
        if self.fail_at == (kind, offset):
            raise musicbrainzngs.NetworkError("busy")
        self.requests.append((kind, offset))
        groups = [g for g in self.groups if kind == "all" or g["type"] == "Album"]
        return {"release-group-list": groups[offset:offset + 100], "release-group-count": len(groups)}


def test_albums_come_before_the_rest_and_nothing_twice(monkeypatch, tmp_path) -> None:
    mb = _MusicBrainz(monkeypatch)
    name, groups = musicbrainz.get_artist_release_groups(ARTIST, tmp_path)
    assert name == "Prolific"
    assert [g.release_group_id for g in groups] == [g["id"] for g in mb.groups]
    assert mb.requests == [("artist", 0), ("all", 0), ("albums", 0), ("all", 100), ("all", 200)]
    assert musicbrainz.knows_all_release_groups(ARTIST, tmp_path)
    assert musicbrainz.get_early_release_groups(ARTIST, tmp_path) is None  # cleaned up


def test_one_page_asks_only_which_albums_are_official(monkeypatch, tmp_path) -> None:
    mb = _MusicBrainz(monkeypatch, count=12)
    assert len(musicbrainz.get_artist_release_groups(ARTIST, tmp_path)[1]) == 12
    assert mb.requests == [("artist", 0), ("all", 0), ("albums", 0)]


def test_without_albums_there_is_nothing_to_ask(monkeypatch, tmp_path) -> None:
    mb = _MusicBrainz(monkeypatch, count=12)
    mb.groups = [{**group, "type": "Live"} for group in mb.groups]
    musicbrainz.get_artist_release_groups(ARTIST, tmp_path)
    assert mb.requests == [("artist", 0), ("all", 0)]


def test_albums_that_are_not_official_say_so(monkeypatch, tmp_path) -> None:
    mb = _MusicBrainz(monkeypatch, count=12)
    listed = mb.groups
    monkeypatch.setattr(
        musicbrainz, "_browse_albums",
        lambda mbid, offset: {"release-group-list": listed[:1], "release-group-count": 1},
    )
    groups = musicbrainz.get_artist_release_groups(ARTIST, tmp_path)[1]
    albums = {g.release_group_id: g.official for g in groups if g.release_type == "Album"}
    assert albums == {"rg-000": True, "rg-010": False}


def test_goes_on_where_it_stopped(monkeypatch, tmp_path) -> None:
    mb = _MusicBrainz(monkeypatch)
    mb.fail_at = ("all", 200)
    assert len(musicbrainz.get_artist_release_groups(ARTIST, tmp_path)[1]) == 205
    assert not musicbrainz.knows_all_release_groups(ARTIST, tmp_path)

    mb.fail_at = None
    mb.requests.clear()
    assert len(musicbrainz.get_artist_release_groups(ARTIST, tmp_path)[1]) == 250
    assert mb.requests == [("all", 200)]


def test_nothing_early_before_the_albums_are_known(monkeypatch, tmp_path) -> None:
    mb = _MusicBrainz(monkeypatch)
    mb.fail_at = ("albums", 0)
    musicbrainz.get_artist_release_groups(ARTIST, tmp_path)
    assert musicbrainz.get_early_release_groups(ARTIST, tmp_path) is None

    mb.fail_at = ("all", 100)
    musicbrainz.get_artist_release_groups(ARTIST, tmp_path)
    early = musicbrainz.get_early_release_groups(ARTIST, tmp_path)
    assert early is not None
    assert {g["id"] for g in mb.groups if g["type"] == "Album"} <= {
        g.release_group_id for g in early[1]
    }


def test_the_albums_query_is_one_musicbrainz_understands(monkeypatch) -> None:
    urls: list[str] = []

    def open_(self, req, *args, **kwargs):
        urls.append(req.get_full_url())
        raise _refusal(404)

    monkeypatch.setattr("urllib.request.OpenerDirector.open", open_)
    with pytest.raises(musicbrainzngs.ResponseError):
        musicbrainz._browse_albums(ARTIST, 100)
    assert "type=album%7Cep" in urls[0]
    assert "release-group-status=website-default" in urls[0]
    assert "offset=100" in urls[0]
