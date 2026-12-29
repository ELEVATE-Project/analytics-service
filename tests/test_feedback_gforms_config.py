"""
Tests for the Google Forms upload config (docs/feedback-upload-plan.md, Phase 2, slice 2a):
`gforms_config_v1(persona)` of tests/seed_support.py (the seeded blocks of seed_config.sql).

Everything here is synthetic or a tracked fixture: the launch-form header rows are BUILT from the config the way a
form export prints them (question wording, a script-suffixed bilingual variant, a stray unnamed column, the e-mail
column), never read from a file outside the repository.
"""
import csv
import json
import re
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from app.api.services.feedback_gforms import match_gforms_form, normalise_header
from app.services.feedback_config_validation import config_setting_problems
from app.services.translation.config import validate_translation_config
from seed_support import (
    GFORMS_PERSONAS, PERSONAS, SESSION_TYPE_TO_PERSONA, gforms_config_v1, mitra_config_v1, seed_config_blocks,
)

FIXTURES = Path(__file__).resolve().parent / "csv_uploads"
# a Kannada script suffix as the bilingual launch forms print it after the English question
_BILINGUAL_SUFFIX = " / \u0c95\u0ca8\u0ccd\u0ca8\u0ca1"


def _questions(persona):
    for form in gforms_config_v1(persona)["forms"].values():
        yield from form["questions"]


def _header_map(persona):
    """normalised header -> question_key, across every form of the persona."""
    return {h: q["question_key"] for q in _questions(persona) for h in q["headers"]}


def _resolves(persona, header_row):
    """Mirrors the adapter's column rule: ignored by name / pattern, else the normalised header is configured."""
    cfg = gforms_config_v1(persona)
    known = _header_map(persona)
    unresolved = []
    for col in header_row:
        if col == cfg["timestamp_column"] or col in cfg["ignored_columns"]:
            continue
        if any(re.search(pattern, col) for pattern in cfg["ignored_column_patterns"]):
            continue
        if normalise_header(col) not in known:
            unresolved.append(col)
    return unresolved


def _has_latin(text):
    return re.search(r"[A-Za-z]", text) is not None


def _english_headers(question):
    """The header variants written in English (the others are the native aliases of the translated sheets)."""
    return [h for h in question["headers"] if _has_latin(h)]


def _launch_header(persona, wording=0, bilingual=False, stray_column=None, form_key=None):
    """
    A header row as the persona's launch-form export prints it: Timestamp, one column per configured question of
    ONE form (the first form unless `form_key` is given; the `wording`-th English header variant where the config
    lists several), optionally with a script-suffixed bilingual form of the question, and optionally a stray unnamed
    trailing column. Questions only, no answer.
    """
    forms = gforms_config_v1(persona)["forms"]
    form = forms[form_key] if form_key is not None else next(iter(forms.values()))   # CHANGED: one form, not all
    header = ["Timestamp"]
    for q in form["questions"]:
        variants = _english_headers(q)
        text = variants[min(wording, len(variants) - 1)]
        header.append(text + _BILINGUAL_SUFFIX if bilingual else text)
    if stray_column is not None:
        header.append(stray_column)
    return header


