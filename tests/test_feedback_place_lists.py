"""
The state and district lists (seed_config.sql, section 4) and how the extraction uses them (value, status, raw_value).
Made-up answers only; no database, no network.
"""
import json
import re

import pytest

from app.services import feedback_extraction as fx
from seed_support import (
    DISTRICT_LIST_NAME, DISTRICT_UNMAPPED, PERSONAS, PICK_DISTRICT, SEVERAL_STATES, STATE_LIST_NAME, STATE_UNMAPPED, district_list_v1,
    extraction_config_v1, place_lists, state_list_v1, with_place_lists)

LISTS = place_lists()


# ------------------------------------------------------------------------------------------------ the two lists

def test_both_lists_have_exactly_the_same_36_states_and_the_790_districts():
    states = district_list_v1()["states"]
    assert len(states) == 36 and sum(len(s["districts"]) for s in states.values()) == 790
    assert sorted(state_list_v1()["states"]) == sorted(states)


def test_the_state_list_is_what_every_persona_had_in_its_own_config():
    listed = state_list_v1()
    for persona in PERSONAS:
        field = next(f for f in extraction_config_v1(persona)["fields"] if f["name"] == "state")
        assert field["categories"] == list(listed["states"]) + ["Prefer not to say", "Unmapped", "Invalid response", "Outside India"], persona
        assert ({name: state for state, names in field["aliases"].items() for name in names}
                == {name: state for state, item in listed["states"].items() for name in item.get("other_names", [])}), persona


def test_every_other_district_name_points_at_a_district_of_its_state():
    for state, place in district_list_v1()["states"].items():
        assert set(place.get("other_names", {}).values()) <= set(place["districts"]), state


# ------------------------------------------------------------------------------------------------ in the extraction

def _raw():
    raw = with_place_lists(extraction_config_v1("General Public"))
    raw["fields"] = [f for f in raw["fields"] if f["name"] in ("state", "district")]
    return raw


def _fields(state, district, config=None):
    """
    The stored state and district of one session whose model answered `state` and `district`.
    """
    rows = [{"sequence": 1, "parent_id": None, "question_key": "Q", "message": "Which state and district?", "translated_message": None},
            {"sequence": 2, "parent_id": "p", "question_key": "Q", "message": "my answer", "translated_message": None}]
    entry = lambda value: {"value": value, "raw": "my answer", "confidence": 0.9, "justification": "The respondent said so."}
    answer = json.dumps({"fields": {"state": entry(state), "district": entry(district)}, "pii": {"detected": False, "types": []}})
    run = fx.extract(rows, config or fx.parse_extraction_config(_raw(), LISTS), "{{fields}} {{pii_types}}", "{{conversation}}",
                     lambda prompt: (answer, {}))
    return {f.field_name: f for f in run.result.fields}


@pytest.mark.parametrize("state, district, saved_state, saved_district", [
    ("Bihar", "Patna", "Bihar", "Patna"),
    ("Orissa", "Cuttack", "Odisha", "Kataka"),                             # other names of the lists
    ("UP", "banaras", "Uttar Pradesh", "Varanasi"),
    ("Bihar", "Aurangabad", "Bihar", "Aurangabad"),                        # a district of Bihar, an old name in Maharashtra
    ("Maharashtra", "Chhatrapati Sambhajinagar", "Maharashtra", "Chhatrapati Sambhajinagar"),
    ("Maharashtra", "Aurangabad", "Maharashtra", "Unmapped"),
    ("Himachal Pradesh", "Hamirpur", "Himachal Pradesh", "Hamirpur"),      # a district of two states
    ("Uttar Pradesh", "Hamirpur", "Uttar Pradesh", "Hamirpur"),
    ("Bihar", "Hamirpur", "Bihar", "Unmapped"),
    ("Bihar", "Rohtak", "Bihar", "Unmapped"),                              # a district of another state
    ("Bihar", "Bellary", "Bihar", "Unmapped"),
    ("Bihar", "Patnaa", "Bihar", "Unmapped"),                              # not a name of the list
    ("Unmapped", "Patna", "Unmapped", "Patna"),                            # the state is not known: no limit
    ("Prefer not to say", "Cuttack", "Prefer not to say", "Kataka"),
    ("Bihar", "Prefer not to say", "Bihar", "Prefer not to say"),
    ("Bihar", "Invalid response", "Bihar", "Invalid response"),
    ("Bihar", "Unmapped", "Bihar", "Unmapped"),
    ("Outside India", "Outside India", "Outside India", "Outside India"),
])
def test_what_is_saved(state, district, saved_state, saved_district):
    found = _fields(state, district)
    assert (found["state"].value, found["district"].value) == (saved_state, saved_district)
    assert found["district"].status == ("unmapped" if saved_district in ("Unmapped", "Invalid response") else "extracted")
    assert found["district"].raw_value == "my answer"


