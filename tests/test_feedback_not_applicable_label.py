"""
Pure tests (no database, no network, fake answers) of the per-field `not_applicable_label`: a field that does not apply
(an `applies_when` rule or a questionnaire version that does not ask it) is stored with that label instead of 'N/A',
the status stays `not_applicable`, the chain of applies_when rules still works on it, and the config parser accepts it
only on a category field and only as one of the field's own categories.
SYNTHETIC data only.
"""
import json
from dataclasses import replace

import pytest

from app.services import feedback_extraction as fx

NS = "Not specified"


def _raw(*fields):
    return {"schema_version": 1, "persona": "Youth", "session_type": "Youth_Voice", "prompt_name": "Test Prompt",
            "fields": list(fields)}


def _cat(name, categories, **extra):
    return {"name": name, "kind": "category", "description": f"The {name}.", "categories": categories, **extra}


def _answer(config, **values):
    fields = {n: {"value": values.get(n, (None, None))[0], "raw": values.get(n, (None, None))[1]} for n in config.field_names()}
    return json.dumps({"fields": fields, "pii": {"detected": False, "types": []}})


def _youth_chain(label=True):
    extra = {"not_applicable_label": NS} if label else {}
    status = _cat("status", ["Studying", "Working", "Studying and working", NS], not_answered_label=NS, **extra)
    level = _cat("level", ["Grade 6 to 10", "Undergraduate studies", NS], not_answered_label=NS,
                 applies_when={"field": "status", "in": ["Studying", "Studying and working"]}, **extra)
    course = _cat("course", ["Engineering & Technology", "Others", NS], not_answered_label=NS,
                  applies_when={"field": "level", "in": ["Undergraduate studies"]}, **extra)
    institution = _cat("institution", ["Government", "Private", NS], not_answered_label=NS, versions=["V2"], **extra)
    disability = _cat("disability", ["Yes", "No"])
    disability_type = _cat("disability_type", ["Visual", "Others"], applies_when={"field": "disability", "in": ["Yes"]})
    return fx.parse_extraction_config(_raw(status, level, course, institution, disability, disability_type))


def _run(config, version=None, **values):
    # the model is asked only the fields of the session's questionnaire version (as extract_submission does)
    asked_config = replace(config, fields=config.fields_for(version))
    asked = fx.parse_model_response(_answer(asked_config, **values), asked_config, require_pii=False)
    return {f.field_name: (f.value, f.status, f.value_list)
            for f in fx.complete_result(config, version, asked).fields}


def test_a_session_that_ended_after_the_first_question_is_not_specified_on_every_labelled_field():
    result = _run(_youth_chain(), "V2")
    assert {k: v[:2] for k, v in result.items()} == {
        "status": (NS, "not_provided"), "level": (NS, "not_applicable"), "course": (NS, "not_applicable"),
        "institution": (NS, "not_provided"),
        # a field without the label keeps the engine's labels
        "disability": ("Not answered", "not_provided"), "disability_type": ("N/A", "not_applicable")}
    assert result["level"][2] == (NS,) and result["course"][2] == (NS,)


def test_an_earlier_answer_that_rules_the_question_out_is_not_specified_but_stays_not_applicable():
    result = _run(_youth_chain(), "V2", status=("Working", "a job"), level=("Undergraduate studies", "x"),
                  course=("Others", "x"))
    assert {k: v[:2] for k, v in result.items() if k in ("status", "level", "course")} == {
        "status": ("Working", "extracted"), "level": (NS, "not_applicable"), "course": (NS, "not_applicable")}


def test_a_questionnaire_version_that_does_not_ask_the_field_is_not_specified():
    assert _run(_youth_chain(), "V1")["institution"][:2] == (NS, "not_applicable")


def test_the_chain_still_applies_when_the_fields_do():
    result = _run(_youth_chain(), "V2", status=("Studying", "college"), level=("Undergraduate studies", "b.tech"),
                  course=("Engineering & Technology", "b.tech"), institution=("Government", "govt college"))
    assert {k: v[0] for k, v in result.items() if k in ("status", "level", "course", "institution")} == {
        "status": "Studying", "level": "Undergraduate studies", "course": "Engineering & Technology",
        "institution": "Government"}


def test_without_the_label_the_value_is_n_a_as_before():
    result = _run(_youth_chain(label=False), "V2", status=("Working", "a job"))
    assert result["level"][:2] == ("N/A", "not_applicable") and result["course"][:2] == ("N/A", "not_applicable")


@pytest.mark.parametrize("field, match", [
    (_cat("level", ["School", NS], not_applicable_label="N/A"), "not_applicable_label must be one of the field's categories"),
    (_cat("level", ["School"], not_applicable_label=NS), "not_applicable_label must be one of the field's categories"),
    (_cat("level", ["School", NS], not_applicable_label=["Not specified"]), "not_applicable_label must be one of"),
    ({"name": "town", "kind": "free_text", "description": "The town.", "not_applicable_label": NS},
     "only a category field has a not_applicable_label"),
])
def test_the_parser_refuses_a_bad_not_applicable_label(field, match):
    with pytest.raises(fx.ExtractionConfigError, match=match):
        fx.parse_extraction_config(_raw(field))
