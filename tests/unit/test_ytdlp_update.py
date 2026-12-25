"""Updating yt-dlp while running: the next download has to use the new version."""
from __future__ import annotations

import site
import subprocess
import sys
from types import SimpleNamespace

import pytest

from service.providers import ytdlp_update


@pytest.fixture
def installed(monkeypatch, tmp_path):
    """An old yt-dlp in the system folder, and pip that puts another in the user's own."""
    system, own = tmp_path / "system", tmp_path / "own"
    kept = {n: m for n, m in sys.modules.items() if n.split(".")[0] == "yt_dlp"}
    for name in kept:
        del sys.modules[name]

    def put(folder, version):
        (folder / "yt_dlp").mkdir(parents=True)
        (folder / "yt_dlp" / "__init__.py").write_text("from . import version\n")
        (folder / "yt_dlp" / "version.py").write_text(f"__version__ = {version!r}\n")

    put(system, "old")
    monkeypatch.setattr(sys, "path", [str(system), *sys.path])
    monkeypatch.setattr(site, "getusersitepackages", lambda: str(own))
    pip = SimpleNamespace(version="new", returncode=0, stderr="")

    def run(command, **_kwargs):
        if "pip" not in command:
            return SimpleNamespace(stdout=f"{pip.version}\n")
        if pip.returncode == 0 and pip.version != "old":
            put(own, pip.version)
        return pip

    monkeypatch.setattr(subprocess, "run", run)
    yield pip
    for name in [n for n in sys.modules if n.split(".")[0] == "yt_dlp"]:
        del sys.modules[name]
    sys.modules.update(kept)


def test_the_new_version_is_used_without_a_restart(installed) -> None:
    assert ytdlp_update.version() == "old"
    assert ytdlp_update.update() == ("old", "new")
    assert ytdlp_update.version() == "new"


def test_nothing_newer_changes_nothing(installed) -> None:
    installed.version = "old"
    import yt_dlp
    assert ytdlp_update.update() == ("old", "old")
    assert sys.modules["yt_dlp"] is yt_dlp


def test_a_failing_pip_says_why(installed) -> None:
    installed.returncode, installed.stderr = 1, "WARNING: slow\nERROR: No matching distribution"
    with pytest.raises(RuntimeError, match="No matching distribution"):
        ytdlp_update.update()
    assert ytdlp_update.version() == "old"
