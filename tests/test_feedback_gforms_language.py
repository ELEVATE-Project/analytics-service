"""
Unit tests for native-script header aliases and the per-response language of the `wide_form` adapter
(app/api/services/feedback_gforms.py). Synthetic headers and answers only; no network, no files.
"""
import pandas as pd
import pytest

from app.api.services.feedback_gforms import (
    build_gforms_events,
    check_gforms_file,
    match_gforms_form,
    normalise_header,
    prepare_gforms_responses,
)
from seed_support import FEEDBACK_PROGRAM_NAME, PERSONAS

YOUTH = PERSONAS["Youth"]
PROGRAM = {"id": YOUTH["program_id"], "name": FEEDBACK_PROGRAM_NAME}
LEADER = {"id": YOUTH["leader_category_id"], "name": "Youth"}

AGE = "How old are you?"
HOPE = "What is your biggest hope?"
WORRY = "What is your biggest worry?"
AGE_KN = "ನಿಮ್ಮ ವಯಸ್ಸು ಎಷ್ಟು?"
HOPE_KN = "ನಿಮ್ಮ ದೊಡ್ಡ ಆಸೆ ಏನು?"
WORRY_KN = "ನಿಮ್ಮ ದೊಡ್ಡ ಚಿಂತೆ ಏನು?"
NAMES = {"Hindi": "hi", "Kannada": "kn", "Marathi": "mr", "Telugu": "te", "Odia": "or", "English": "en"}


def question(key, text, headers, kind="open"):
    return {"headers": headers, "question_key": key, "text": text, "kind": kind}


def make_config(language_column=True):
    language = {"default": "en", "script_detect": {"kn": "[\\u0C80-\\u0CFF]", "hi": "[\\u0900-\\u097F]"}}
    if language_column:
        language["column"] = "Language"
        language["names"] = dict(NAMES)
    return {
        "session_type": "Youth_Voice",
        "adapter": "wide_form",
        "timestamp_column": "Timestamp",
        "datetime": {"formats": ["%m/%d/%Y %H:%M:%S", "%m/%d/%Y"], "fallback_timezone": "Asia/Kolkata"},
        "default_completion": "COMPLETED",
        "ignored_columns": ["Email Address"],
        "language": language,
        "forms": {"f": {"name": "F", "questionnaire_version": "V1", "questions": [
            question("AGE", AGE, [AGE, AGE_KN], "metadata"),
            question("HOPE", HOPE, [HOPE, HOPE_KN]),
            question("WORRY", WORRY, [WORRY, WORRY_KN])]}},
    }


def frame(rows, columns):
    return pd.DataFrame(rows, columns=list(columns)).astype(str)


ENGLISH_COLS = ("Timestamp", "Language", AGE, HOPE, WORRY)
KANNADA_COLS = ("Timestamp", "Language", AGE_KN, HOPE_KN, WORRY_KN)


def english_frame(rows):
    return frame(rows, ENGLISH_COLS)


def languages(df, cfg):
    return [r["language"] for r in prepare_gforms_responses(df, cfg)[0]]


# ---------------------------------------------------------------------------------------------
# Native-script header aliases
# ---------------------------------------------------------------------------------------------

