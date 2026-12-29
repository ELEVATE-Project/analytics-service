"""
Unit tests for the identity and timestamp rules of the `wide_form` adapter (app/api/services/feedback_gforms.py):
the natural key `source_ref` is built from the respondent's ANSWERS ONLY, and the timestamp is optional.
Synthetic headers and answers only; no network, no files.
"""
import hashlib
import json
import unicodedata

import pandas as pd
import pytest

from app.api.services.feedback_gforms import (
    build_gforms_events,
    check_gforms_file,
    prepare_gforms_responses,
)
from seed_support import FEEDBACK_PROGRAM_NAME, PERSONAS

YOUTH = PERSONAS["Youth"]
PROGRAM = {"id": YOUTH["program_id"], "name": FEEDBACK_PROGRAM_NAME}
LEADER = {"id": YOUTH["leader_category_id"], "name": "Youth"}

AGE = "How old are you?"
HOPE = "What is your biggest hope?"
WORRY = "What is your biggest worry?"


def question(key, text, kind="open"):
    return {"headers": [text], "question_key": key, "text": text, "kind": kind}


def make_config(formats=None, with_timestamp=True):
    cfg = {
        "session_type": "Youth_Voice",
        "adapter": "wide_form",
        "default_completion": "COMPLETED",
        "language": {"default": "en"},
        "forms": {"f": {"name": "F", "questionnaire_version": "V1", "questions": [
            question("AGE", AGE, "metadata"), question("HOPE", HOPE), question("WORRY", WORRY)]}},
    }
    if with_timestamp:
        cfg["timestamp_column"] = "Timestamp"
        cfg["datetime"] = {"formats": formats if formats is not None else ["%m/%d/%Y %H:%M:%S"],
                           "fallback_timezone": "Asia/Kolkata"}
    return cfg


def frame(rows, columns=("Timestamp", AGE, HOPE, WORRY)):
    return pd.DataFrame(rows, columns=list(columns)).astype(str)


def prepare(df, cfg):
    return prepare_gforms_responses(df, cfg)


def refs(df, cfg):
    return [r["source_ref"] for r in prepare(df, cfg)[0]]


def build(responses, **kwargs):
    kw = dict(known_refs=set(), program_info=PROGRAM, leader_info=LEADER, tenant_code="mitra",
              source="google_forms", published_at="2026-10-20T00:00:00.000Z")
    kw.update(kwargs)
    return build_gforms_events(responses, **kw)


# ---------------------------------------------------------------------------------------------
# source_ref: answers only
# ---------------------------------------------------------------------------------------------

