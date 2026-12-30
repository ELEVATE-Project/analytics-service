"""
The value of an extracted field is NEVER empty, and it is always one of a small normalised set of labels or a category
of the field (app/services/feedback_extraction.py, constants in feedback_extraction_constants.py). Pure tests, fake
LLM, SYNTHETIC data only:

  * labels: not_provided is 'Not answered', an unmappable answer is the field's fallback (Unmapped / Others / Invalid
    response), a field that does not apply is 'N/A' with the status not_applicable;
  * aliases: every spelling of Delhi (and the other states) is mapped by the code, not only hinted to the model;
  * banded numbers: the age is stored as the label of its band, decimals are valid, the number stays in raw_value;
  * multi-value fields: distinct labels in the config's order, joined by ', ', each also in value_list; stand-alone
    labels give way to real categories;
  * N/A by questionnaire version and by an earlier answer (`versions`, `applies_when`), decided by the code;
  * the config validator refuses a bad list of aliases, bands, versions, applies_when or multi labels.
"""
import copy
import json
from dataclasses import replace

import pytest

from app.services import feedback_extraction as fx

PNTS, INV, OTH, UNMAP = "Prefer not to say", "Invalid response", "Others", "Unmapped"


def _field(name, kind="category", **extra):
    base = {"name": name, "kind": kind, "description": f"The {name}."}
    base.update(extra)
    return base


def _raw(*fields, **top):
    raw = {"schema_version": 1, "persona": "Youth", "session_type": "Youth_Voice", "prompt_name": "p", "fields": list(fields)}
    raw.update(top)
    return raw


def _config(*fields, **top):
    return fx.parse_extraction_config(_raw(*fields, **top))


def _answer(config, values=None, pii=False):
    entries = {f.name: {"value": None, "raw": None} for f in config.fields}
    for name, value in (values or {}).items():
        entries[name] = value if isinstance(value, dict) else {"value": value, "raw": None}
    return json.dumps({"fields": entries, "pii": {"detected": pii, "types": ["name"] if pii else []}})


def _parse(config, values=None):
    return {f.field_name: f for f in fx.parse_model_response(_answer(config, values), config).fields}


ROWS = [
    {"sequence": 1, "parent_id": None, "question_key": "Q", "message": "Q?", "translated_message": None},
    {"sequence": 2, "parent_id": "p", "question_key": "Q", "message": "an answer", "translated_message": None},
]


def _extract(config, values=None, version=None, rows=ROWS):
    seen = []

    def llm(prompt):
        seen.append(prompt)
        return _answer(config.__class__(**{**config.__dict__, "fields": config.fields_for(version)}), values), {}
    run = fx.extract(rows, config, "{{persona}} {{fields}} {{pii_types}} {{output_format}}", "{{conversation}}", llm,
                     questionnaire_version=version)
    return run, seen


# ------------------------------------------------------------------------------------------------ never empty

GENDER = _field("gender", categories=["Male", "Female", OTH, PNTS, INV])


def test_a_field_nobody_answered_is_not_answered_and_the_status_says_why():
    field = _parse(_config(GENDER))["gender"]
    assert (field.value, field.value_list, field.status, field.raw_value) == ("Not answered", ("Not answered",), "not_provided", None)


def test_the_model_saying_not_answered_or_na_for_a_category_means_no_answer():
    config = _config(GENDER)
    for text in ("Not answered", "not answered", "N/A", "n/a", "Not applicable"):
        field = _parse(config, {"gender": text})["gender"]
        assert (field.value, field.status) == ("Not answered", "not_provided"), text


def test_an_answer_outside_the_list_is_never_taken_as_given_and_never_empty():
    field = _parse(_config(GENDER), {"gender": {"value": "Martian", "raw": "i am a martian"}})["gender"]
    assert (field.status, field.value, field.raw_value) == ("unmapped", "Others", "i am a martian")
    no_others = _config(_field("kind", categories=["Yes", "No", INV]))
    assert _parse(no_others, {"kind": "Maybe"})["kind"].value == "Invalid response"
    place = _config(_field("state", categories=["Goa", UNMAP, INV]))
    assert _parse(place, {"state": "Narnia"})["state"].value == "Unmapped"          # the field's own Unmapped comes first


def test_a_label_that_needs_a_persons_look_has_the_status_unmapped_and_the_others_are_extracted():
    config = _config(_field("state", categories=["Goa", PNTS, UNMAP, INV, "Outside India"]))
    for label, status in (("Goa", "extracted"), (PNTS, "extracted"), ("Outside India", "extracted"), (UNMAP, "unmapped"), (INV, "unmapped")):
        field = _parse(config, {"state": label})["state"]
        assert (field.value, field.status) == (label, status), label


