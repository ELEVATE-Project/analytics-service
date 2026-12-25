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


UPDATED = {"Youth_Voice": (2, ["current_activity_status", "education_level", "course_details", "institution_type"]),
        "Parent_Voice": (3, ["respondent_relationship", "school_type", "parent_education_level"]),
        "General_Public_Voice": (2, ["occupation"]),
        "Educator_Voice": (2, ["institution_type"])}
DROPPED = {"Parent_Voice": {"child_grade"}}      # product removed the Children by Class/Grade metric
PERSONA_OF = {"Youth_Voice": "Youth", "Parent_Voice": "Parent", "General_Public_Voice": "General Public",
              "Educator_Voice": "Educator"}


@pytest.mark.parametrize("session_type", sorted(UPDATED))
def test_each_updated_version_parses_and_changes_only_its_listed_fields(session_type):
    version, raw = _updated_config(session_type)
    expected_version, changed = UPDATED[session_type]
    assert version == expected_version
    fx.parse_extraction_config(raw)
    v1 = extraction_config_v1(PERSONA_OF[session_type])
    kept = [f["name"] for f in v1["fields"] if f["name"] not in DROPPED.get(session_type, set())]
    assert [f["name"] for f in raw["fields"]] == kept                                     # the same DOTS columns, minus dropped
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
    occupation = _fields(_updated_config("General_Public_Voice")[1])["occupation"]
    assert occupation["categories"] == ["Working", "Self-employed", "Homemaker", "Not currently working", NS]
    assert occupation["not_answered_label"] == NS and occupation["not_applicable_label"] == NS
    assert "multi" not in occupation
    educator = _fields(_updated_config("Educator_Voice")[1])["institution_type"]
    assert educator["categories"] == ["Government", "Private", "Government-aided", "Others", NS]
    assert educator["not_answered_label"] == NS and educator["not_applicable_label"] == NS
    assert "a board" in educator["description"] and "a board" in educator["guidance"]["Others"]
    assert "a government college is Government" in educator["description"] and "multi" not in educator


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


def test_neither_studying_nor_working_with_nothing_about_education_gives_na():
    result = _complete(_dropout_config(), status=("Neither studying nor working", "I look after my family"))
    assert result == {"status": ("Neither studying nor working", "extracted"), "level": ("N/A", "not_applicable")}


def test_a_bare_dropout_keeps_the_not_specified_education_level():
    # product: "I dropped out" without the course or class is Not specified (the prompt returns it), not N/A
    result = _complete(_dropout_config(), status=("Neither studying nor working", "I dropped out"),
                       level=(NS, "I dropped out"))
    assert result == {"status": ("Neither studying nor working", "extracted"), "level": (NS, "extracted")}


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


# ------------------------------------------------------------------------------------------------ PR #54 review fixes

STATUS = _cat("status", ["Studying", "Working", "Self-employed", "Studying and working", "Others", NS],
              not_answered_label=NS,
              combines={"Studying and working": [["Studying", "Working"], ["Studying", "Self-employed"]]})


def _one(config, name, value, raw="words"):
    result = fx.parse_model_response(_answer(config, **{name: (value, raw)}), config, require_pii=False)
    field = {f.field_name: f for f in result.fields}[name]
    return field.value, field.status, field.value_list


def test_a_list_for_a_one_value_field_that_is_a_combination_is_the_combined_category():
    config = fx.parse_extraction_config(_raw(STATUS))
    assert _one(config, "status", ["Studying", "Working"]) == ("Studying and working", "extracted", ("Studying and working",))
    assert _one(config, "status", ["self-employed", "studying"]) == ("Studying and working", "extracted", ("Studying and working",))


def test_a_list_of_one_category_for_a_one_value_field_is_that_category():
    config = fx.parse_extraction_config(_raw(STATUS))
    assert _one(config, "status", ["Working"]) == ("Working", "extracted", ("Working",))
    assert _one(config, "status", ["Working", NS]) == ("Working", "extracted", ("Working",))    # Not specified gives way
    assert _one(config, "status", ["skip"], raw=None)[1] == "not_provided"