class TestAnswersOnlyKey:
    def test_it_is_the_sha256_of_the_sorted_question_key_answer_pairs(self):
        cfg = make_config()
        (ref,) = refs(frame([("10/2/2026 10:09:20", " 22 ", "Good  jobs", "")]), cfg)
        payload = json.dumps([["AGE", "22"], ["HOPE", "Good jobs"]], ensure_ascii=False,
                             separators=(",", ":")).encode("utf-8")
        assert ref == hashlib.sha256(payload).hexdigest()

    def test_same_answers_in_another_row_timestamp_or_order_give_the_same_ref(self):
        cfg = make_config()
        df = frame([("10/2/2026 10:09:20", "22", "jobs", "prices"),
                    ("11/9/2026 01:02:03", "30", "peace", "rent"),
                    ("12/1/2026 23:59:59", "22", "jobs", "prices")])
        # row 3 is row 1 again with another timestamp: it collapses into it
        responses, _, stats = prepare(df, cfg)
        assert len(responses) == 2 and stats["collapsed_duplicates"] == 1
        reordered = df.iloc[::-1].reset_index(drop=True)
        assert set(refs(reordered, cfg)) == {r["source_ref"] for r in responses}

    def test_a_missing_or_different_timestamp_column_gives_the_same_ref(self):
        cfg = make_config()
        with_ts = refs(frame([("10/2/2026 10:09:20", "22", "jobs", "prices")]), cfg)
        blank_ts = refs(frame([("", "22", "jobs", "prices")]), cfg)
        no_ts_column = refs(frame([("22", "jobs", "prices")], columns=(AGE, HOPE, WORRY)), cfg)
        no_ts_config = refs(frame([("22", "jobs", "prices")], columns=(AGE, HOPE, WORRY)),
                            make_config(with_timestamp=False))
        assert with_ts == blank_ts == no_ts_column == no_ts_config

    def test_an_nfc_and_an_nfd_answer_give_the_same_ref_and_the_stored_text_is_unchanged(self):
        cfg = make_config()
        nfc = unicodedata.normalize("NFC", "caf\u00e9 \u0915\u093f\u0924\u093e\u092c")
        nfd = unicodedata.normalize("NFD", nfc)
        assert nfc != nfd
        rows_nfc = frame([("10/2/2026 10:09:20", "22", nfc, "")])
        rows_nfd = frame([("10/2/2026 10:09:20", "22", nfd, "")])
        assert refs(rows_nfc, cfg) == refs(rows_nfd, cfg)
        (response,) = prepare(rows_nfd, cfg)[0]
        assert [a["answer"] for a in response["answers"] if a["question_key"] == "HOPE"] == [nfd]
        payload = json.dumps([["AGE", "22"], ["HOPE", nfc]], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        assert response["source_ref"] == hashlib.sha256(payload).hexdigest()

    def test_the_form_key_and_the_language_are_not_part_of_it(self):
        cfg = make_config()
        cfg["forms"]["other"] = {"name": "Other", "questionnaire_version": "V2", "questions": [
            question("AGE", AGE, "metadata"), question("HOPE", HOPE), question("WORRY", WORRY),
            question("EXTRA", "Anything else?")]}
        cfg["language"]["default"] = "hi"
        df = frame([("10/2/2026 10:09:20", "22", "jobs", "prices")])
        base = prepare(df, make_config())[0][0]
        other = prepare(df, cfg)[0][0]
        assert base["language"] == "en" and other["language"] == "hi"
        assert base["source_ref"] == other["source_ref"]

    def test_a_different_answer_gives_a_different_ref(self):
        cfg = make_config()
        a, b = refs(frame([("10/2/2026 10:09:20", "22", "jobs", "prices"),
                           ("10/2/2026 10:09:20", "22", "jobs", "taxes")]), cfg)
        assert a != b

    def test_a_different_set_of_answered_questions_gives_a_different_ref(self):
        cfg = make_config()
        a, b, c = refs(frame([("", "22", "jobs", ""), ("", "22", "", "jobs"), ("", "22", "jobs", "jobs")]), cfg)
        assert len({a, b, c}) == 3          # same text under another question, or one answer more

    def test_a_collapsed_duplicate_is_counted_and_keeps_the_first_row(self):
        cfg = make_config()
        df = frame([("10/2/2026 10:09:20", "22", "jobs", "prices"),
                    ("10/2/2026 10:09:20", "22", "jobs", "prices"),
                    ("10/2/2026 10:09:21", "22", "jobs", "prices"),
                    ("10/2/2026 10:09:20", "23", "jobs", "prices")])
        responses, skipped, stats = prepare(df, cfg)
        assert skipped == [] and len(responses) == 2
        assert stats == {"rows_read": 4, "collapsed_duplicates": 2}
        assert responses[0]["timestamp_iso"] == "2026-10-02T10:09:20"      # the first row of the pair

    def test_reupload_skips_the_stored_responses_and_ids_are_drawn_only_for_new_ones(self):
        cfg = make_config()
        old = frame([("10/2/2026 10:09:20", "22", "jobs", "prices"), ("10/2/2026 10:09:20", "30", "peace", "rent")])
        stored = {e["data"]["sourceRef"] for e in build(prepare(old, cfg)[0])[0]}
        # the same answers re-sent later with other timestamps (or none), plus one new response
        again = frame([("11/2/2026 08:00:00", "22", "jobs", "prices"), ("", "30", "peace", "rent"),
                       ("11/2/2026 08:00:01", "41", "calm", "debt")])
        calls = []

        def factory():
            calls.append(1)
            return f"id-{len(calls)}"
        events, stats = build(prepare(again, cfg)[0], known_refs=stored, id_factory=factory)
        assert stats == {"new": 1, "already_stored": 2} and len(calls) == 1
        assert events[0]["submissionId"] == events[0]["sessionId"] == "id-1"

    def test_no_other_place_adds_a_prefix_to_the_ref(self):
        cfg = make_config()
        responses = prepare(frame([("10/2/2026 10:09:20", "22", "jobs", "prices")]), cfg)[0]
        events, _ = build(responses)
        assert events[0]["data"]["sourceRef"] == responses[0]["source_ref"]
        assert ":" not in events[0]["data"]["sourceRef"]


# ---------------------------------------------------------------------------------------------
# Optional timestamp
# ---------------------------------------------------------------------------------------------

class TestOptionalTimestamp:
    def test_a_blank_timestamp_no_longer_skips_the_response(self):
        responses, skipped, _ = prepare(frame([("", "22", "jobs", "prices"), ("  ", "30", "peace", "rent")]), make_config())
        assert skipped == [] and len(responses) == 2
        assert all(r["submission_date"] is None and r["timestamp_iso"] is None for r in responses)

    def test_a_file_without_the_timestamp_column_loads(self):
        df = frame([("22", "jobs", "prices")], columns=(AGE, HOPE, WORRY))
        assert check_gforms_file(df, make_config()) == []
        responses, skipped, _ = prepare(df, make_config())
        assert skipped == [] and responses[0]["submission_date"] is None

    def test_a_config_without_timestamp_column_and_datetime_is_valid(self):
        cfg = make_config(with_timestamp=False)
        assert "datetime" not in cfg and "timestamp_column" not in cfg
        # a 'Timestamp' column is then simply an unmapped column, reported like any other
        errors = check_gforms_file(frame([("x", "22", "jobs", "prices")]), cfg)
        assert any("Timestamp" in e and "Unmapped" in e for e in errors)
        assert check_gforms_file(frame([("22", "jobs", "prices")], columns=(AGE, HOPE, WORRY)), cfg) == []

    def test_datetime_is_required_with_timestamp_column(self):
        cfg = make_config()
        del cfg["datetime"]
        with pytest.raises(ValueError, match="datetime"):
            check_gforms_file(frame([("", "22", "jobs", "prices")]), cfg)
        cfg["datetime"] = {"formats": []}
        with pytest.raises(ValueError, match="formats"):
            check_gforms_file(frame([("", "22", "jobs", "prices")]), cfg)

    @pytest.mark.parametrize("value", ["", "   "])
    def test_timestamp_column_must_be_a_non_empty_string(self, value):
        cfg = make_config()
        cfg["timestamp_column"] = value
        with pytest.raises(ValueError, match="timestamp_column"):
            check_gforms_file(frame([("", "22", "jobs", "prices")]), cfg)

    def test_a_non_blank_value_in_no_accepted_format_is_still_skipped_with_a_problem(self):
        df = frame([("tomorrow", "22", "jobs", "prices"), ("26/9/2026 09:00:00", "23", "jobs", "prices")])
        responses, skipped, _ = prepare(df, make_config())
        assert responses == [] and [s["row"] for s in skipped] == [1, 2]
        assert skipped[0]["problems"][0].startswith("Timestamp does not match any of the accepted formats")
        assert "tomorrow" not in skipped[0]["problems"][0]

    def test_date_only_values_read_as_midnight_in_the_fallback_timezone(self):
        cfg = make_config(formats=["%m/%d/%Y %H:%M:%S", "%m/%d/%Y"])
        df = frame([("11/4/2026", "22", "a", "b"),                  # non-padded month and day
                    ("11/19/2026", "23", "a", "b"),
                    ("11/19/2026 17:30:05", "24", "a", "b"),        # a date-time still takes the first format
                    ("11/04/2026 08:00:00", "25", "a", "b")])
        responses, skipped, _ = prepare(df, cfg)
        assert skipped == []
        assert [r["timestamp_iso"] for r in responses] == [
            "2026-11-04T00:00:00", "2026-11-19T00:00:00", "2026-11-19T17:30:05", "2026-11-04T08:00:00"]
        assert responses[0]["submission_date"] == "2026-11-03T18:30:00.000Z"      # 00:00 IST
        assert responses[2]["submission_date"] == "2026-11-19T12:00:05.000Z"

    def test_formats_are_tried_in_order_and_a_date_only_string_never_matches_the_date_time_format(self):
        # the date-only format listed FIRST must not swallow a date-time (trailing data), and a date-only string
        # must not match the date-time format: each value lands on exactly the format that fits it
        cfg = make_config(formats=["%m/%d/%Y", "%m/%d/%Y %H:%M:%S"])
        df = frame([("11/4/2026", "22", "a", "b"), ("11/4/2026 10:11:12", "23", "a", "b")])
        responses, skipped, _ = prepare(df, cfg)
        assert skipped == []
        assert [r["timestamp_iso"] for r in responses] == ["2026-11-04T00:00:00", "2026-11-04T10:11:12"]

    def test_date_only_is_refused_when_the_config_lists_only_the_date_time_format(self):
        responses, skipped, _ = prepare(frame([("11/4/2026", "22", "a", "b")]), make_config())
        assert responses == [] and len(skipped) == 1

    def test_the_event_of_a_response_without_a_date_carries_none(self):
        responses = prepare(frame([("", "22", "jobs", "prices")]), make_config())[0]
        (event,), stats = build(responses)
        assert stats == {"new": 1, "already_stored": 0}
        assert event["data"]["submissionDate"] is None
        assert all(m["messageAt"] is None for m in event["data"]["messages"])
        assert json.loads(json.dumps(event, allow_nan=False)) == event

    def test_the_event_of_a_response_with_a_date_is_unchanged(self):
        responses = prepare(frame([("10/2/2026 10:09:20", "22", "jobs", "prices")]), make_config())[0]
        (event,), _ = build(responses)
        assert event["data"]["submissionDate"] == "2026-10-02T04:39:20.000Z"
        assert {m["messageAt"] for m in event["data"]["messages"]} == {"2026-10-02T04:39:20.000Z"}
