"""
Unit tests of the backfill's fill decision (migrate-scripts/backfill_session_fields.py): which empty
completion_status / session_type / user_location / language get filled from prod, matched on session_id.
SYNTHETIC data only, no database.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "migrate-scripts"))
from backfill_session_fields import plan_fills  # noqa: E402


# ------------------------------------------------------------------ backfill: plan_fills
def _stored(sid, **kw):
    row = {"submission_id": sid, "submission_type": "story", "session_id": "s-" + sid.replace(",", ""),
           "session_type": None, "completion_status": None, "user_location": None, "language": "en"}
    row.update(kw)
    return row


def _prod(sid, **kw):
    row = {"submission_id": sid, "session_id": "s-" + sid, "session_status": "IN_PROGRESS",
           "session_type": "guest-mi-story", "user_location": "Sample Town, Sample State", "language": "hi"}
    row.update(kw)
    return row


def test_plan_fills_fills_the_story_language_only_for_stories():
    stored = [_stored("1,101", completion_status="COMPLETED", session_type="x", user_location="L", language=None),
              _stored("1,102", submission_type="discussion", completion_status="COMPLETED", session_type="x",
                      user_location=None, language=None)]
    fills, counts = plan_fills(stored, [_prod("1101"), _prod("1102")])
    assert fills == [{"submission_id": "1,101", "submission_type": "story", "language": "hi"},
                     {"submission_id": "1,102", "submission_type": "discussion",
                      "user_location": "Sample Town, Sample State"}]
    assert counts["fill_language"] == 1



def test_plan_fills_defaults_an_empty_story_language_to_en():
    stored = [_stored("1,111", completion_status="COMPLETED", session_type="x", user_location="L", language=None),
              _stored("1,112", completion_status="COMPLETED", session_type="x", user_location="L", language="ta")]
    fills, counts = plan_fills(stored, [_prod("1111", language=" "), _prod("1112", language=None)])
    assert fills == [{"submission_id": "1,111", "submission_type": "story", "language": "en"}]
    assert counts["fill_language"] == 1

def test_plan_fills_fills_every_empty_field_matching_comma_ids():
    fills, counts = plan_fills([_stored("1,001")], [_prod("1001")])
    assert fills == [{"submission_id": "1,001", "submission_type": "story", "completion_status": "IN_PROGRESS",
                      "session_type": "guest-mi-story", "user_location": "Sample Town, Sample State"}]
    assert counts["rows_to_update"] == 1


def test_plan_fills_never_overwrites_a_stored_value():
    stored = _stored("1,002", completion_status="COMPLETED", session_type="normal")
    fills, _ = plan_fills([stored], [_prod("1002")])
    assert fills == [{"submission_id": "1,002", "submission_type": "story",
                      "user_location": "Sample Town, Sample State"}]


def test_plan_fills_treats_blank_as_empty_and_skips_blank_prod_values():
    stored = _stored("1,003", completion_status="  ", session_type="")
    fills, counts = plan_fills([stored], [_prod("1003", session_type="", user_location=None)])
    assert fills == [{"submission_id": "1,003", "submission_type": "story", "completion_status": "IN_PROGRESS"}]
    assert counts["fill_session_type"] == 0 and counts["fill_user_location"] == 0


def test_plan_fills_skips_and_counts_the_rows_it_cannot_fill():
    stored = [_stored("1,004"), _stored("1,005", session_id=" "), _stored("1,006", completion_status="COMPLETED",
                                                                          session_type="x", user_location=None)]
    prod = [_prod("1004", session_id="another-session"), _prod("1006", user_location="")]
    fills, counts = plan_fills(stored, prod)
    assert fills == []
    assert counts["missing_in_prod"] == 1
    assert counts["no_session_id"] == 1
    assert counts["nothing_in_prod_to_fill"] == 1


def test_plan_fills_matches_on_session_id_even_when_the_ids_differ():
    stored = [_stored("8,802", session_id="sess-a"), _stored("blur-1-01", session_id="sess-b")]
    prod = [_prod("2289", session_id="sess-a"), _prod("9999", session_id=" sess-b ")]
    fills, counts = plan_fills(stored, prod)
    assert [f["submission_id"] for f in fills] == ["8,802", "blur-1-01"]
    assert counts["rows_to_update"] == 2


def test_plan_fills_keeps_the_raw_location():
    fills, _ = plan_fills([_stored("1,007")], [_prod("1007", user_location="  Town ,State ")])
    assert fills[0]["user_location"] == "  Town ,State "