def test_any_other_list_for_a_one_value_field_is_unmapped_and_does_not_fail_the_session():
    config = fx.parse_extraction_config(_raw(STATUS))
    result = fx.parse_model_response(_answer(config, status=(["Working", "Self-employed"], "a job and a shop")), config,
                                     require_pii=False)
    field = result.fields[0]
    assert (field.value, field.status, field.raw_value) == ("Others", "unmapped", "a job and a shop")
    no_others = fx.parse_extraction_config(_raw(RELATIONSHIP))
    assert _one(no_others, "relationship", ["Mother", "Father"], raw="both of us") == (NS, "unmapped", (NS,))


@pytest.mark.parametrize("combines, match", [
    ({"Retired": [["Studying", "Working"]]}, "not a category"),
    ({"Studying and working": [["Studying"]]}, "at least two"),
    ({"Studying and working": [["Studying", "Studying and working"]]}, "at least two"),
    ({"Studying and working": [["Studying", "Working"], ["Working", "Studying"]]}, "same combination"),
    ({"Studying and working": "Studying + Working"}, "non-empty list"),
])
def test_the_parser_refuses_a_bad_combines(combines, match):
    field = _cat("status", ["Studying", "Working", "Studying and working"], combines=combines)
    with pytest.raises(fx.ExtractionConfigError, match=match):
        fx.parse_extraction_config(_raw(field))


def test_combines_is_only_for_a_one_value_category_field():
    field = _cat("status", ["Studying", "Working", "Studying and working"], multi=True,
                 combines={"Studying and working": [["Studying", "Working"]]})
    with pytest.raises(fx.ExtractionConfigError, match="single-value"):
        fx.parse_extraction_config(_raw(field))


def _course_config():
    level = _cat("level", ["Grade 11 to 12", "Skill programs", "Undergraduate studies", NS], not_answered_label=NS)
    course = _cat("course", ["Science", "Healthcare", "Engineering & Technology", "Others", NS], not_answered_label=NS,
                  applies_when={"field": "level", "in": ["Grade 11 to 12", "Skill programs", "Undergraduate studies"]},
                  allowed_by={"field": "level", "values": {
                      "Grade 11 to 12": ["Science", "Others", NS],
                      "Skill programs": ["Healthcare", "Others", NS],
                      "Undergraduate studies": ["Engineering & Technology", "Others", NS]}})
    return fx.parse_extraction_config(_raw(level, course))


def test_a_course_of_another_level_is_unmapped_with_the_models_answer_kept():
    config = _course_config()
    asked = fx.parse_model_response(_answer(config, level=("Skill programs", "ITI"),
                                            course=("Engineering & Technology", "electrician course")), config,
                                    require_pii=False)
    course = {f.field_name: f for f in fx.complete_result(config, None, asked).fields}["course"]
    assert (course.value, course.status, course.raw_value) == ("Others", "unmapped", "electrician course")
    assert "level" in course.justification and "electrician" not in course.justification
    assert _complete(config, level=("Grade 11 to 12", "class 12"), course=("Healthcare", "nursing"))["course"] == (
        "Others", "unmapped")


def test_a_course_of_its_own_level_and_not_specified_are_kept():
    config = _course_config()
    assert _complete(config, level=("Undergraduate studies", "b.tech"), course=("Engineering & Technology", "b.tech")) == {
        "level": ("Undergraduate studies", "extracted"), "course": ("Engineering & Technology", "extracted")}
    assert _complete(config, level=("Skill programs", "ITI"), course=("Healthcare", "nursing aide"))["course"] == (
        "Healthcare", "extracted")
    assert _complete(config, level=("Skill programs", "ITI"))["course"] == (NS, "not_provided")
    assert _complete(config, level=("Grade 11 to 12", "class 11"), course=(NS, "won't say"))["course"] == (NS, "extracted")


