"""Numeric submission ids are stored with thousands separators, whichever way an uploaded CSV writes them."""
import json

import pandas as pd
import pytest

from app.api.services.uploads import row_to_json
from app.services.submission_ids import format_submission_id
from tests.test_feedback_uploads import build, config, make_df, session_rows  # noqa: F401 (config is a fixture)


@pytest.mark.parametrize("value, expected", [
    (994567, "994,567"), ("994567", "994,567"), (" 994567 ", "994,567"), (994567.0, "994,567"),
    ("994,567", "994,567"), (1234567, "1,234,567"), ("999", "999"), (None, None), ("", ""),
    ("7f9c2ba4-e88f-4d0b-a1c5-3a1f0f6f0a11", "7f9c2ba4-e88f-4d0b-a1c5-3a1f0f6f0a11"), ("ab12", "ab12"),
    ("9" * 5000, "9" * 5000),  # int() refuses it: left as it is for the id check, never an exception
])
def test_format_submission_id(value, expected):
    assert format_submission_id(value) == expected


@pytest.mark.parametrize("report_type", ["story", "discussion"])
@pytest.mark.parametrize("value", [994567, 994567.0, "994567", "994,567"])
def test_story_and_discussion_rows_carry_the_comma_form(report_type, value):
    row = pd.Series({"id": value, "Session ID": "s" * 32}, dtype=object)
    event = json.loads(row_to_json(row, report_type, expected_cols=["id", "Session ID"]))
    assert event["submissionId"] == "994,567"


def test_a_missing_story_id_stays_null():
    row = pd.Series({"id": None, "Session ID": "s" * 32}, dtype=object)
    assert json.loads(row_to_json(row, "story", expected_cols=["id", "Session ID"]))["submissionId"] is None


def test_feedback_session_mixing_both_forms_is_one_session(config):
    rows = session_rows([("R", "STATE_IDENTIFICATION", "a", "b"), ("R", "STATE_IDENTIFICATION", "c", "d")],
                        submission_id="994567")
    rows[-1]["submission_id"] = "994,567"
    events, skipped = build(make_df(rows), config)
    assert skipped == [] and [e["submissionId"] for e in events] == ["994,567"]
