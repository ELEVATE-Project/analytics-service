"""
Pure tests (no database, no network, fake answers) of the category update:

  * the engine's per-field `not_answered_label`: a skipped question of such a field is stored with that label (one
    Not specified value) instead of 'Not answered', an answer that cannot be mapped falls back to it when the field has
    no Others, and the config parser accepts it only as one of the field's own categories;
  * the category-update versions of the four extraction configs in seed_config.sql (the latest version of each config, the
    version 1 blocks are untouched): their category lists, one-value current_activity_status, the education_level /
    course_details chain, and that every updated field folds Prefer not to say / Invalid response / Not sure / Unclear /
    Not answered into Not specified.
SYNTHETIC data only.
"""
import json
import re

import pytest

from app.services import feedback_extraction as fx
from seed_support import SEED_CONFIG_FILE, extraction_config_id, extraction_config_v1

NS = "Not specified"
OLD_NO_ANSWER_CATEGORIES = {"Prefer not to say", "Invalid response", "Not sure", "Unclear", "Unmapped", "Other relative"}


# ------------------------------------------------------------------------------------------------ engine

def _raw(*fields):
    return {"schema_version": 1, "persona": "Youth", "session_type": "Youth_Voice", "prompt_name": "Test Prompt",
            "fields": list(fields)}


def _cat(name, categories, **extra):
    return {"name": name, "kind": "category", "description": f"The {name}.", "categories": categories, **extra}


def _answer(config, **values):
    """A model answer for `config`: keyword args give (value, raw) of a field; every other field is null."""
    fields = {n: {"value": values.get(n, (None, None))[0], "raw": values.get(n, (None, None))[1]} for n in config.field_names()}
    return json.dumps({"fields": fields, "pii": {"detected": False, "types": []}})


def _values(result):
    return {f.field_name: (f.value, f.status) for f in result.fields}


RELATIONSHIP = _cat("relationship", ["Mother", "Father", "Guardian", NS], not_answered_label=NS)
SCHOOL = _cat("school", ["Government", "Private", "Others", NS], not_answered_label=NS)
GENDER = _cat("gender", ["Male", "Female", "Prefer not to say", "Invalid response"])


def test_a_skipped_question_is_stored_with_the_fields_not_answered_label_and_the_others_keep_not_answered():
    config = fx.parse_extraction_config(_raw(RELATIONSHIP, SCHOOL, GENDER))
    result = fx.parse_model_response(_answer(config), config, require_pii=False)
    assert _values(result) == {"relationship": (NS, "not_provided"), "school": (NS, "not_provided"),
                               "gender": ("Not answered", "not_provided")}
    assert {f.field_name: f.value_list for f in result.fields}["relationship"] == (NS,)


def test_not_specified_given_by_the_model_is_an_ordinary_category():
    config = fx.parse_extraction_config(_raw(RELATIONSHIP, SCHOOL, GENDER))
    result = fx.parse_model_response(_answer(config, relationship=(NS, "prefer not to say")), config, require_pii=False)
    field = {f.field_name: f for f in result.fields}["relationship"]
    assert (field.value, field.status, field.raw_value) == (NS, "extracted", "prefer not to say")


def test_an_unmappable_answer_falls_back_to_others_when_listed_else_to_the_not_answered_label():
    config = fx.parse_extraction_config(_raw(RELATIONSHIP, SCHOOL, GENDER))
    result = fx.parse_model_response(
        _answer(config, relationship=("Cousin", "my cousin"), school=("Trust school", "trust"), gender=("Robot", "robot")),
        config, require_pii=False)
    values = _values(result)
    assert values["relationship"] == (NS, "unmapped")             # no Others: the field's Not specified, not Invalid response
    assert values["school"] == ("Others", "unmapped")              # Others wins when the field lists it
    assert values["gender"] == ("Invalid response", "unmapped")    # a field without the label is unchanged


def test_an_oversized_session_uses_the_fields_own_label():
    config = fx.parse_extraction_config(_raw(RELATIONSHIP, GENDER))
    result = fx.oversized_result(config)
    assert _values(result) == {"relationship": (NS, "unmapped"), "gender": ("Not answered", "unmapped")}


@pytest.mark.parametrize("field, match", [
    (_cat("relationship", ["Mother", "Father"], not_answered_label=NS), "must be one of the field's categories"),
    (_cat("relationship", ["Mother", NS], not_answered_label=5), "must be one of the field's categories"),
    (_cat("relationship", ["Mother", NS], not_answered_label="not specified"), "must be one of the field's categories"),
    ({"name": "district", "kind": "free_text", "description": "The district.", "not_answered_label": NS},
     "only a category field has a not_answered_label"),
])
def test_the_parser_refuses_a_bad_not_answered_label(field, match):
    with pytest.raises(fx.ExtractionConfigError, match=match):
        fx.parse_extraction_config(_raw(field))