def _tracked_header(name):
    with (FIXTURES / name).open(encoding="utf-8-sig", newline="") as f:
        return next(csv.reader(f))


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_config_is_json_serialisable_and_round_trips(persona):
    cfg = gforms_config_v1(persona)
    assert json.loads(json.dumps(cfg)) == cfg


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_config_top_level_contract(persona):                    # CHANGED: formats, language block, process steps
    cfg = gforms_config_v1(persona)
    assert cfg["adapter"] == "wide_form"
    # keys that no code reads were removed from the seed (they looked like settings and did nothing)
    assert "layout" not in cfg and "id_strategy" not in cfg
    assert cfg["timestamp_column"] == "Timestamp"
    assert cfg["default_completion"] == "COMPLETED"
    # the V2 sheets carry a date only ("11/19/2026"): the second format reads it (the timestamp is optional for the adapter)
    assert cfg["datetime"] == {"formats": ["%m/%d/%Y %H:%M:%S", "%m/%d/%Y"], "fallback_timezone": "Asia/Kolkata"}
    # the Language column is not listed here: language.column already keeps it out of the questions
    assert cfg["ignored_columns"] == ["Email Address"]
    assert cfg["ignored_column_patterns"] == ["^Column \\d+$"]
    # script detection looks at open-question answers only: bilingual forms print choice answers in both languages
    assert cfg["language"] == {
        "default": "en", "column": "Language",
        "names": {"Hindi": "hi", "Kannada": "kn", "Marathi": "mr", "Telugu": "te", "Odia": "or", "English": "en"},
        "script_detect": {"kn": "[\\u0C80-\\u0CFF]", "hi": "[\\u0900-\\u097F]"}, "detect_kinds": ["open"],
    }
    assert [step["name"] for step in cfg["process_steps"]] == ["feedback_translation", "feedback_metadata_extraction"]
    assert cfg["forms"], "at least one form"
    for pattern in cfg["ignored_column_patterns"] + list(cfg["language"]["script_detect"].values()):
        re.compile(pattern)
    # month-first, no timezone: the sample from the export notes parses with the configured format
    assert datetime.strptime("9/26/2026 9:58:05", cfg["datetime"]["formats"][0]) == datetime(2026, 9, 26, 9, 58, 5)
    assert datetime.strptime("11/19/2026", cfg["datetime"]["formats"][1]) == datetime(2026, 11, 19)


def test_each_call_returns_an_independent_copy():
    first = gforms_config_v1("Youth")
    first["forms"].clear()
    assert gforms_config_v1("Youth")["forms"]


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_every_question_is_complete(persona):
    for form_key, form in gforms_config_v1(persona)["forms"].items():
        assert isinstance(form_key, str) and form_key
        assert isinstance(form["name"], str) and form["name"]
        assert form["questions"]
        for q in form["questions"]:
            assert set(q) == {"headers", "question_key", "text", "kind"}
            assert isinstance(q["headers"], list) and q["headers"]
            assert all(isinstance(h, str) and h for h in q["headers"])
            assert isinstance(q["question_key"], str) and q["question_key"]
            assert re.fullmatch(r"[A-Z][A-Z0-9_]*", q["question_key"]), q["question_key"]
            assert isinstance(q["text"], str) and q["text"]
            assert q["kind"] in ("metadata", "open")


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_headers_are_already_normalised(persona):
    for q in _questions(persona):
        for h in q["headers"]:
            assert normalise_header(h) == h, h
        assert normalise_header(q["text"]) == q["text"]


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_no_header_maps_to_two_question_keys_within_a_form(persona):
    for form_key, form in gforms_config_v1(persona)["forms"].items():
        seen = {}
        for q in form["questions"]:
            for h in q["headers"]:
                assert seen.setdefault(h, q["question_key"]) == q["question_key"], (form_key, h)
        # and no header is listed twice for the same key either: one column, one question
        flat = [h for q in form["questions"] for h in q["headers"]]
        assert len(flat) == len(set(flat)), form_key


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_each_form_has_metadata_and_open_questions(persona):
    for form in gforms_config_v1(persona)["forms"].values():
        kinds = {q["kind"] for q in form["questions"]}
        assert kinds == {"metadata", "open"}


def test_each_persona_has_the_expected_forms():               # CHANGED: the V2 forms and the Educator form
    assert {p: list(gforms_config_v1(p)["forms"]) for p in GFORMS_PERSONAS} == {
        "Youth": ["youth_launch", "youth_v2"],
        "Parent": ["parents_english_launch", "parent_v2"],
        "General Public": ["general_public_english_launch", "general_public_v2"],
        "Educator": ["educator_v2"],
    }
    assert {f: len(form["questions"]) for p in GFORMS_PERSONAS for f, form in gforms_config_v1(p)["forms"].items()} == {
        "youth_launch": 18, "youth_v2": 23, "parents_english_launch": 15, "parent_v2": 15,
        "general_public_english_launch": 11, "general_public_v2": 10, "educator_v2": 11,
    }


def test_demographic_questions_are_metadata():
    for persona in GFORMS_PERSONAS:
        for q in _questions(persona):
            if q["question_key"] in ("AGE_IDENTIFICATION", "GENDER_IDENTIFICATION",
                                     "STATE_IDENTIFICATION", "DISTRICT_IDENTIFICATION"):
                assert q["kind"] == "metadata", (persona, q["question_key"])


