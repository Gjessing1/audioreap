"""What the pipeline found odd, as the person deciding reads it."""
import pytest

from service.api.review_reasons import explain


@pytest.mark.parametrize(("written", "label", "short"), [
    ("Duration mismatch: expected 4:08, got 4:45 — may be a different version",
     "Duration mismatch", "37 seconds longer than expected"),
    ("Duration mismatch: expected 3:44, got 2:30 — may be a different version",
     "Duration mismatch", "1 minute 14 seconds shorter than expected"),
    ("Something nobody foresaw", "Check this track", "Something nobody foresaw"),
])
def test_a_reason_has_a_heading_and_a_short_line(written: str, label: str, short: str) -> None:
    [reason] = explain(written)
    assert (reason.label, reason.short) == (label, short)


def test_the_measured_difference_comes_before_the_rounded_one() -> None:
    [reason] = explain("Duration mismatch: expected 4:08, got 4:45 — may be a different version", 38.2)
    assert reason.short == "38 seconds longer than expected"
    # Another version is not a wrong one.
    assert "may be another version" in reason.text and "wrong" not in reason.text.lower()


def test_several_reasons_stay_apart_and_none_is_none() -> None:
    assert len(explain("Duration mismatch: expected 4:08, got 4:45 — x | Something else")) == 2
    assert explain(None) == [] == explain("")