class TestNativeHeaders:
    @pytest.mark.parametrize("header,expected", [
        (AGE_KN, AGE_KN),
        ("  ನಿಮ್ಮ \n ವಯಸ್ಸು ಎಷ್ಟು? / ", AGE_KN),
        ('ನಿಮ್ಮ ವಯಸ್ಸು ಎಷ್ಟು?”', AGE_KN),
        ("हिन्दी प्रश्न ?", "हिन्दी प्रश्न ?"),
        # unchanged behaviour: English and bilingual headers
        ("How old are you? ನಿಮ್ಮ ವಯಸ್ಸು ಎಷ್ಟು?", "How old are you?"),
        ("How old are you?\n/ನಿಮ್ಮ ವಯಸ್ಸು ಎಷ್ಟು?”", "How old are you?"),
        ("ನಿಮ್ಮ ವಯಸ್ಸು / How old are you?", "How old are you?"),
        ("Child’s name", "Child’s name"),
        ("", ""),
    ])
    def test_normalise(self, header, expected):
        assert normalise_header(header) == expected

    def test_different_native_headers_no_longer_collide(self):
        assert normalise_header(HOPE_KN) != normalise_header(WORRY_KN) != normalise_header(AGE_KN)
        assert normalise_header(HOPE_KN) != ""

    def test_native_normalisation_is_idempotent(self):
        once = normalise_header(" " + HOPE_KN + " / ")
        assert normalise_header(once) == once

    def test_a_kannada_only_csv_matches_the_form_through_the_aliases(self):
        df = frame([("10/2/2026 10:09:20", "Kannada", "22", "ಕೆಲಸ", "ಬೆಲೆ")], KANNADA_COLS)
        assert match_gforms_form(df, make_config()) == ("f", [])
        assert check_gforms_file(df, make_config()) == []

    def test_native_and_english_headers_give_the_same_response(self):
        cfg = make_config()
        kn = prepare_gforms_responses(frame([("10/2/2026", "English", "22", "jobs", "prices")], KANNADA_COLS), cfg)[0][0]
        en = prepare_gforms_responses(frame([("10/2/2026", "English", "22", "jobs", "prices")], ENGLISH_COLS), cfg)[0][0]
        assert kn["source_ref"] == en["source_ref"] and kn["answers"] == en["answers"]

    def _events(self, cfg, df):
        responses = prepare_gforms_responses(df, cfg)[0]
        return build_gforms_events(
            responses, known_refs=set(), program_info=PROGRAM, leader_info=LEADER, tenant_code="mitra",
            source="google_forms", published_at="2026-10-20T00:00:00.000Z", config=cfg)[0]

    # CHANGED: a Kannada-only header is now kept as the question row's message, the config English as translated_message
    def test_native_header_is_kept_as_the_question_message_with_the_english_beside_it(self):
        cfg = make_config()
        (event,) = self._events(cfg, frame([("10/2/2026", "Kannada", "22", "ಕೆಲಸ", "ಬೆಲೆ")], KANNADA_COLS))
        messages = event["data"]["messages"]
        questions = [m for m in messages if m["parentSequence"] is None]
        answers = [m for m in messages if m["parentSequence"] is not None]
        assert [m["message"] for m in questions] == [AGE_KN, HOPE_KN, WORRY_KN]
        assert [m["translatedMessage"] for m in questions] == [AGE, HOPE, WORRY]
        assert [m["questionKey"] for m in questions] == ["AGE", "HOPE", "WORRY"]
        assert [m["sequence"] for m in messages] == [1, 2, 3, 4, 5, 6]
        assert all(m["translatedMessage"] is None for m in answers)
        assert [m["message"] for m in answers] == ["22", "ಕೆಲಸ", "ಬೆಲೆ"]
        assert event["submissionId"] == event["sessionId"]

    def test_english_headers_keep_the_english_text_with_no_translation(self):
        (event,) = self._events(make_config(), english_frame([("10/2/2026", "English", "22", "jobs", "prices")]))
        questions = [m for m in event["data"]["messages"] if m["parentSequence"] is None]
        assert [m["message"] for m in questions] == [AGE, HOPE, WORRY]
        assert all(m["translatedMessage"] is None for m in questions)

    # CHANGED: a bilingual header used to give the config English only; now the whole header is the original message
    def test_a_bilingual_or_mixed_header_is_kept_whole_with_the_english_beside_it(self):
        mixed = "ನಿಮ್ಮ age ಎಷ್ಟು?"
        cols = ("Timestamp", "Language", AGE + " / " + AGE_KN, HOPE_KN, WORRY)
        cfg = make_config()
        cfg["forms"]["f"]["questions"][1]["headers"].append(mixed)
        (event,) = self._events(cfg, frame([("10/2/2026", "English", "22", "jobs", "prices")], cols))
        questions = [m for m in event["data"]["messages"] if m["parentSequence"] is None]
        assert [m["message"] for m in questions] == [AGE + " / " + AGE_KN, HOPE_KN, WORRY]
        assert [m["translatedMessage"] for m in questions] == [AGE, HOPE, None]
        cols = ("Timestamp", "Language", AGE, mixed, WORRY)
        (event,) = self._events(cfg, frame([("10/2/2026", "English", "22", "jobs", "prices")], cols))
        questions = [m for m in event["data"]["messages"] if m["parentSequence"] is None]
        assert [m["message"] for m in questions] == [AGE, mixed, WORRY]
        assert [m["translatedMessage"] for m in questions] == [None, HOPE, None]

    def test_every_script_is_kept_as_the_question_message(self):
        headers = ["आपकी उम्र क्या है?", "తెలుగు ప్రశ్న", "ଓଡ଼ିଆ ପ୍ରଶ୍ନ", "ગુજરાતી પ્રશ્ન", "தமிழ் கேள்வி", "অসমীয়া প্ৰশ্ন"]
        for header in headers:
            cfg = make_config()
            cfg["forms"]["f"]["questions"][0]["headers"].append(header)
            cols = ("Timestamp", "Language", header, HOPE, WORRY)
            (event,) = self._events(cfg, frame([("10/2/2026", "English", "22", "jobs", "prices")], cols))
            first = event["data"]["messages"][0]
            assert first["message"] == header and first["translatedMessage"] == AGE

    def test_header_whitespace_is_collapsed_and_a_typographic_apostrophe_stays_english(self):
        from app.api.services.feedback_gforms import _native_header
        assert _native_header("ನಿಮ್ಮ\n  ವಯಸ್ಸು ಎಷ್ಟು?") == "ನಿಮ್ಮ ವಯಸ್ಸು ಎಷ್ಟು?"
        assert _native_header("Child\u2019s name") is None and _native_header("Caf\u00e9 name?") is None

    def test_a_mixed_sheet_marks_only_the_native_question_rows(self):
        cols = ("Timestamp", "Language", AGE, HOPE_KN, WORRY)
        (event,) = self._events(make_config(), frame([("10/2/2026", "Kannada", "22", "ಕೆಲಸ", "prices")], cols))
        questions = [m for m in event["data"]["messages"] if m["parentSequence"] is None]
        assert [m["message"] for m in questions] == [AGE, HOPE_KN, WORRY]
        assert [m["translatedMessage"] for m in questions] == [None, HOPE, None]

    def test_the_native_header_does_not_change_the_response_identity(self):
        cfg = make_config()
        kn = prepare_gforms_responses(frame([("10/2/2026", "English", "22", "jobs", "prices")], KANNADA_COLS), cfg)[0][0]
        en = prepare_gforms_responses(english_frame([("10/2/2026", "English", "22", "jobs", "prices")]), cfg)[0][0]
        assert kn["source_ref"] == en["source_ref"]
        assert kn["question_headers"] == {0: AGE_KN, 1: HOPE_KN, 2: WORRY_KN} and en["question_headers"] == {}

    def test_an_unmatched_native_header_is_reported_without_leaking_data(self):
        cols = ("Timestamp", "Language", AGE_KN, "ಇದು ಹೊಸ ಪ್ರಶ್ನೆ")
        df = frame([("10/2/2026", "Kannada", "SECRET-ANSWER-1", "SECRET-ANSWER-2")], cols)
        form_key, errors = match_gforms_form(df, make_config())
        assert form_key is None
        joined = " | ".join(errors)
        assert "Unmapped column(s)" in joined and "ಇದು ಹೊಸ ಪ್ರಶ್ನೆ" in joined
        assert "SECRET-ANSWER" not in joined and "10/2/2026" not in joined

    def test_two_native_headers_of_one_question_are_still_a_clash(self):
        cfg = make_config()
        cfg["forms"]["f"]["questions"][1]["headers"].append("ನಿಮ್ಮ ಆಸೆ")
        df = frame([("10/2/2026", "Kannada", "22", "a", "b")], ("Timestamp", "Language", AGE_KN, HOPE_KN, "ನಿಮ್ಮ ಆಸೆ"))
        form_key, errors = match_gforms_form(df, cfg)
        assert form_key is None and any("HOPE" in e for e in errors)


