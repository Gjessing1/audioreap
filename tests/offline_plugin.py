"""Loaded by scripts/unit-tests.sh (-p tests.offline_plugin): the tests without the waiting.

There is no network in that container, and nothing here should want one. What would wait for
it (MusicBrainz' one request a second, the pauses between retries) goes on at once instead.
"""
import ssl
import time

import musicbrainzngs

import service.metadata.backoff as backoff

time.sleep = lambda seconds: None
# Without this the limiter would go round and round, waiting for a clock that needs the sleep.
musicbrainzngs.set_rate_limit(False)
# Reading every certificate for each client that will never connect was most of the time.
ssl.SSLContext.set_default_verify_paths = lambda self, *args: None
backoff.backoff_delay = lambda *args, **kwargs: 0