def test_a_free_text_field_can_answer_with_a_special_label_and_otherwise_keeps_the_text():
    district = _field("district", "free_text", categories=[PNTS, UNMAP, INV])
    config = _config(district)
    assert _parse(config, {"district": "prefer NOT to say"})["district"].value == PNTS
    assert _parse(config, {"district": "Unmapped"})["district"].status == "unmapped"
    assert _parse(config, {"district": "Mysuru"})["district"].value == "Mysuru"
    assert _parse(config, {"district": None})["district"].value == "Not answered"
    assert _parse(config, {"district": "x" * 300})["district"].value == "Unmapped"        # too long to be a place: the fallback


def test_the_engine_labels_are_refused_in_a_category_list_because_the_code_writes_them():
    for label in ("Not answered", "N/A", "not ANSWERED"):
        with pytest.raises(fx.ExtractionConfigError, match="engine writes"):
            _config(_field("gender", categories=["Male", label]))


def test_empty_and_oversized_sessions_have_no_empty_value_either():
    config = _config(GENDER, _field("district", "free_text"))
    empty = fx.empty_result(config)
    assert [(f.value, f.status) for f in empty.fields] == [("Not answered", "not_provided")] * 2
    big = fx.oversized_result(config)
    # nothing was extracted, so no real category may be claimed: 'Not answered', status unmapped (kept on the review list)
    assert [(f.value, f.status) for f in big.fields] == [("Not answered", "unmapped")] * 2
    assert all("size limit" in f.justification for f in big.fields)


# ------------------------------------------------------------------------------------------------ aliases

STATE = _field("state", categories=["Delhi", "Odisha", "Uttar Pradesh", UNMAP, INV],
               aliases={"Delhi": ["New Delhi", "NCT of Delhi", "Delhi/NCR", "NCR"], "Odisha": ["Orissa"]})


@pytest.mark.parametrize("spelling", ["Delhi", "delhi", "  NEW   DELHI ", "NCT of Delhi", "Delhi/NCR", "ncr"])
def test_every_spelling_of_delhi_becomes_the_one_delhi_value(spelling):
    field = _parse(_config(STATE), {"state": {"value": spelling, "raw": spelling}})["state"]
    assert (field.value, field.status) == ("Delhi", "extracted")


def test_an_alias_is_exact_after_case_and_spacing_and_other_spellings_are_not_repaired():
    config = _config(STATE)
    assert _parse(config, {"state": "Orissa"})["state"].value == "Odisha"
    assert _parse(config, {"state": "Delhi NCT region"})["state"].status == "unmapped"
    assert _parse(config, {"state": "Delhi NCT region"})["state"].value == "Unmapped"


def test_the_config_validator_refuses_an_alias_that_is_not_a_category_or_already_means_another_value():
    with pytest.raises(fx.ExtractionConfigError, match="not a category"):
        _config(_field("state", categories=["Goa"], aliases={"Delhi": ["NCR"]}))
    with pytest.raises(fx.ExtractionConfigError, match="already means"):
        _config(_field("state", categories=["Goa", "Delhi"], aliases={"Delhi": ["goa"]}))
    with pytest.raises(fx.ExtractionConfigError, match="non-empty"):
        _config(_field("state", categories=["Goa"], aliases={"Goa": []}))


# ------------------------------------------------------------------------------------------------ banded numbers

AGE_BANDS = [{"label": "< 12", "min": None, "max": 12}, {"label": "≥ 12 and < 16", "min": 12, "max": 16},
             {"label": "≥ 16 and < 22", "min": 16, "max": 22}, {"label": "≥ 22", "min": 22, "max": None}]
AGE = _field("age", "integer", min=0, max=120, bands=AGE_BANDS, categories=[PNTS, "Unclear", INV])


@pytest.mark.parametrize("stated, band", [
    (11, "< 12"), (11.99, "< 12"), (12, "≥ 12 and < 16"), (15.5, "≥ 12 and < 16"), ("15.5", "≥ 12 and < 16"),
    (16, "≥ 16 and < 22"), (21, "≥ 16 and < 22"), ("22", "≥ 22"), (60, "≥ 22"), (0, "< 12"), (120, "≥ 22"),
])
def test_the_age_is_stored_as_the_label_of_its_band_and_the_number_stays_in_raw(stated, band):
    field = _parse(_config(AGE), {"age": {"value": stated, "raw": None}})["age"]
    assert (field.value, field.status, field.value_list) == (band, "extracted", (band,))
    assert field.raw_value == (stated if isinstance(stated, str) else repr(stated) if isinstance(stated, float) else str(stated))


