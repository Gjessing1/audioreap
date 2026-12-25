"""The records of the library's own upkeep: written by the worker, shown by the web app."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from service.acquisition import queue
from service.config import settings
from service.library import maintenance


@pytest.fixture(autouse=True)
def data_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    return tmp_path


async def test_a_run_says_how_far_it_is_and_how_it_went() -> None:
    assert (await maintenance.view("covers"))["state"] in ("", None, "never")
    with maintenance.recorded("covers") as run:
        run.total = 4
        run.step()
        run.save()
        halfway = await maintenance.view("covers")
        run.summary = "3 found"
    assert halfway["active"] and halfway["percent"] == 25
    after = await maintenance.view("covers")
    assert (after["state"], after["active"], after["summary"]) == ("done", False, "3 found")
    assert after["when"]


async def test_a_run_that_breaks_is_recorded_as_failed() -> None:
    with pytest.raises(RuntimeError), maintenance.recorded("lyrics"):
        raise RuntimeError("no network")
    after = await maintenance.view("lyrics")
    assert after["state"] == "failed" and "no network" in after["summary"]


async def test_a_failure_does_not_hide_when_it_last_went_well() -> None:
    with maintenance.recorded("rescan"):
        pass
    good = (await maintenance.view("rescan"))["last_ok"]
    with pytest.raises(RuntimeError), maintenance.recorded("rescan"):
        raise RuntimeError("the disk is gone")
    after = await maintenance.view("rescan")
    assert after["state"] == "failed" and after["last_ok"] == good


async def test_a_record_that_cannot_be_saved_does_not_stop_the_work(monkeypatch, data_dir) -> None:
    (data_dir / "maintenance").write_text("in the way")
    with maintenance.recorded("covers") as run:
        run.step()


async def test_a_damaged_record_reads_as_not_run(data_dir) -> None:
    (data_dir / "maintenance").mkdir()
    (data_dir / "maintenance" / "covers.json").write_text("{half")
    assert not (await maintenance.view("covers"))["active"]


async def test_what_is_already_running_is_not_started_twice(monkeypatch) -> None:
    pool = AsyncMock()

    class Pool:
        async def __aenter__(self):
            return pool

        async def __aexit__(self, *_):
            return None

    monkeypatch.setattr(queue, "arq_pool", Pool)
    if hasattr(maintenance, "arq_pool"):
        monkeypatch.setattr(maintenance, "arq_pool", Pool)
    assert await maintenance.enqueue("replaygain-full") is True
    assert pool.enqueue_job.await_args.args[0] == "backfill_replaygain"
    assert pool.enqueue_job.await_args.kwargs["full"] is True
    assert await maintenance.enqueue("replaygain-full") is False
    assert pool.enqueue_job.await_count == 1
    assert [t["task"].key for t in await maintenance.running()] == ["replaygain-full"]


def test_when_it_was_in_words() -> None:
    def stamp(**ago):
        return (datetime.now(UTC) - timedelta(**ago)).isoformat()
    said = [maintenance.ago(stamp(**a)) for a in ({"seconds": 5}, {"minutes": 5}, {"hours": 3}, {"days": 2})]
    assert len(set(said)) == 4 and "5 min" in said[1]


def test_every_record_is_plain_json(data_dir) -> None:
    with maintenance.recorded("rescan") as run:
        run.summary = "1 added"
    assert json.loads((data_dir / "maintenance" / "rescan.json").read_text())["state"] == "done"