def test_persona_first_question_matches_the_mitra_catalog():
    # the Mitra config's synthesised first question must exist in the Google Forms form of the same persona,
    # with the same canonical key (one key = one question across sources)
    for persona, p in ((n, PERSONAS[n]) for n in GFORMS_PERSONAS):
        assert p["first_question_key"] in {q["question_key"] for q in _questions(persona)}


def test_youth_form_has_both_header_wordings():
    form = gforms_config_v1("Youth")["forms"]["youth_launch"]
    (chance,) = [q for q in form["questions"] if q["headers"][0].startswith("For the things you just mentioned")]
    # CHANGED: the two English wordings come first; native aliases of the Kannada sheet may follow
    assert chance["question_key"] == "CHANCE_TO_LEARN_NOW"
    assert chance["headers"][:2] == [
        "For the things you just mentioned, are you getting the chance to learn them right now?",
        "Out of the things you just mentioned, are you getting the chance to learn them right now?",
    ]


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
@pytest.mark.parametrize("bilingual", [False, True])
def test_launch_form_headers_resolve_for_the_matching_persona(persona, bilingual):
    header = _launch_header(persona, bilingual=bilingual)
    assert header[0] == "Timestamp"
    assert _resolves(persona, header) == []


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_launch_form_headers_do_not_resolve_for_other_personas(persona):
    header = _launch_header(persona)
    for other in [p for p in GFORMS_PERSONAS if p != persona]:
        assert _resolves(other, header) != [], other


def test_a_form_that_lists_two_wordings_of_a_question_resolves_both_to_one_key():   # CHANGED: English variants only
    # derived from the config: every question with more than one English header variant (the launch form was reworded once)
    for persona in GFORMS_PERSONAS:
        known = _header_map(persona)
        for q in _questions(persona):
            for variant in q["headers"]:
                assert known[normalise_header(variant)] == q["question_key"]
        reworded = [q for q in _questions(persona) if len(_english_headers(q)) > 1]
        if len(reworded) > 0:
            first, second = _launch_header(persona, wording=0), _launch_header(persona, wording=1)
            assert first != second
            assert _resolves(persona, first) == [] and _resolves(persona, second) == []
            assert [known[normalise_header(c)] for c in first[1:]] == [known[normalise_header(c)] for c in second[1:]]


def test_the_tracked_launch_form_fixtures_resolve_for_their_persona_or_name_the_missing_columns():
    # headers of the tracked fixtures that the tests of the adapter use: a column that is not configured is REPORTED
    # (listed by its raw name), never silently dropped, and the configured ones resolve
    for name, persona in (("feedback_gforms_general.csv", "General Public"), ("feedback_gforms_kannada.csv", "Youth")):
        header = _tracked_header(name)
        unresolved = _resolves(persona, header)
        assert all(col in header for col in unresolved)
        assert len(unresolved) < len(header) - 1                       # most of the columns are configured questions


def test_a_stray_unnamed_column_and_email_address_are_ignored_not_unmapped():
    for persona in GFORMS_PERSONAS:
        header = _launch_header(persona, stray_column="Column 16")
        assert _resolves(persona, header) == []
        assert _resolves(persona, header + ["Email Address"]) == []
        # a genuinely unknown column is still reported
        assert _resolves(persona, header + ["Favourite colour"]) == ["Favourite colour"]


# ---------------------------------------------------------------------------------------------
# session_type and questionnaire_version
# ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_config_carries_the_personas_session_type(persona):
    cfg = gforms_config_v1(persona)
    assert cfg["session_type"] == PERSONAS[persona]["session_type"]
    assert SESSION_TYPE_TO_PERSONA[cfg["session_type"]] == persona