@pytest.mark.parametrize("raw, band", [
    ("12-15 years", "≥ 12 and < 16"), ("16-21 years", "≥ 16 and < 22"), ("22-25 years", "≥ 22"),
    ("12-15 साल", "≥ 12 and < 16"), ("16-21 साल", "≥ 16 and < 22"), ("22-25 साल", "≥ 22"),
    ("12-15 ਸਾਲ", "≥ 12 and < 16"), ("16-21 ਸਾਲ", "≥ 16 and < 22"), ("22-25 ਸਾਲ", "≥ 22"),
    ("12ରୁ 15 ବର୍ଷ", "≥ 12 and < 16"), ("16ରୁ 21 ବର୍ଷ", "≥ 16 and < 22"), ("22ରୁ 25 ବର୍ଷ", "≥ 22"),
    ("12-15 ವರ್ಷಗಳು", "≥ 12 and < 16"), ("16-21 ವರ್ಷಗಳು", "≥ 16 and < 22"), ("22-25 ವರ್ಷಗಳು", "≥ 22"),
    ("12-15 વર્ષ", "≥ 12 and < 16"), ("16-21 વર્ષ", "≥ 16 and < 22"), ("22-25 વર્ષ", "≥ 22"),
    ("16-21 సంవత్సరాలు", "≥ 16 and < 22"), ("22-25 సంవత్సరాలు", "≥ 22"),
    ("১২–১৫ বছৰ", "≥ 12 and < 16"), ("১৬–২১ বছৰ", "≥ 16 and < 22"),
    ("१६-२१ वर्षे", "≥ 16 and < 22"), ("16-21 வயது", "≥ 16 and < 22"),
    ("16-21 ವರ್ಷಗಳು (16-21 years)", "≥ 16 and < 22"), ("16-21 साल (16-21 years)", "≥ 16 and < 22"),
])
def test_unclear_for_a_range_that_lies_inside_one_band_is_put_right_whatever_the_script(raw, band):
    field = _parse(_config(AGE), {"age": {"value": "Unclear", "raw": raw}})["age"]
    assert (field.value, field.status, field.raw_value) == (band, "extracted", raw)


def test_the_model_reason_is_kept_and_the_code_correction_is_added_after_it():
    entry = {"value": "Unclear", "raw": "16-21 years", "justification": "The stated age range crosses two age bands."}
    field = _parse(_config(AGE), {"age": entry})["age"]
    assert field.value == "≥ 16 and < 22"
    assert field.justification == ("The stated age range crosses two age bands. Corrected by code: every number in the "
                                   "answer lies in the band ≥ 16 and < 22, so it is not Unclear.")
    without = _parse(_config(AGE), {"age": {"value": "Unclear", "raw": "16-21 years"}})["age"]
    assert without.justification.startswith("Corrected by code:")


def test_a_long_model_reason_is_cut_so_that_the_code_note_always_fits():
    entry = {"value": "Unclear", "raw": "16-21 years", "justification": "x" * 500}
    field = _parse(_config(AGE), {"age": entry})["age"]
    assert len(field.justification) <= fx.MAX_JUSTIFICATION_CHARS
    assert field.justification.endswith("so it is not Unclear.")


def test_an_answer_that_stays_unclear_keeps_only_the_model_reason():
    entry = {"value": "Unclear", "raw": "18-25 years", "justification": "The range crosses two bands."}
    assert _parse(_config(AGE), {"age": entry})["age"].justification == "The range crosses two bands."


@pytest.mark.parametrize("raw", ["18-25 years", "12-16 years", "thirty something", "I am 16", None, "1-200 years", "5-10 and 30"])
def test_unclear_stays_unclear_for_a_range_across_bands_one_number_or_no_number(raw):
    field = _parse(_config(AGE), {"age": {"value": "Unclear", "raw": raw}})["age"]
    assert (field.value, field.status) == ("Unclear", "unmapped")


INCOME_LOW, INCOME_MID, INCOME_HIGH = "≥ ₹25,000 and < ₹66,000", "≥ ₹66,000 and < ₹83,000", "≥ ₹83,000"
INCOME = _field("monthly_household_income", categories=["< ₹25,000", INCOME_LOW, INCOME_MID, INCOME_HIGH,
                                                        "Don't know", PNTS, INV, "Unclear"])


def _income(source, raw, value="Unclear", justification=None):
    config = replace(_config(INCOME), source=source)
    return _parse(config, {"monthly_household_income": {"value": value, "raw": raw, "justification": justification}})[
        "monthly_household_income"]


@pytest.mark.parametrize("raw, band", [
    ("Between ₹25,000 – ₹66,000 per month", INCOME_LOW),
    ("Between ₹67,000 – ₹83,000 per month", INCOME_MID),
    ("₹67,000 से ₹83,000 प्रति माह के बीच (English translation: Between ₹67,000 – ₹83,000 per month)", INCOME_MID),
    ("₹67,000 से ₹83,000 प्रति माह के बीच", INCOME_MID),
    ("Between ₹25,000 - ₹66,000 per month.", INCOME_LOW),
])
def test_a_google_forms_income_option_that_the_model_calls_unclear_gets_the_band_of_the_option(raw, band):
    field = _income("google_forms", raw, justification="The range spans two bands.")
    assert (field.value, field.status, field.value_list) == (band, "extracted", (band,))
    assert field.justification.startswith("The range spans two bands. Corrected by code:")