def test_a_one_value_status_with_studying_and_working_chains_into_level_and_course():
    status = _cat("status", ["Studying", "Working", "Studying and working", NS], not_answered_label=NS)
    level = _cat("level", ["Grade 6 to 10", "Undergraduate studies", NS], not_answered_label=NS,
                 applies_when={"field": "status", "in": ["Studying", "Studying and working"]})
    course = _cat("course", ["Engineering & Technology", "Others", NS], not_answered_label=NS,
                  applies_when={"field": "level", "in": ["Undergraduate studies"]})
    config = fx.parse_extraction_config(_raw(status, level, course))

    def run(**values):
        asked = fx.parse_model_response(_answer(config, **values), config, require_pii=False)
        return {f.field_name: f.value for f in fx.complete_result(config, None, asked).fields}

    assert run(status=("Studying and working", "b.tech and a part-time job"), level=("Undergraduate studies", "b.tech"),
               course=("Engineering & Technology", "b.tech")) == {
        "status": "Studying and working", "level": "Undergraduate studies", "course": "Engineering & Technology"}
    assert run(status=("Working", "a job"), level=("Undergraduate studies", "x"), course=("Others", "x")) == {
        "status": "Working", "level": "N/A", "course": "N/A"}
    assert run(status=("Studying", "class 8"), level=("Grade 6 to 10", "class 8")) == {
        "status": "Studying", "level": "Grade 6 to 10", "course": "N/A"}
    assert run(status=("Studying", "college")) == {"status": "Studying", "level": NS, "course": "N/A"}


# ------------------------------------------------------------------------------------------------ seeded category-update versions

def _updated_config(session_type):
    """The JSON of the category-update config_version block of an extraction config in seed_config.sql."""
    sql = SEED_CONFIG_FILE.read_text(encoding="utf-8")
    cid = extraction_config_id(session_type)
    blocks = re.findall(r"SELECT '" + re.escape(cid) + r"'::uuid, (\d+), TRUE, \$cfg\$\n(.*?)\n\$cfg\$::jsonb, 'seed', '([^']*)'",
                        sql, re.DOTALL)              # lazy: each match ends at its own closing $cfg$
    found = [b for b in blocks if b[2].startswith("Category update: ")]
    assert len(found) == 1, session_type
    version, raw, _note = found[0]
    return int(version), json.loads(raw)


def _fields(raw):
    return {f["name"]: f for f in raw["fields"]}


UPDATED = {"Youth_Voice": (2, ["current_activity_status", "education_level", "course_details"]),
        "Parent_Voice": (3, ["respondent_relationship", "school_type"]),
        "General_Public_Voice": (2, ["occupation"]),
        "Educator_Voice": (2, ["institution_type"])}
PERSONA_OF = {"Youth_Voice": "Youth", "Parent_Voice": "Parent", "General_Public_Voice": "General Public",
              "Educator_Voice": "Educator"}


@pytest.mark.parametrize("session_type", sorted(UPDATED))
def test_each_updated_version_parses_and_changes_only_its_listed_fields(session_type):
    version, raw = _updated_config(session_type)
    expected_version, changed = UPDATED[session_type]
    assert version == expected_version
    fx.parse_extraction_config(raw)
    v1 = extraction_config_v1(PERSONA_OF[session_type])
    assert [f["name"] for f in raw["fields"]] == [f["name"] for f in v1["fields"]]       # the same DOTS columns
    for name in changed:
        field = _fields(raw)[name]
        assert field["not_answered_label"] == NS and field["categories"][-1] == NS
        assert not OLD_NO_ANSWER_CATEGORIES & set(field["categories"]), name
        assert set(field["guidance"]) <= set(field["categories"])


def test_youth_current_activity_status_is_one_value_with_studying_and_working():
    field = _fields(_updated_config("Youth_Voice")[1])["current_activity_status"]
    assert "multi" not in field
    assert field["categories"] == ["Studying", "Working", "Self-employed", "Looking for work/unemployed",
                                   "Neither studying nor working", "Studying and working", "Others", NS]


def test_youth_education_level_and_course_details_follow_the_doc():
    fields = _fields(_updated_config("Youth_Voice")[1])
    level, course = fields["education_level"], fields["course_details"]
    assert level["categories"] == ["Grade 6 to 10", "Grade 11 to 12", "Skill programs", "Undergraduate studies",
                                   "Postgraduate studies", "Others", NS]
    assert level["applies_when"] == {"field": "current_activity_status", "in": ["Studying", "Studying and working"],
                                     "if_answered_in": ["Neither studying nor working"]}   # a named dropout keeps a level
    assert course["applies_when"] == {"field": "education_level",
                                      "in": ["Grade 11 to 12", "Skill programs", "Undergraduate studies", "Postgraduate studies"]}
    for category in ("Arts/humanities", "Skill programs", "Healthcare", "Engineering & Technology",
                     "Commerce, Business & Management", "Hospitality & Aviation"):
        assert category in course["categories"], category
    assert "Health" not in course["categories"] and "Arts (BA or MA)" not in course["categories"]


