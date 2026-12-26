"""Unit tests for the failure classifier."""
import yt_dlp.utils as yt_utils

from service.acquisition.states import classify_failure, is_age_gate_error, refusal_kind


def test_video_unavailable_is_permanent() -> None:
    exc = yt_utils.DownloadError("ERROR: Video unavailable")
    fc, _ = classify_failure(exc)
    assert fc == "permanent"


def test_private_video_is_permanent() -> None:
    exc = yt_utils.DownloadError("ERROR: Private video")
    fc, _ = classify_failure(exc)
    assert fc == "permanent"


def test_copyright_is_permanent() -> None:
    exc = yt_utils.DownloadError("ERROR: This video contains content from X (copyright)")
    fc, _ = classify_failure(exc)
    assert fc == "permanent"


def test_age_restricted_is_permanent() -> None:
    exc = yt_utils.DownloadError("ERROR: Sign in to confirm your age")
    fc, _ = classify_failure(exc)
    assert fc == "permanent"


def test_geo_blocked_is_permanent() -> None:
    exc = yt_utils.DownloadError("ERROR: geo-blocked in your region")
    fc, _ = classify_failure(exc)
    assert fc == "permanent"


def test_rate_limit_is_transient() -> None:
    exc = yt_utils.DownloadError("ERROR: HTTP Error 429: Too Many Requests")
    fc, _ = classify_failure(exc)
    assert fc == "transient"


def test_service_unavailable_is_transient() -> None:
    exc = yt_utils.DownloadError("ERROR: HTTP Error 503: Service Unavailable")
    fc, _ = classify_failure(exc)
    assert fc == "transient"


def test_connection_error_is_transient() -> None:
    exc = ConnectionError("Connection reset by peer")
    fc, _ = classify_failure(exc)
    assert fc == "transient"


def test_timeout_is_transient() -> None:
    exc = TimeoutError("timed out")
    fc, _ = classify_failure(exc)
    assert fc == "transient"


def test_unknown_download_error_is_permanent() -> None:
    exc = yt_utils.DownloadError("ERROR: Something completely unexpected")
    fc, _ = classify_failure(exc)
    assert fc == "permanent"


def test_unknown_exception_is_transient() -> None:
    exc = RuntimeError("mystery error")
    fc, _ = classify_failure(exc)
    assert fc == "transient"


def test_error_message_preserved() -> None:
    msg = "ERROR: Video unavailable. The video is not available."
    exc = yt_utils.DownloadError(msg)
    _, returned_msg = classify_failure(exc)
    assert msg in returned_msg


# As YouTube writes it, with a curly apostrophe (2026-12-26).
BOT_CHECK = (
    "ERROR: [youtube] YrTTTxiuER8: Sign in to confirm you’re not a bot. This helps protect our "
    "community. Use --cookies-from-browser or --cookies for the authentication."
)


def test_the_bot_check_is_a_block_and_not_an_age_gate() -> None:
    exc = yt_utils.DownloadError(BOT_CHECK)
    assert refusal_kind(BOT_CHECK) == "block"
    assert not is_age_gate_error(exc)   # or the pipeline goes looking for another video
    failure, message = classify_failure(exc)
    assert failure == "transient"
    assert "cookies" not in message
    assert refusal_kind(message) == "block"   # the job reads it back from the row


def test_an_age_gate_is_still_one() -> None:
    message = "ERROR: Sign in to confirm your age. This video may be inappropriate for some users."
    assert is_age_gate_error(yt_utils.DownloadError(message))
    assert refusal_kind(message) is None


def test_a_session_that_is_shut_out_is_a_block() -> None:
    exc = yt_utils.DownloadError(
        "ERROR: [youtube] x: Video unavailable. This content isn't available, try again later. "
        "The current session has been rate-limited by YouTube for up to an hour."
    )
    assert refusal_kind(str(exc)) == "block"
    assert classify_failure(exc)[0] == "transient"


def test_403_on_the_audio_is_a_warning() -> None:
    exc = yt_utils.DownloadError("ERROR: unable to download video data: HTTP Error 403: Forbidden")
    assert refusal_kind(str(exc)) == "throttle"
    assert classify_failure(exc)[0] == "transient"