@pytest.mark.parametrize("raw, band", [
    # every two-number option of the Youth V2 income question, in each language it exists in
    ("Between ₹25,000 – ₹66,000 per month", INCOME_LOW), ("Between ₹67,000 – ₹83,000 per month", INCOME_MID),
    ("₹25,000 से ₹66,000 प्रति माह के बीच", INCOME_LOW), ("₹67,000 से ₹83,000 प्रति माह के बीच", INCOME_MID),
    ("₹25,000 ਤੋਂ ₹66,000 ਪ੍ਰਤੀ ਮਹੀਨਾ ਦੇ ਵਿਚਕਾਰ", INCOME_LOW), ("₹67,000 ਤੋਂ ₹83,000 ਪ੍ਰਤੀ ਮਹੀਨਾ ਦੇ ਵਿਚਕਾਰ", INCOME_MID),
    ("ମାସକୁ ₹25,000 – ₹66,000 ମଧ୍ୟରେ", INCOME_LOW), ("ମାସକୁ ₹67,000 – ₹83,000 ମଧ୍ୟରେ", INCOME_MID),
    ("ತಿಂಗಳಿಗೆ ₹25,000 – ₹66,000 ನಡುವೆ", INCOME_LOW), ("ತಿಂಗಳಿಗೆ ₹67,000 – ₹83,000 ನಡುವೆ", INCOME_MID),
    ("મહિને ₹25,000 થી ₹66,000 વચ્ચે", INCOME_LOW), ("મહિને ₹67,000 થી ₹83,000 વચ્ચે", INCOME_MID),
    ("প্ৰতিমাহে ₹২৫,০০০ৰ পৰা ₹৬৬,০০০ৰ ভিতৰত", INCOME_LOW),       # Assamese digits
    ("दरमहा ₹६७,००० ते ₹८३,००० दरम्यान", INCOME_MID),                 # Marathi digits
])
def test_every_two_number_income_option_of_the_form_is_covered_in_every_language(raw, band):
    assert _income("google_forms", raw).value == band


@pytest.mark.parametrize("raw", [
    "Less than ₹25,000 per month", "Above ₹83,000 per month", "₹25,000 प्रति माह से कम", "ମାସକୁ ₹83,000ରୁ ଅଧିକ",
    "ತಿಂಗಳಿಗೆ ₹25,000ಕ್ಕಿಂತ ಕಡಿಮೆ", "প্ৰতিমাহে ₹২৫,০০০তকৈ কম", "Not sure", "Prefer not to say",
])
def test_the_one_number_and_no_number_income_options_are_left_to_the_model(raw):
    assert _income("google_forms", raw).value == "Unclear"


@pytest.mark.parametrize("raw", [
    "Between ₹25,000 – ₹66,000 per year", "Between ₹25,000 - ₹66,000 annually", "₹67,000 – ₹83,000 a week",
    "Between ₹67,000 – ₹83,000 per day", "₹25,000 – ₹66,000 lakh",
])
def test_an_income_that_names_another_period_than_a_month_is_not_a_form_option(raw):
    assert _income("google_forms", raw).value == "Unclear"


@pytest.mark.parametrize("raw", [
    "₹25,000 से ₹66,000 प्रति वर्ष",                 # Hindi: per year
    "₹25,000 से ₹66,000 सालाना", "Between ₹25,000 – ₹66,000 per annum", "₹25,000 – ₹66,000",   # per annum; no period at all
    "ತಿಂಗಳಿಗೆ ₹25,000 – ₹66,000 ನಡುವೆ ವರ್ಷಕ್ಕೆ",       # says month and year
])
def test_an_income_answer_must_say_month_and_nothing_else_to_be_a_form_option(raw):
    assert _income("google_forms", raw).value == "Unclear"


@pytest.mark.parametrize("raw", [
    "Between -25000 and -66000 per month", "-₹25,000 – ₹66,000 per month", "Between ₹25,000 and -₹66,000 per month",
    "Between \u221225,000 and \u221266,000 per month", "-25,000 INR to -66,000 INR per month", "between INR -25,000 and INR -66,000 per month", "+25,000 to +66,000 per month", "per month: -25,000 to 66,000",
])
def test_an_income_with_a_unary_minus_is_not_a_form_option(raw):
    assert _income("google_forms", raw).value == "Unclear"