# ---------------------------------------------------------------------------------------------
# Language column
# ---------------------------------------------------------------------------------------------

class TestLanguageColumn:
    def test_the_language_column_is_not_a_question_and_not_unmapped(self):
        df = english_frame([("10/2/2026", "Hindi", "22", "jobs", "prices")])
        assert match_gforms_form(df, make_config()) == ("f", [])
        responses, _, _ = prepare_gforms_responses(df, make_config())
        assert [a["question_key"] for a in responses[0]["answers"]] == ["AGE", "HOPE", "WORRY"]
        assert "Hindi" not in [a["answer"] for a in responses[0]["answers"]]

    def test_without_the_config_keys_the_column_is_an_unmapped_header(self):
        df = english_frame([("10/2/2026", "Hindi", "22", "jobs", "prices")])
        form_key, errors = match_gforms_form(df, make_config(language_column=False))
        assert form_key is None and any("Language" in e for e in errors)

    def test_a_file_without_the_language_column_uses_detection_then_default(self):
        cols = ("Timestamp", AGE, HOPE, WORRY)
        df = frame([("10/2/2026", "22", "jobs", "prices"), ("10/2/2026", "22", "ಕೆಲಸ", "prices")], cols)
        assert languages(df, make_config()) == ["en", "kn"]

    def test_the_column_header_is_found_by_its_normalised_text(self):
        cols = ("Timestamp", " Language\n", AGE, HOPE, WORRY)
        df = frame([("10/2/2026", "Hindi", "22", "jobs", "prices")], cols)
        assert languages(df, make_config()) == ["hi"]

    def test_a_mapped_non_english_code_wins_whatever_the_script(self):
        df = english_frame([("10/2/2026", "Hindi", "22", "jobs", "prices"),
                            ("10/2/2026", "Marathi", "22", "ಕೆಲಸ", "prices"),     # the label beats the script
                            ("10/2/2026", "Odia", "23", "jobs", "prices"),
                            ("10/2/2026", "Telugu", "24", "jobs", "prices")])
        assert languages(df, make_config()) == ["hi", "mr", "or", "te"]

    def test_the_label_is_trimmed_and_case_insensitive(self):
        df = english_frame([("10/2/2026", "  kannada ", "22", "jobs", "prices"),
                            ("10/2/2026", "HINDI", "23", "jobs", "prices"),
                            ("10/2/2026", "Marathi\u00a0\n", "24", "jobs", "prices")])
        assert languages(df, make_config()) == ["kn", "hi", "mr"]

    def test_an_english_label_falls_back_to_detection_so_kannada_text_still_becomes_kn(self):
        df = english_frame([("10/2/2026", "English", "22", "ಕೆಲಸ", "prices"),
                            ("10/2/2026", "English", "23", "jobs", "prices")])
        assert languages(df, make_config()) == ["kn", "en"]

    def test_a_blank_label_falls_back_to_detection_then_to_the_default(self):
        cfg = make_config()
        cfg["language"]["default"] = "hi"
        df = english_frame([("10/2/2026", "", "22", "ಕೆಲಸ", "prices"),
                            ("10/2/2026", "  ", "23", "jobs", "prices")])
        assert languages(df, cfg) == ["kn", "hi"]

    # NEW: a script the config has no script_detect pattern for is still recognised (shared translation script table)
    def test_an_unconfigured_script_falls_back_to_the_dominant_script_of_the_answers(self):
        cols = ("Timestamp", AGE, HOPE, WORRY)
        rows = [("10/2/2026", "22", "ఉద్యోగం", "prices"), ("10/2/2026", "22", "வேலை", "prices"),
                ("10/2/2026", "22", "ജോലി", "prices"), ("10/2/2026", "22", "ଚାକିରି", "prices"),
                ("10/2/2026", "22", "નોકરી", "prices"), ("10/2/2026", "22", "ਨੌਕਰੀ", "prices"),
                ("10/2/2026", "22", "नौकरी", "prices"), ("10/2/2026", "22", "চাকরি", "prices")]
        cfg = make_config()
        cfg["language"]["script_detect"] = {}
        assert languages(frame(rows, cols), cfg) == ["te", "ta", "ml", "or", "gu", "pa", "hi", "bn"]

    def test_a_configured_pattern_wins_over_the_fallback_and_the_column_over_both(self):
        cols = ("Timestamp", "Language", AGE, HOPE, WORRY)
        cfg = make_config()
        cfg["language"]["script_detect"] = {"mr": "[\\u0900-\\u097F]"}               # the config says Devanagari is Marathi
        df = frame([("10/2/2026", "", "22", "नौकरी", "prices"), ("10/2/2026", "Hindi", "23", "नौकरी", "prices")], cols)
        assert languages(df, cfg) == ["mr", "hi"]

    def test_the_fallback_takes_the_script_with_the_most_characters_and_keeps_the_default_for_latin(self):
        cols = ("Timestamp", AGE, HOPE, WORRY)
        cfg = make_config()
        cfg["language"]["script_detect"] = {}
        df = frame([("10/2/2026", "22", "ఉద్యోగం మరియు జీవితం", "ജോലി"), ("10/2/2026", "22", "jobs", "prices")], cols)
        assert languages(df, cfg) == ["te", "en"]

    def test_the_language_is_not_part_of_the_ref(self):
        a = prepare_gforms_responses(english_frame([("10/2/2026", "Hindi", "22", "jobs", "prices")]), make_config())[0][0]
        b = prepare_gforms_responses(english_frame([("10/2/2026", "Odia", "22", "jobs", "prices")]), make_config())[0][0]
        assert a["language"] != b["language"] and a["source_ref"] == b["source_ref"]

    def test_the_event_carries_the_response_language_and_no_translation(self):
        cfg = make_config()
        responses = prepare_gforms_responses(english_frame([("10/2/2026", "Telugu", "22", "jobs", "prices")]), cfg)[0]
        (event,), _ = build_gforms_events(
            responses, known_refs=set(), program_info=PROGRAM, leader_info=LEADER, tenant_code="mitra",
            source="google_forms", published_at="2026-10-20T00:00:00.000Z", config=cfg)
        assert event["data"]["language"] == "te"
        assert all(m["translatedMessage"] is None for m in event["data"]["messages"])

    def test_an_unknown_label_is_a_file_level_error_listing_the_distinct_values(self):
        df = english_frame([("10/2/2026", "Klingon", "22", "jobs", "prices"),
                            ("10/2/2026", "Hindi", "23", "jobs", "prices"),
                            ("10/2/2026", "klingon ", "24", "jobs", "prices"),
                            ("10/2/2026", "Elvish", "25", "jobs", "prices")])
        errors = check_gforms_file(df, make_config())
        assert len(errors) == 1
        assert "'Klingon'" in errors[0] and "'Elvish'" in errors[0] and "Hindi" not in errors[0]
        assert errors[0].count("Klingon") == 1 and errors[0].count("language.names") == 1
        assert "jobs" not in errors[0] and "prices" not in errors[0]

    def test_unknown_labels_are_shortened_limited_and_single_line(self):
        long_label = "x" * 200 + "\nsecond line"
        rows = [("10/2/2026", long_label, "22", "jobs", "prices")] + [
            ("10/2/2026", f"Lang{n}", "22", "jobs", "prices") for n in range(40)]
        (error,) = check_gforms_file(english_frame(rows), make_config())
        assert "x" * 31 not in error and "second line" not in error and "\n" not in error
        assert error.endswith("...") and len(error) < 700

    def test_the_language_error_comes_with_the_form_errors(self):
        df = english_frame([("10/2/2026", "Klingon", "22", "jobs", "prices")])
        df["Brand new?"] = "x"
        errors = check_gforms_file(df, make_config())
        assert any("Brand new?" in e for e in errors) and any("Klingon" in e for e in errors)

    def test_prepare_refuses_a_file_with_an_unknown_label(self):
        df = english_frame([("10/2/2026", "Klingon", "22", "jobs", "prices")])
        with pytest.raises(ValueError, match="language.names"):
            prepare_gforms_responses(df, make_config())