def test_session_types_of_the_four_google_form_personas():     # CHANGED: Educator has a Google Forms config now
    assert {p: gforms_config_v1(p)["session_type"] for p in GFORMS_PERSONAS} == {
        "Youth": "Youth_Voice", "Parent": "Parent_Voice", "General Public": "General_Public_Voice",
        "Educator": "Educator_Voice",
    }


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_every_form_has_a_questionnaire_version(persona):       # CHANGED: V1 launch forms, V2 forms
    for form_key, form in gforms_config_v1(persona)["forms"].items():
        assert form["questionnaire_version"] == ("V2" if form_key.endswith("_v2") else "V1"), form_key
        assert isinstance(form["questionnaire_version"], str) and form["questionnaire_version"].strip()


def test_launch_form_versions_are_known_mitra_version_keys():   # CHANGED: only the V1 launch forms are checked
    # a launch form's version label uses the same vocabulary as the persona's Mitra questionnaire_versions. The Mitra
    # seed lists only the baseline V1 (a later Mitra version is the rank of its bot id, recorded in the database), so
    # the V2 forms are checked for the label only
    for persona in GFORMS_PERSONAS:
        mitra_keys = {v["key"] for v in mitra_config_v1(persona)["questionnaire_versions"]}
        for form_key, form in gforms_config_v1(persona)["forms"].items():
            if form_key.endswith("_v2"):
                assert form["questionnaire_version"] == "V2"
            else:
                assert form["questionnaire_version"] in mitra_keys


def test_educator_has_a_google_form_definition_with_only_the_v2_form():    # CHANGED: it had none before
    assert "Educator" in PERSONAS and "Educator" in GFORMS_PERSONAS
    assert PERSONAS["Educator"]["gforms_config_id"] is not None
    assert list(gforms_config_v1("Educator")["forms"]) == ["educator_v2"]


def test_unknown_persona_raises_key_error():
    with pytest.raises(KeyError):
        gforms_config_v1("Nobody")


def test_google_form_personas_have_a_config_id_and_the_others_do_not():
    for name, persona in PERSONAS.items():
        assert (persona["gforms_config_id"] is not None) == (name in GFORMS_PERSONAS), name


# ---------------------------------------------------------------------------------------------
# the seeded Google Forms configs as a whole: JSON, real validators, forms, aliases, translation block
# ---------------------------------------------------------------------------------------------

def _gforms_blocks():
    return [b for b in seed_config_blocks() if b["config_type"] == "feedback_upload" and b["config_source"] == "google_forms"]


def _form_question_keys(cfg):
    return {q["question_key"] for form in cfg["forms"].values() for q in form["questions"]}


def _frame(header_row):
    return pd.DataFrame([[""] * len(header_row)], columns=header_row)


def test_there_is_one_google_forms_block_per_persona():
    blocks = _gforms_blocks()
    assert sorted(b["session_type"] for b in blocks) == sorted(p["session_type"] for p in PERSONAS.values())
    assert len({b["id"] for b in blocks}) == len(blocks)