def test_every_district_and_other_name_is_saved_as_the_official_name_of_its_state():
    spec = next(f for f in fx.parse_extraction_config(_raw(), LISTS).fields if f.name == "district")
    states = district_list_v1()["states"]
    official = {d for place in states.values() for d in place["districts"]}
    assert set(spec.allowed_by[1]) == set(states)
    for state, place in states.items():
        assert all(fx._canonical(spec, d) == d and d in spec.allowed_by[1][state] for d in place["districts"])
        assert all(fx._canonical(spec, other) == d for other, d in place.get("other_names", {}).items() if other not in official)


def test_a_config_without_the_lists_is_unchanged():
    plain = extraction_config_v1("General Public")
    plain["fields"] = [f for f in plain["fields"] if f["name"] in ("state", "district")]
    found = _fields("Orissa", "Cuttack", config=fx.parse_extraction_config(plain))
    assert (found["state"].value, found["district"].value) == ("Odisha", "Cuttack")


# ------------------------------------------------------------------------------------------------ the config

def _allowed_line(lists, name):
    """The "Allowed values" line of a field in the prompt."""
    lines = fx._render_fields(fx.parse_extraction_config(_raw(), lists)).split("\n")
    return lines[next(n for n, line in enumerate(lines) if f". {name} (" in line) + 1]


@pytest.mark.parametrize("persona", sorted(PERSONAS))
def test_the_prompt_changes_only_in_the_state_line_and_the_district_text(persona):
    """The states come from the list now, so the model reads the same names, sorted by name, with their other names."""
    plain = extraction_config_v1(persona)
    before = fx._render_fields(fx.parse_extraction_config(plain)).split("\n")
    after = fx._render_fields(fx.parse_extraction_config(with_place_lists(extraction_config_v1(persona)), LISTS)).split("\n")
    changed = [n for n, (old, new) in enumerate(zip(before, after)) if old != new]
    state = next(n for n, line in enumerate(before) if ". state (" in line)                # its text, the names, how to recognise them
    district = next(n for n, line in enumerate(before) if ". district (" in line)
    assert len(before) == len(after) and changed == [state, state + 1, state + 2, district, district + 1, district + 2]
    specials = ["Prefer not to say", "Unmapped", "Invalid response", "Outside India"]
    names = lambda line: line.removeprefix("   Allowed values: ").split("; ")
    shown = re.sub(r" \[.*?\]", "", after[state + 1].replace("(state [other names]) ", ""))
    assert names(shown) == sorted(names(before[state + 1])[:-4]) + specials and names(before[state + 1])[-4:] == specials
    delhi = "Delhi = Delhi, New Delhi, NCT of Delhi; 'Delhi/NCR' or 'NCR' when the district is a Delhi district or none is given; "
    # a state that was not said comes from a district or the city they live in, not from any city they name
    assert before[state].count("names a district or a city that belongs to") == 1
    assert after[state] == before[state].replace("a district or a city that", "a district, or the city they live in, that") + SEVERAL_STATES
    unmapped = {f["name"]: f["guidance"]["Unmapped"] for f in plain["fields"] if f["name"] in ("state", "district")}
    assert before[state + 2].count(delhi) == 1
    assert after[state + 2] == before[state + 2].replace(delhi, "").replace(unmapped["state"], STATE_UNMAPPED)
    assert after[district + 2] == before[district + 2].replace(unmapped["district"], DISTRICT_UNMAPPED)
    number, whose = before[district].split(". ")[0], before[district].split("): ", 1)[1].split(" (free text).")[0]
    assert after[district] == f"{number}. district (choose exactly one allowed value): {whose}." + PICK_DISTRICT
    assert after[district + 1] == _allowed_line(LISTS, "district")
    assert "; Odisha [Orissa" in after[state + 1] and "Ballari [Bellary" in after[district + 1]