# ---------------------------------------------------------------------------------------------
# Config check of the language keys
# ---------------------------------------------------------------------------------------------

class TestLanguageConfigCheck:
    DF = english_frame([("10/2/2026", "Hindi", "22", "jobs", "prices")])

    def check(self, mutate):
        cfg = make_config()
        mutate(cfg["language"])
        return check_gforms_file(self.DF, cfg)

    def test_a_valid_block_passes(self):
        assert self.check(lambda lang: None) == []

    @pytest.mark.parametrize("column", ["", "   ", 5, None, ["Language"]])
    def test_column_must_be_a_non_empty_string(self, column):
        with pytest.raises(ValueError, match="language.column"):
            self.check(lambda lang: lang.update(column=column))

    def test_names_is_required_with_column(self):
        with pytest.raises(ValueError, match="language.names is required"):
            self.check(lambda lang: lang.pop("names"))

    @pytest.mark.parametrize("names", [{}, [], "hi", None])
    def test_names_must_be_a_non_empty_object(self, names):
        with pytest.raises(ValueError, match="language.names"):
            self.check(lambda lang: lang.update(names=names))

    @pytest.mark.parametrize("names", [{"": "hi"}, {"  ": "hi"}, {"Hindi": ""}, {"Hindi": 5}, {"Hindi": None},
                                       {"Hindi": "h i"}, {"Hindi": "hi/IN"}, {"Hindi": "x" * 65}])
    def test_names_must_map_non_empty_texts_to_safe_codes(self, names):
        with pytest.raises(ValueError, match="language.names"):
            self.check(lambda lang: lang.update(names=names))

    def test_two_texts_that_differ_only_in_case_must_agree(self):
        with pytest.raises(ValueError, match="differ only in case"):
            self.check(lambda lang: lang.update(names={"Hindi": "hi", "hindi": "mr"}))
        assert self.check(lambda lang: lang.update(names={"Hindi": "hi", "hindi": "hi"})) == []

    def test_the_message_never_contains_the_offending_value(self):
        with pytest.raises(ValueError) as exc:
            self.check(lambda lang: lang.update(names={"Hindi": "SECRET VALUE"}))
        assert "SECRET" not in str(exc.value)

    def test_language_must_be_an_object(self):
        cfg = make_config()
        cfg["language"] = "en"
        with pytest.raises(ValueError, match="'language' must be an object"):
            check_gforms_file(self.DF, cfg)