@pytest.mark.parametrize("raw", [
    "25,000 -66,000 per month", "₹25,000-₹66,000 per month", "Rs.25,000 - Rs.66,000 per month", "Rs.25,000 -66,000 per month",
    "Between ₹25,000 – ₹66,000 per month", "25000-66000 per month",
    "25,000 INR - 66,000 INR per month", "25,000 INR-66,000 INR per month", "25,000 Rs - 66,000 Rs per month",
    "25,000 ₹ - 66,000 ₹ per month", "25,000 rupees - 66,000 rupees per month", "25,000INR - 66,000INR per month",
])
def test_the_dash_of_an_income_range_and_a_currency_prefix_still_match_the_option(raw):
    assert _income("google_forms", raw).value == INCOME_LOW


def test_the_income_correction_reads_the_complete_answer_not_the_copy_cut_for_storage():
    # "per year" lies beyond max_raw_chars: the stored copy is cut before it, the correction must still see it
    long_raw = "Between ₹25,000 – ₹66,000 per month " + "x" * 3000 + " per year"
    field = _income("google_forms", long_raw)
    assert (field.value, field.status) == ("Unclear", "unmapped")
    assert len(field.raw_value) <= fx.DEFAULT_MAX_RAW_CHARS


def test_the_income_correction_returns_the_spelling_of_the_config():
    low = "≥ ₹25,000 AND < ₹66,000"
    config = replace(_config(_field("monthly_household_income", categories=["< ₹25,000", low, "Unclear"])), source="google_forms")
    answer = {"monthly_household_income": {"value": "Unclear", "raw": "Between ₹25,000 – ₹66,000 per month"}}
    field = _parse(config, answer)["monthly_household_income"]
    assert (field.value, field.value_list) == (low, (low,))


def test_a_very_long_band_label_cannot_push_the_justification_over_the_limit():
    label = "≥ 16 and < 22 " + "y" * 280
    bands = [{"label": "< 16", "min": None, "max": 16}, {"label": label, "min": 16, "max": 22}, {"label": "≥ 22", "min": 22, "max": None}]
    config = _config(_field("age", "integer", min=0, max=120, bands=bands, categories=[PNTS, "Unclear", INV]))
    for model_reason in (None, "The range crosses two bands."):
        entry = {"value": "Unclear", "raw": "16-21 years", "justification": model_reason}
        field = _parse(config, {"age": entry})["age"]
        assert field.value == label
        assert len(field.justification) <= fx.MAX_JUSTIFICATION_CHARS


@pytest.mark.parametrize("raw", ["-16 to -21 years", "+16 to +21", "000016000021", "16 -21", "\u221216 \u221221"])
def test_an_age_with_a_sign_or_one_long_digit_string_is_not_corrected(raw):
    field = _parse(_config(AGE), {"age": {"value": "Unclear", "raw": raw}})["age"]
    assert (field.value, field.status) == ("Unclear", "unmapped")


@pytest.mark.parametrize("raw", ["16-21 years", "16 - 21 years", "16\u201321", "16 to 21", "16.5-17.5 years"])
def test_an_ordinary_age_range_is_still_corrected(raw):
    field = _parse(_config(AGE), {"age": {"value": "Unclear", "raw": raw}})["age"]
    assert (field.value, field.status) == ("≥ 16 and < 22", "extracted")


def test_the_age_correction_reads_the_complete_answer_not_the_copy_cut_for_storage():
    # a decisive sign beyond max_raw_chars must still prevent the correction
    raw = "16-21 years " + " " * 3000 + "-5"
    field = _parse(_config(AGE), {"age": {"value": "Unclear", "raw": raw}})["age"]
    assert (field.value, field.status) == ("Unclear", "unmapped")


def test_the_income_correction_is_for_google_forms_sessions_only():
    for source in ("mitra", None):
        field = _income(source, "Between ₹25,000 – ₹66,000 per month")
        assert (field.value, field.status) == ("Unclear", "unmapped")


@pytest.mark.parametrize("raw", [
    "Between ₹30,000 – ₹50,000 per month", "Less than ₹25,000 per month", "₹3 lakh - ₹8 lakh per year",
    "Between ₹25,000 – ₹83,000 per month", "25,000, 66,000 and 83,000", None, "about the same as last year",
])
def test_an_income_that_is_not_one_of_the_form_options_stays_unclear(raw):
    field = _income("google_forms", raw)
    assert (field.value, field.status) == ("Unclear", "unmapped")


def test_the_income_correction_leaves_a_band_the_model_chose_and_a_config_without_that_band_alone():
    assert _income("google_forms", "Between ₹25,000 – ₹66,000 per month", value=INCOME_LOW).justification is None
    narrow = replace(_config(_field("monthly_household_income", categories=["< ₹25,000", INCOME_HIGH, "Unclear"])),
                     source="google_forms")
    field = _parse(narrow, {"monthly_household_income": {"value": "Unclear", "raw": "Between ₹25,000 – ₹66,000 per month"}})
    assert field["monthly_household_income"].value == "Unclear"