def test_every_seed_config_block_is_json_that_round_trips():
    for block in seed_config_blocks():
        assert isinstance(block["config"], dict), block["name"]
        assert json.loads(json.dumps(block["config"])) == block["config"], block["name"]


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_the_real_validators_accept_the_seeded_config(persona):
    # WAITS for the step engineer's validate_ingestion_schema_config relaxation of data.submissionDate (the form
    # configs no longer require it: the timestamp is optional)
    cfg = gforms_config_v1(persona)
    assert config_setting_problems(cfg) == {}
    validate_translation_config(cfg["translation"])
    create = cfg["ingestion_schema"]["create"]
    assert "data.submissionDate" not in create["required"] and "data.submissionDate" in create["optional"]


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_every_question_has_a_non_empty_key_text_and_kind_and_no_duplicate_header_after_normalisation(persona):
    for form_key, form in gforms_config_v1(persona)["forms"].items():
        normalised = [normalise_header(h) for q in form["questions"] for h in q["headers"]]
        assert all(normalised), form_key                              # a header never normalises to ""
        assert len(normalised) == len(set(normalised)), form_key
        for q in form["questions"]:
            assert q["question_key"].strip() and q["kind"] in ("metadata", "open"), (form_key, q["headers"])
            assert q["text"].strip()


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_every_form_has_a_state_and_a_district_question(persona):
    for form_key, form in gforms_config_v1(persona)["forms"].items():
        keys = {q["question_key"] for q in form["questions"]}
        assert {"STATE_IDENTIFICATION", "DISTRICT_IDENTIFICATION"} <= keys, form_key


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_the_language_and_timestamp_columns_are_not_questions(persona):
    cfg = gforms_config_v1(persona)
    language_column = normalise_header(cfg["language"]["column"])
    assert language_column not in {normalise_header(c) for c in cfg["ignored_columns"]}
    assert language_column not in _header_map(persona)
    assert normalise_header(cfg["timestamp_column"]) not in _header_map(persona)
    names = cfg["language"]["names"]
    assert len({n.casefold() for n in names}) == len(names)
    for pattern in cfg["language"]["script_detect"].values():
        re.compile(pattern)
    assert re.search(cfg["language"]["script_detect"]["hi"], "\u0939\u093f\u0928\u094d\u0926\u0940")
    assert re.search(cfg["language"]["script_detect"]["kn"], "\u0c95\u0ca8\u0ccd\u0ca8\u0ca1")


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_each_form_header_row_with_timestamp_and_language_matches_its_own_form(persona):
    # synthetic header rows (questions only): the real matcher picks the form they were built from
    cfg = gforms_config_v1(persona)
    for form_key, form in cfg["forms"].items():
        row = ["Timestamp", "Language"] + _launch_header(persona, form_key=form_key)[1:]
        assert match_gforms_form(_frame(row), cfg) == (form_key, []), form_key
        # a sheet without the Timestamp column and without the Language column (the V1 shape) matches as well
        assert match_gforms_form(_frame(row[2:]), cfg) == (form_key, []), form_key


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_a_native_header_alias_resolves_to_its_question(persona):
    cfg = gforms_config_v1(persona)
    for form_key, form in cfg["forms"].items():
        aliased = [q for q in form["questions"] if len(q["headers"]) > len(_english_headers(q))]
        for q in aliased:
            for alias in set(q["headers"]) - set(_english_headers(q)):
                assert not _has_latin(alias), alias
                assert normalise_header(alias) == alias
        # one native sheet: the alias of each question (where it has one), the English header elsewhere
        if aliased:
            row = [q["headers"][-1] for q in form["questions"]]
            assert match_gforms_form(_frame(row), cfg) == (form_key, [])


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_translation_block_references_only_question_keys_of_the_config(persona):
    cfg = gforms_config_v1(persona)
    block = cfg["translation"]
    assert block["service"] == "taas" and block["romanized_weak"] == "convert_checked"
    assert isinstance(block["max_attempts"], int) and block["max_attempts"] >= 1
    # CHANGED: pinned to 3 (was 5): the manual / sweep retry stops at retry_attempt 5, a bigger value would leave a
    # translation_failed submission that cannot be retried by hand
    assert block["max_attempts"] == 3
    assert block["location"] == {"STATE_IDENTIFICATION": "translate", "DISTRICT_IDENTIFICATION": "transliterate"}
    assert set(block["location"]) <= _form_question_keys(cfg)
    assert [s["name"] for s in cfg["process_steps"]] == ["feedback_translation", "feedback_metadata_extraction"]


@pytest.mark.parametrize("persona", list(GFORMS_PERSONAS))
def test_option_dictionary_is_short_categorical_labels_in_known_languages(persona):
    cfg = gforms_config_v1(persona)
    languages = set(cfg["language"]["names"].values())
    dictionary = cfg["translation"]["option_dictionary"]
    assert dictionary and set(dictionary) <= languages - {"en"}
    for lang, labels in dictionary.items():
        assert labels, lang
        for native, english in labels.items():
            assert native == native.strip() and "  " not in native and len(native) <= 40, native
            assert english.strip() == english and english and english != native
            assert not english[0].islower() and not english.endswith("."), english
            assert not _has_latin(native.replace("\u20b9", "")) or re.fullmatch(r"[^A-Za-z]*", native) is not None


def test_option_dictionary_is_the_same_label_to_the_same_english_across_personas():
    # one native label never means two English texts in two personas (a label is a label)
    seen = {}
    for persona in GFORMS_PERSONAS:
        for lang, labels in gforms_config_v1(persona)["translation"]["option_dictionary"].items():
            for native, english in labels.items():
                assert seen.setdefault((lang, native), english) == english, (persona, lang, native)