@pytest.mark.parametrize("allowed_by, match", [
    ({"field": "course", "values": {"Science": ["Science"]}}, "BEFORE"),
    ({"field": "level", "values": {"PhD": ["Science"]}}, "not a category"),
    ({"field": "level", "values": {"Grade 11 to 12": ["Biology"]}}, "distinct categories"),
    ({"field": "level", "values": {"Grade 11 to 12": []}}, "distinct categories"),
    ({"field": "level"}, "allowed_by must be"),
])
def test_the_parser_refuses_a_bad_allowed_by(allowed_by, match):
    level = _cat("level", ["Grade 11 to 12", NS])
    with pytest.raises(fx.ExtractionConfigError, match=match):
        fx.parse_extraction_config(_raw(level, _cat("course", ["Science", NS], allowed_by=allowed_by)))


def test_the_prompt_shows_the_values_of_each_level_and_the_combinations():
    status = fx.parse_extraction_config(_raw(STATUS))
    rendered = fx._render_fields(status)
    assert "One value, never a list: Studying + Working is Studying and working; Studying + Self-employed is " \
           "Studying and working" in rendered
    rendered = fx._render_fields(_course_config())
    assert "Allowed values for each level: Grade 11 to 12: Science; Others; Not specified | Skill programs:" in rendered


# ------------------------------------------------------------------------------------------------ the seeded fixes

def _youth():
    return fx.parse_extraction_config(_updated_config("Youth_Voice")[1])


def test_seeded_youth_activity_list_studying_and_working_is_one_value():
    config = _youth()
    assert _one(config, "current_activity_status", ["Studying", "Working"]) == (
        "Studying and working", "extracted", ("Studying and working",))
    assert _one(config, "current_activity_status", ["Studying", "Self-employed"])[0] == "Studying and working"
    assert _one(config, "current_activity_status", ["Working", "Looking for work/unemployed"])[1] == "unmapped"


def test_seeded_youth_courses_are_checked_against_the_level():
    config = _youth()

    def course(level, value):
        asked = fx.parse_model_response(_answer(config, current_activity_status=("Studying", "studying"),
                                                education_level=(level, "x"), course_details=(value, "y")), config,
                                        require_pii=False)
        field = {f.field_name: f for f in fx.complete_result(config, None, asked).fields}["course_details"]
        return field.value, field.status

    assert course("Skill programs", "Engineering & Technology") == ("Others", "unmapped")
    assert course("Grade 11 to 12", "Healthcare") == ("Others", "unmapped")
    assert course("Grade 11 to 12", "Arts/humanities") == ("Arts/humanities", "extracted")
    assert course("Undergraduate studies", "Skill programs") == ("Skill programs", "extracted")
    assert course("Postgraduate studies", "Hospitality & Aviation") == ("Hospitality & Aviation", "extracted")
    assert course("Skill programs", "Hospitality") == ("Hospitality", "extracted")
    assert course("Undergraduate studies", "Hospitality") == ("Others", "unmapped")


def test_seeded_youth_courses_of_each_level_follow_the_doc():
    allowed = _fields(_updated_config("Youth_Voice")[1])["course_details"]["allowed_by"]
    assert allowed["field"] == "education_level"
    values = allowed["values"]
    assert values["Grade 11 to 12"] == ["Science", "Commerce", "Arts/humanities", "Skill programs", "Others", NS]
    assert values["Undergraduate studies"] == values["Postgraduate studies"]
    assert len(values["Undergraduate studies"]) == 11 and len(values["Skill programs"]) == 10
    every_course = set(_fields(_updated_config("Youth_Voice")[1])["course_details"]["categories"])
    assert set().union(*map(set, values.values())) == every_course     # every course belongs to some level


def test_seeded_youth_college_answer_is_valid_and_bare_dropout_is_not_specified():
    fields = _fields(_updated_config("Youth_Voice")[1])
    institution = fields["institution_type"]
    assert "college is valid" in institution["description"] and "Invalid response" not in institution["description"]
    assert "college" not in institution["guidance"][NS]
    level = fields["education_level"]
    assert "only says they dropped out, without the course or class, is Not specified" in level["description"]
    assert "dropped out" in level["guidance"][NS]