def test_the_respondents_own_words_are_kept_when_the_model_gives_them():
    field = _parse(_config(AGE), {"age": {"value": 15.5, "raw": "fifteen and a half"}})["age"]
    assert (field.value, field.raw_value) == ("≥ 12 and < 16", "fifteen and a half")


@pytest.mark.parametrize("label, status", [(PNTS, "extracted"), ("Unclear", "unmapped"), (INV, "unmapped")])
def test_the_special_answers_of_a_banded_number(label, status):
    field = _parse(_config(AGE), {"age": label})["age"]
    assert (field.value, field.status) == (label, status)


@pytest.mark.parametrize("stated", [-1, 121, 10 ** 9, "seventeen", "17 years", "1e1", True])
def test_a_number_outside_the_range_or_text_that_is_no_number_is_invalid_with_the_words_kept(stated):
    field = _parse(_config(AGE), {"age": {"value": stated, "raw": None}})["age"]
    assert field.value == "Invalid response" and field.status == "unmapped" and field.raw_value is not None


def test_no_answer_for_a_banded_number_is_not_answered():
    assert _parse(_config(AGE), {"age": None})["age"].value == "Not answered"
    assert _parse(_config(AGE), {"age": "N/A"})["age"].value == "Not answered"


@pytest.mark.parametrize("bands, message", [
    ([{"label": "a", "min": None, "max": 5}], "at least two"),
    ([{"label": "a", "min": 0, "max": 5}, {"label": "b", "min": 5, "max": None}], "open below"),
    ([{"label": "a", "min": None, "max": 5}, {"label": "b", "min": 6, "max": None}], "no gap, no overlap"),
    ([{"label": "a", "min": None, "max": 5}, {"label": "b", "min": 5, "max": 9}], "open above"),
    ([{"label": "a", "min": None, "max": 5}, {"label": "a", "min": 5, "max": None}], "unique"),
    ([{"label": "a", "min": None, "max": 5}, {"label": "b", "min": 5, "max": None, "x": 1}], "label, min, max"),
])
def test_the_validator_refuses_bands_that_are_not_contiguous_and_open_at_both_ends(bands, message):
    with pytest.raises(fx.ExtractionConfigError, match=message):
        _config(_field("age", "integer", min=0, max=99, bands=bands))


def test_bands_belong_to_integer_fields_only():
    with pytest.raises(fx.ExtractionConfigError, match="only an integer field has bands"):
        _config(_field("age", categories=["a"], bands=AGE_BANDS))


# ------------------------------------------------------------------------------------------------ multi-value

STATUS = _field("status", categories=["Studying", "Working", "Self-employed", OTH, PNTS, INV], multi=True)


def test_several_categories_are_stored_in_the_config_order_joined_and_listed():
    for answer in (["Working", "Studying"], ["working", "STUDYING", "Studying"], "Working, Studying", "Studying; Working"):
        field = _parse(_config(STATUS), {"status": answer})["status"]
        assert (field.value, field.value_list, field.status) == ("Studying, Working", ("Studying", "Working"), "extracted"), answer


def test_a_single_category_is_a_one_item_list_and_the_same_combination_is_always_the_same_text():
    field = _parse(_config(STATUS), {"status": "Working"})["status"]
    assert (field.value, field.value_list) == ("Working", ("Working",))


def test_stand_alone_labels_give_way_to_a_real_category_but_others_combines():
    config = _config(STATUS)
    assert _parse(config, {"status": [PNTS, "Studying"]})["status"].value == "Studying"
    assert _parse(config, {"status": [INV, PNTS]})["status"].value == PNTS               # only stand-alone labels: the first in config order
    assert _parse(config, {"status": ["Others", "Working"]})["status"].value == "Working, Others"


def test_an_item_outside_the_list_becomes_others_and_the_status_asks_for_a_look():
    field = _parse(_config(STATUS), {"status": {"value": ["Studying", "Astronaut"], "raw": "student astronaut"}})["status"]
    assert (field.value, field.status, field.raw_value) == ("Studying, Others", "unmapped", "student astronaut")
    no_others = _config(_field("kind", categories=["Yes", "No"], multi=True))
    assert _parse(no_others, {"kind": ["Yes", "Maybe"]})["kind"].value == "Yes"           # nothing to stand in: dropped, still unmapped
    assert _parse(no_others, {"kind": ["Yes", "Maybe"]})["kind"].status == "unmapped"
    assert _parse(no_others, {"kind": ["Maybe"]})["kind"].value == "Invalid response"     # nothing matched at all: the fallback