def test_parent_general_public_and_educator_lists_follow_the_doc():
    parent = _fields(_updated_config("Parent_Voice")[1])
    assert parent["respondent_relationship"]["categories"] == ["Mother", "Father", "Guardian", NS]
    assert parent["school_type"]["categories"] == ["Government", "Private", "Government-aided", "Others", NS]
    assert _fields(_updated_config("General_Public_Voice")[1])["occupation"]["categories"] == [
        "Working", "Self-employed", "Homemaker", "Not currently working", NS]
    assert _fields(_updated_config("Educator_Voice")[1])["institution_type"]["categories"] == [
        "Government", "Private", "Government-aided", "Others", NS]


# ------------------------------------------------------------------------------------------------ dropout and multi school type

def _dropout_config():
    status = _cat("status", ["Studying", "Working", "Neither studying nor working", "Studying and working", NS],
                  not_answered_label=NS)
    level = _cat("level", ["Grade 6 to 10", "Grade 11 to 12", "Undergraduate studies", NS], not_answered_label=NS,
                 applies_when={"field": "status", "in": ["Studying", "Studying and working"],
                               "if_answered_in": ["Neither studying nor working"]})
    return fx.parse_extraction_config(_raw(status, level))


def _complete(config, **values):
    asked = fx.parse_model_response(_answer(config, **values), config, require_pii=False)
    return {f.field_name: (f.value, f.status) for f in fx.complete_result(config, None, asked).fields}


def test_a_bare_dropout_is_neither_studying_nor_working_and_the_education_level_is_na():
    result = _complete(_dropout_config(), status=("Neither studying nor working", "I dropped out"))
    assert result == {"status": ("Neither studying nor working", "extracted"), "level": ("N/A", "not_applicable")}


def test_a_ba_dropout_keeps_the_last_completed_level():
    result = _complete(_dropout_config(), status=("Neither studying nor working", "BA dropout"),
                       level=("Grade 11 to 12", "BA dropout"))
    assert result == {"status": ("Neither studying nor working", "extracted"), "level": ("Grade 11 to 12", "extracted")}


def test_if_answered_in_leaves_the_in_values_unchanged():
    config = _dropout_config()
    assert _complete(config, status=("Studying", "college")) == {
        "status": ("Studying", "extracted"), "level": (NS, "not_provided")}           # a student who skipped it: Not specified
    assert _complete(config, status=("Working", "a job"), level=("Grade 11 to 12", "x"))["level"] == ("N/A", "not_applicable")


@pytest.mark.parametrize("applies_when, match", [
    ({"field": "status", "in": ["Studying"], "if_answered_in": []}, "if_answered_in"),
    ({"field": "status", "in": ["Studying"], "if_answered_in": ["Retired"]}, "if_answered_in"),
    ({"field": "status", "in": ["Studying"], "if_answered_in": ["Studying"]}, "if_answered_in"),
    ({"field": "status", "in": ["Studying"], "if_answered_in": "Working"}, "if_answered_in"),
    ({"field": "status", "in": ["Studying"], "also": ["Working"]}, "applies_when must be"),
])
def test_the_parser_refuses_a_bad_if_answered_in(applies_when, match):
    status = _cat("status", ["Studying", "Working"])
    with pytest.raises(fx.ExtractionConfigError, match=match):
        fx.parse_extraction_config(_raw(status, _cat("level", ["School"], applies_when=applies_when)))


def test_parent_school_type_takes_every_type_and_not_specified_stands_alone():
    school = _cat("school", ["Government", "Private", "Government-aided", "Others", NS], not_answered_label=NS, multi=True)
    config = fx.parse_extraction_config(_raw(school))
    two = _complete(config, school=(["Private", "Government"], "one in a private school, one in a government school"))
    assert two == {"school": ("Government, Private", "extracted")}
    mixed = _complete(config, school=(["Government", NS], "government, the other I do not know"))
    assert mixed == {"school": ("Government", "extracted")}
    assert _complete(config) == {"school": (NS, "not_provided")}


def test_the_seeded_dropout_rule_and_multi_school_type():
    youth = _fields(_updated_config("Youth_Voice")[1])
    assert youth["education_level"]["applies_when"] == {
        "field": "current_activity_status", "in": ["Studying", "Studying and working"],
        "if_answered_in": ["Neither studying nor working"]}
    assert "multi" not in youth["education_level"] and "multi" not in youth["current_activity_status"]
    parent = _fields(_updated_config("Parent_Voice")[1])
    assert parent["school_type"]["multi"] is True and "multi" not in parent["respondent_relationship"]
    assert "board" in parent["school_type"]["guidance"]["Others"]
    assert "multi" not in _fields(_updated_config("Educator_Voice")[1])["institution_type"]