def test_seeded_youth_four_questions_are_not_specified_for_every_non_answer():
    raw = _updated_config("Youth_Voice")[1]
    fields = _fields(raw)
    for name in ("current_activity_status", "education_level", "course_details", "institution_type"):
        assert fields[name]["not_answered_label"] == NS and fields[name]["not_applicable_label"] == NS, name
    institution = fields["institution_type"]
    assert institution["categories"] == ["Government", "Private", "Government-aided", "Others", NS]
    assert institution["aliases"] == {NS: ["Not sure", "Prefer not to say", "Invalid response"]}
    config = fx.parse_extraction_config(raw)
    # a session that ended before these questions: Not specified everywhere, the status still tells skipped from not applicable
    asked = fx.parse_model_response(_answer(config), config, require_pii=False)
    result = {f.field_name: (f.value, f.status) for f in fx.complete_result(config, None, asked).fields}
    assert result["current_activity_status"] == (NS, "not_provided")
    assert result["education_level"] == (NS, "not_applicable") and result["course_details"] == (NS, "not_applicable")
    assert result["institution_type"] == (NS, "not_provided")
    # an old label given by the model is stored as Not specified
    asked = fx.parse_model_response(_answer(config, institution_type=("Prefer not to say", "x")), config, require_pii=False)
    assert {f.field_name: f.value for f in asked.fields}["institution_type"] == NS


def test_seeded_age_accepts_up_to_150():
    for session_type in ("Youth_Voice", "General_Public_Voice"):
        raw = _updated_config(session_type)[1]
        assert _fields(raw)["age"]["max"] == 150
        config = fx.parse_extraction_config(raw)
        assert _one(config, "age", 130, raw="130") == ("≥ 60", "extracted", ("≥ 60",))
        assert _one(config, "age", 151, raw="151")[1] == "unmapped"


def test_seeded_parent_education_level_splits_degrees_and_child_grade_is_gone():
    fields = _fields(_updated_config("Parent_Voice")[1])
    assert "child_grade" not in fields
    assert fields["parent_education_level"]["categories"] == [
        "Pre-primary", "Primary (classes 1-5)", "Middle (classes 6-8)", "High school (classes 9-12)", "Undergraduate",
        "Postgraduate", "Skill programs", "Others", "Did not go to school", NS]
    guidance = fields["parent_education_level"]["guidance"]
    assert "diploma" in guidance["Skill programs"] and "doctoral" in guidance["Others"]


def test_seeded_parent_education_level_is_not_specified_for_every_non_answer():
    raw = _updated_config("Parent_Voice")[1]
    for name in ("respondent_relationship", "school_type", "parent_education_level"):
        assert _fields(raw)[name]["not_answered_label"] == NS and _fields(raw)[name]["not_applicable_label"] == NS, name
    field = _fields(raw)["parent_education_level"]
    assert field["aliases"] == {NS: ["Prefer not to say", "Invalid response", "Unsure / don't know"]}
    assert "multi" not in field and "dropped out of a BA completed class 12: High school" in field["description"]
    config = fx.parse_extraction_config(raw)
    assert _one(config, "parent_education_level", None, raw=None) == (NS, "not_provided", (NS,))
    for old in ("Invalid response", "Prefer not to say", "Unsure / don't know"):       # an old label from the model
        assert _one(config, "parent_education_level", old, raw="x")[0] == NS, old
    assert _one(config, "parent_education_level", "Did not go to school", raw="never went")[:2] == (
        "Did not go to school", "extracted")


def _v3_prompt(name):
    sql = (SEED_CONFIG_FILE.parent / "seed_prompts.sql").read_text(encoding="utf-8")
    blocks = re.findall(r"SELECT\n  p\.id,\n  3,\n(.*?)WHERE p\.name = '([^']+)'", sql, re.DOTALL)
    found = [body for body, prompt in blocks if prompt == name]
    assert len(found) == 1, name
    return found[0].replace("''", "'")


def test_the_v3_prompts_follow_the_decisions():
    youth = _v3_prompt("Feedback Metadata Extraction - Youth")
    assert "if they only say they dropped out, without the course or class, education_level is Not specified" in youth
    assert "An answer about a college is valid" in youth and "college is Invalid response" not in youth
    parent = _v3_prompt("Feedback Metadata Extraction - Parent")
    assert "child_grade" not in parent and "Undergraduate/postgraduate" not in parent
    assert "a master's degree is Postgraduate" in parent and "a polytechnic diploma or a vocational programme is Skill programs" in parent