# ---------------------------------------------------------------------------------------------
# The danda (U+0964, U+0965) is the full stop of several scripts: it is not Devanagari evidence
# ---------------------------------------------------------------------------------------------

class TestDanda:
    ODIA = "ମୋର ସ୍କୁଲ ଭଲ ଅଟେ।"                     # Odia, ends with a danda
    BENGALI = "আমার স্কুল ভালো।"
    GUJARATI = "મારી શાળા સારી છે।"
    HINDI = "मेरा स्कूल अच्छा है।"

    @pytest.mark.parametrize("text, expected", [(ODIA, "or"), (BENGALI, "bn"), (GUJARATI, "gu"), (HINDI, "hi")])
    def test_the_dominant_script_decides_not_the_danda(self, text, expected):
        from app.api.services import feedback_gforms as g
        assert g._dominant_script_language([text]) == expected

    def test_a_latin_only_answer_with_a_danda_is_not_hindi(self):
        from app.api.services import feedback_gforms as g
        assert g._dominant_script_language(["Good school।"]) is None

    @pytest.mark.parametrize("text", [ODIA, BENGALI, GUJARATI])
    def test_the_configured_devanagari_pattern_does_not_match_a_danda_of_another_script(self, text):
        # a blank / English Language label, so the answers decide; the seed's hi pattern is [\u0900-\u097F]
        cfg = make_config()
        cfg["language"]["script_detect"] = {"hi": "[\\u0900-\\u097F]"}
        df = english_frame([("10/2/2026", "English", "22", text, text)])
        assert languages(df, cfg)[0] != "hi"

    def test_real_hindi_is_still_hindi(self):
        df = english_frame([("10/2/2026", "English", "22", self.HINDI, self.HINDI)])
        assert languages(df, make_config()) == ["hi"]
