"""Updating yt-dlp in a running container.

The web app searches and the worker downloads, each in a container of its own, so both
have to do this. It lasts until the container is replaced.
"""
from __future__ import annotations

import importlib
import site
import subprocess
import sys


def version() -> str:
    import yt_dlp

    return yt_dlp.version.__version__


def update() -> tuple[str, str]:
    """Install the newest yt-dlp and use it from the next download on. (before, after)"""
    before = version()
    result = subprocess.run(
        [sys.executable, "-m", "pip", "install", "-U", "--disable-pip-version-check", "yt-dlp"],
        capture_output=True, text=True, timeout=120,
    )
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()
        raise RuntimeError(f"pip failed: {lines[-1][:200] if lines else f'exit {result.returncode}'}")
    # The container's user can't write to the system folder, so pip uses the user's own,
    # which Python only looks in when it was there at startup.
    own = site.getusersitepackages()
    if own not in sys.path:
        sys.path.insert(0, own)
    importlib.invalidate_caches()
    found = subprocess.run(
        [sys.executable, "-c", "import yt_dlp; print(yt_dlp.version.__version__)"],
        capture_output=True, text=True, timeout=60,
    ).stdout.strip()
    if found and found != before:
        # Every use imports it where it is used, so the next one gets the new version.
        for name in [n for n in sys.modules if n == "yt_dlp" or n.startswith("yt_dlp.")]:
            del sys.modules[name]
    return before, found or before