def test_an_empty_list_and_null_are_no_answer_and_a_list_of_non_strings_is_a_bad_answer():
    config = _config(STATUS)
    for empty in ([], None, "", "  "):
        assert _parse(config, {"status": empty})["status"].value == "Not answered", empty
    with pytest.raises(fx.ExtractionOutputError, match="short list of strings"):
        _parse(config, {"status": [1, 2]})
    with pytest.raises(fx.ExtractionOutputError):
        _parse(config, {"status": {"a": 1}})


def test_a_list_for_a_single_value_field_does_not_fail_the_session():
    # one category in the list is that category; several that are no `combines` set are unmapped with the words kept
    one = _parse(_config(GENDER), {"gender": ["Male"]})["gender"]
    assert (one.value, one.status) == ("Male", "extracted")
    two = _parse(_config(GENDER), {"gender": ["Male", "Female"]})["gender"]
    assert (two.value, two.status) == (OTH, "unmapped")
    with pytest.raises(fx.ExtractionOutputError, match="short list of strings"):
        _parse(_config(GENDER), {"gender": ["Male", 5]})


def test_the_validator_refuses_multi_on_other_kinds_and_a_comma_in_a_multi_label():
    with pytest.raises(fx.ExtractionConfigError, match="only a category field can be multi"):
        _config(_field("d", "free_text", multi=True))
    with pytest.raises(fx.ExtractionConfigError, match="comma"):
        _config(_field("status", categories=["Studying, working"], multi=True))
    with pytest.raises(fx.ExtractionConfigError, match="multi must be a boolean"):
        _config(_field("status", categories=["a"], multi=1))


def test_the_prompt_tells_the_model_how_to_answer_a_multi_value_and_a_banded_field():
    config = _config(STATUS, AGE)
    prompt = fx.render_prompt("{{fields}}\n{{output_format}}", "x", config, fx.build_conversation(ROWS))
    assert "choose one or more allowed values and return them as a JSON list" in prompt
    assert "decimals allowed" in prompt and "Special answers: Prefer not to say; Unclear; Invalid response" in prompt
    assert '"value": []' in prompt                                       # the example of the multi field


def test_the_prompt_lists_every_band_of_a_banded_field_and_says_what_to_return_for_a_range_inside_one_band():
    config = _config(AGE)
    prompt = fx.render_prompt("{{fields}}", "x", config, fx.build_conversation(ROWS))
    bands_line = next(line for line in prompt.splitlines() if line.strip().startswith("Bands:"))
    assert bands_line.strip() == "Bands: " + "; ".join(b.label for b in config.fields[0].bands)
    assert "< 12" in bands_line and "≥ 12 and < 16" in bands_line and "≥ 16 and < 22" in bands_line
    assert "lies inside one band: return the lowest number of the range" in prompt
    assert 'for example, in the band "≥ 12 and < 16", 12-15 gives 12' in prompt     # the example comes from the config's own band
    assert "Only a range that crosses the edge of a band is Unclear" in prompt


# ------------------------------------------------------------------------------------------------ N/A by version and by an earlier answer

MONTHLY = _field("monthly", categories=["Low", "High"], versions=["V2"])
ANNUAL = _field("annual", categories=["Low", "High"], versions=["V1"])
DISABILITY = _field("disability", categories=["Yes", "No"])
KIND = _field("kind", categories=["Physical", "Other"], multi=True, applies_when={"field": "disability", "in": ["Yes"]})


def test_a_field_that_the_questionnaire_version_does_not_ask_is_not_sent_and_comes_back_na():
    config = _config(GENDER, MONTHLY, ANNUAL)
    run, seen = _extract(config, {"gender": "Male", "annual": "Low"}, version="V1")
    by_name = {f.field_name: f for f in run.result.fields}
    assert [f.field_name for f in run.result.fields] == ["gender", "monthly", "annual"]       # config order, every field
    assert (by_name["monthly"].value, by_name["monthly"].status, by_name["monthly"].value_list) == ("N/A", "not_applicable", ("N/A",))
    assert "questionnaire version V1" in by_name["monthly"].justification
    assert by_name["annual"].value == "Low" and by_name["gender"].value == "Male"
    assert "monthly" not in seen[0] and "annual" in seen[0]                                   # the model is never asked it
    run2, _ = _extract(config, {"gender": "Male", "monthly": "High"}, version="V2")
    assert {f.field_name: f.value for f in run2.result.fields} == {"gender": "Male", "monthly": "High", "annual": "N/A"}


def test_an_unknown_version_asks_every_field():
    config = _config(GENDER, MONTHLY, ANNUAL)
    run, _ = _extract(config, {"gender": "Male", "monthly": "Low", "annual": "High"}, version=None)
    assert [f.status for f in run.result.fields] == ["extracted"] * 3