def test_the_prompt_has_all_790_names_once_under_their_state():
    start, end = "   Allowed values: (state: its districts [other names]) ", "; Prefer not to say; Unmapped; Invalid response; Outside India"
    text = _allowed_line(LISTS, "district")
    assert text.startswith(start) and text.endswith(end)
    text = text.removeprefix(start).removesuffix(end)
    assert sum(len(other.split(", ")) for other in re.findall(r" \[(.*?)\]", text)) == 232
    shown = {part.split(": ")[0]: part.split(": ")[1].split(", ") for part in re.sub(r" \[.*?\]", "", text).split("; ")}
    assert shown == {state: item["districts"] for state, item in district_list_v1()["states"].items()}


def test_the_prompt_is_the_same_text_whatever_the_order_of_the_keys_in_the_config():
    """Postgres stores the keys of a JSON object in its own order."""
    turned = place_lists()
    for raw in turned.values():
        raw["states"] = dict(reversed(raw["states"].items()))
    for item in turned[DISTRICT_LIST_NAME]["states"].values():
        item["other_names"] = dict(reversed(item.get("other_names", {}).items()))
    for name in ("state", "district"):
        assert _allowed_line(turned, name) == _allowed_line(LISTS, name)


def test_the_names_of_the_lists_a_config_calls():
    assert fx.place_list_names(_raw()) == {STATE_LIST_NAME: "state_list", DISTRICT_LIST_NAME: "district_list"}
    assert fx.place_list_names(extraction_config_v1("Youth")) == {}
    assert fx.place_list_names(None) == fx.place_list_names({"fields": ["x"]}) == {}


def _field(raw, name):
    return next(f for f in raw["fields"] if f["name"] == name)


@pytest.mark.parametrize("change, message", [
    (lambda r: _field(r, "state").update(categories=["Unmapped"]), "once in its categories"),
    (lambda r: _field(r, "state").pop("state_list_config"), "does not call that list"),
    (lambda r: _field(r, "state").update(state_list_config="other"), "was not loaded"),
    (lambda r: _field(r, "state").update(multi=True), "single-value"),
    (lambda r: _field(r, "district").update(district_list_config="other"), "was not loaded"),
    (lambda r: _field(r, "district").update(kind="free_text"), "needs a single-value category field"),
    (lambda r: _field(r, "district").update(categories=["Unmapped"]), "once in its categories"),
    (lambda r: _field(r, "district").pop("district_list_config"), "does not call that list"),
    (lambda r: r["fields"].reverse(), "BEFORE this one"),
])
def test_a_wrong_use_of_the_lists_is_rejected(change, message):
    raw = _raw()
    change(raw)
    with pytest.raises(fx.ExtractionConfigError, match=message):
        fx.parse_extraction_config(raw, LISTS)


def test_the_lists_must_be_loaded():
    with pytest.raises(fx.ExtractionConfigError, match="was not loaded"):
        fx.parse_extraction_config(_raw())