def test_a_field_whose_earlier_field_has_another_value_is_na_whatever_the_model_wrote():
    config = _config(DISABILITY, KIND)
    yes, _ = _extract(config, {"disability": "Yes", "kind": ["Physical"]})
    assert {f.field_name: f.value for f in yes.result.fields} == {"disability": "Yes", "kind": "Physical"}
    no, _ = _extract(config, {"disability": "No", "kind": ["Physical"]})                    # the model invented a kind
    kind = {f.field_name: f for f in no.result.fields}["kind"]
    assert (kind.value, kind.status, kind.value_list) == ("N/A", "not_applicable", ("N/A",))
    assert "disability" in kind.justification
    skipped, _ = _extract(config, {"disability": None})
    assert {f.field_name: f.value for f in skipped.result.fields} == {"disability": "Not answered", "kind": "N/A"}


def test_applies_when_follows_a_multi_value_field_and_chains_through_na():
    status = _field("status", categories=["Studying", "Working"], multi=True)
    level = _field("level", categories=["School", "College"], applies_when={"field": "status", "in": ["Studying"]})
    course = _field("course", categories=["Science", "Arts"], applies_when={"field": "level", "in": ["College"]})
    config = _config(status, level, course)
    both, _ = _extract(config, {"status": ["Working", "Studying"], "level": "College", "course": "Arts"})
    assert {f.field_name: f.value for f in both.result.fields} == {"status": "Studying, Working", "level": "College", "course": "Arts"}
    working, _ = _extract(config, {"status": ["Working"], "level": "College", "course": "Arts"})
    assert {f.field_name: f.value for f in working.result.fields} == {"status": "Working", "level": "N/A", "course": "N/A"}


def test_a_field_after_a_field_the_version_removes_is_na_too():
    config = _config(_field("a", categories=["x"], versions=["V2"]), _field("b", categories=["y"], applies_when={"field": "a", "in": ["x"]}))
    run, _ = _extract(config, {"b": "y"}, version="V1")
    assert [(f.value, f.status) for f in run.result.fields] == [("N/A", "not_applicable")] * 2


def test_a_session_without_an_answer_still_has_na_for_the_fields_of_the_other_version():
    config = _config(GENDER, MONTHLY, ANNUAL)
    run, _ = _extract(config, version="V2", rows=[ROWS[0]])
    assert run.llm_called is False
    assert [(f.field_name, f.value) for f in run.result.fields] == [("gender", "Not answered"), ("monthly", "Not answered"), ("annual", "N/A")]


def test_the_validator_refuses_bad_versions_and_bad_applies_when():
    with pytest.raises(fx.ExtractionConfigError, match="versions"):
        _config(_field("a", categories=["x"], versions=[]))
    with pytest.raises(fx.ExtractionConfigError, match="versions"):
        _config(_field("a", categories=["x"], versions=["V1", "V1"]))
    with pytest.raises(fx.ExtractionConfigError, match="BEFORE"):
        _config(_field("a", categories=["x"], applies_when={"field": "b", "in": ["y"]}), _field("b", categories=["y"]))
    with pytest.raises(fx.ExtractionConfigError, match="BEFORE"):
        _config(_field("a", categories=["x"], applies_when={"field": "a", "in": ["x"]}))
    with pytest.raises(fx.ExtractionConfigError, match="values of 'a'"):
        _config(_field("a", categories=["x"]), _field("b", categories=["y"], applies_when={"field": "a", "in": ["nope"]}))
    with pytest.raises(fx.ExtractionConfigError, match="applies_when must be"):
        _config(_field("a", categories=["x"]), _field("b", categories=["y"], applies_when={"field": "a"}))


# ------------------------------------------------------------------------------------------------ a flagged session keeps everything

def test_a_pii_flagged_session_keeps_its_values_and_words_even_for_free_text():
    config = _config(_field("district", "free_text"), GENDER)
    rows = [ROWS[0], {**ROWS[1], "message": "Mysuru, call me on 9876543210"}]
    answer = _answer(config, {"district": {"value": "Mysuru", "raw": "Mysuru, call me"}, "gender": {"value": "Male", "raw": "boy"}})
    run = fx.extract(rows, config, "{{fields}} {{pii_types}} {{output_format}}", "{{conversation}}", lambda prompt: (answer, {}))
    assert run.result.pii_detected is True
    fields = {f.field_name: f for f in run.result.fields}
    assert (fields["district"].value, fields["district"].raw_value) == ("Mysuru", "Mysuru, call me")
    assert (fields["gender"].value, fields["gender"].raw_value) == ("Male", "boy")
    assert not hasattr(fx, "minimise_flagged")


def test_the_config_dict_is_not_changed_by_parsing():
    raw = _raw(STATE, AGE, STATUS, DISABILITY, KIND, MONTHLY)
    before = copy.deepcopy(raw)
    fx.parse_extraction_config(raw)
    assert raw == before
