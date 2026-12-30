"""
Boundary validation of the `translation` config block. Pure tests.
"""
import copy

import pytest

from app.services.translation.config import parse_translation_config, validate_translation_config
from app.services.translation.types import TranslationConfig

TASKS = {
    "service": "taas",
    "translation": {"provider": "test-provider", "model": "test/translation-model-v1"},
    "transliteration": {"provider": "test-provider", "model": "test/transliteration-model-v2"},
}
PARSED_TASKS = dict(
    service="taas", translation_provider="test-provider", translation_model="test/translation-model-v1",
    transliteration_provider="test-provider", transliteration_model="test/transliteration-model-v2")

FULL = {
    **TASKS,
    "location": {"state": "translate", "district": "transliterate"},
    "option_dictionary": {"kn": {"ಇಲ್ಲ": "No"}, "hi": {"नहीं": "No"}},
    "romanized_weak": "skip",
    "max_attempts": 3,
}


def test_full_block_parses_into_the_dataclass():
    config = parse_translation_config(FULL)
    assert config == TranslationConfig(
        **PARSED_TASKS, location={"state": "translate", "district": "transliterate"},
        option_dictionary={"kn": {"ಇಲ್ಲ": "No"}, "hi": {"नहीं": "No"}}, romanized_weak="skip", max_attempts=3)


def test_a_block_with_only_the_service_and_the_tasks_gives_the_defaults():
    assert parse_translation_config(dict(TASKS)) == TranslationConfig(**PARSED_TASKS)


def test_an_empty_block_or_one_missing_a_task_is_refused():
    with pytest.raises(ValueError, match="must have 'service'"):
        validate_translation_config({})
    for key in ("translation", "transliteration"):
        raw = {k: v for k, v in TASKS.items() if k != key}
        with pytest.raises(ValueError, match=f"must have '{key}'"):
            parse_translation_config(raw)


def test_real_world_service_ids_are_accepted():
    for value in ("bhashini/bodhan/Indic-trans-v4", "ai4bharat/indicxlit--cpu-fsv2", "ai4bharat/indictrans-v2-all-gpu--t4"):
        raw = {**TASKS, "translation": {"provider": "bhashini", "model": value}}
        assert parse_translation_config(raw).translation_model == value


def test_parsed_config_does_not_alias_the_raw_block():
    raw = copy.deepcopy(FULL)
    config = parse_translation_config(raw)
    raw["location"]["state"] = "transliterate"
    raw["option_dictionary"]["kn"]["ಇಲ್ಲ"] = "Changed"
    assert config.location["state"] == "translate" and config.option_dictionary["kn"]["ಇಲ್ಲ"] == "No"


def test_only_the_documented_keys_are_accepted():  # CHANGED (was test_plan_spelling_is_accepted: the alternative spellings are gone)
    validate_translation_config({**TASKS, "romanized_weak": "convert_checked", "max_attempts": 4})
    assert parse_translation_config({**TASKS, "romanized_weak": "skip"}).romanized_weak == "skip"


def test_max_attempts_default_is_three_and_one_to_four_is_valid():
    assert TranslationConfig().max_attempts == 3 and parse_translation_config(dict(TASKS)).max_attempts == 3
    for n in (1, 2, 3, 4):
        assert parse_translation_config({**TASKS, "max_attempts": n}).max_attempts == n


def mutated(**changes):
    raw = copy.deepcopy(FULL)
    raw.update(changes)
    return raw


BAD = [
    ("not an object", [], "the block must be an object, got list"),
    ("none", None, "the block must be an object, got NoneType"),
    ("string", "taas", "the block must be an object, got str"),
    ("unknown key", mutated(retries=3), "unknown key(s) 'retries'"),
    ("service type", mutated(service=1), "service must be a string"),
    ("service value", mutated(service="google"), "service must be one of 'taas'"),
    ("service removed", mutated(service="bhashini"), "service must be one of 'taas', got 'bhashini'"),
    ("service missing", {k: v for k, v in FULL.items() if k != "service"}, "must have 'service'"),
    ("service empty", mutated(service=""), "service must be one of"),
    ("location type", mutated(location=[]), "location must be an object"),
    ("location null", mutated(location=None), "location must be an object"),
    ("location method", mutated(location={"state": "spell"}), "location['state'] must be one of 'translate', 'transliterate'"),
    ("location method type", mutated(location={"state": 3}), "location['state'] must be a string"),
    ("location key empty", mutated(location={"": "translate"}), "location key must not be empty"),
    ("location key blank", mutated(location={"  ": "translate"}), "location key must not be empty"),
    ("dictionary type", mutated(option_dictionary=[]), "option_dictionary must be an object"),
    ("dictionary language", mutated(option_dictionary={"Kannada": {"a": "b"}}), "the language key 'Kannada'"),
    ("dictionary language empty", mutated(option_dictionary={"": {"a": "b"}}), "the language key ''"),
    ("dictionary labels type", mutated(option_dictionary={"kn": ["a"]}), "option_dictionary['kn'] must be an object"),
    ("dictionary english empty", mutated(option_dictionary={"kn": {"ಇಲ್ಲ": ""}}), "must not be empty"),
    ("dictionary english blank", mutated(option_dictionary={"kn": {"ಇಲ್ಲ": " "}}), "must not be empty"),
    ("dictionary english type", mutated(option_dictionary={"kn": {"ಇಲ್ಲ": None}}), "must be a string, got NoneType"),
    ("dictionary native empty", mutated(option_dictionary={"kn": {"": "No"}}), "key must not be empty"),
    ("dictionary native padded", mutated(option_dictionary={"kn": {" ಇಲ್ಲ": "No"}}), "must not start or end with whitespace"),
    ("weak value", mutated(romanized_weak="always"), "romanized_weak must be one of 'convert_checked', 'skip'"),
    ("weak type", mutated(romanized_weak=True), "romanized_weak must be a string"),
    ("romanized object is gone", {**TASKS, "romanized": {"weak": "skip"}}, "unknown key(s) 'romanized'"),  # CHANGED
    ("romanized object with both", mutated(romanized={"weak": "skip"}), "unknown key(s) 'romanized'"),  # CHANGED
    ("attempts zero", mutated(max_attempts=0), "max_attempts must be between 1 and 4, got 0"),  # CHANGED
    ("attempts negative", mutated(max_attempts=-2), "max_attempts must be between 1 and 4"),  # CHANGED
    ("attempts five", mutated(max_attempts=5), "max_attempts must be between 1 and 4, got 5"),
    ("attempts large", mutated(max_attempts=50), "max_attempts must be between 1 and 4, got 50"),
    ("attempts string", mutated(max_attempts="3"), "max_attempts must be an integer, got str"),
    ("attempts float", mutated(max_attempts=2.0), "max_attempts must be an integer, got float"),
    ("attempts bool", mutated(max_attempts=True), "max_attempts must be an integer, got bool"),
    ("attempts null", mutated(max_attempts=None), "max_attempts must be an integer, got NoneType"),
    ("language column is not a key here", {**TASKS, "language_column": "Language"}, "unknown key(s) 'language_column'"),  # CHANGED
]


@pytest.mark.parametrize("raw, message", [(raw, message) for _name, raw, message in BAD], ids=[name for name, _r, _m in BAD])
def test_bad_blocks_are_rejected_with_a_precise_message(raw, message):
    with pytest.raises(ValueError) as err:
        validate_translation_config(raw)
    assert message in str(err.value)
    assert str(err.value).startswith("translation config: ")
    with pytest.raises(ValueError):
        parse_translation_config(raw)


def test_falsy_but_valid_values_are_not_mistaken_for_missing():
    # an empty object is a valid location / dictionary: nothing configured, nothing rejected
    validate_translation_config({**TASKS, "location": {}, "option_dictionary": {}})
    assert parse_translation_config({**TASKS, "location": {}, "option_dictionary": {"kn": {}}}).option_dictionary == {"kn": {}}


def test_a_language_key_or_a_provider_or_model_with_a_trailing_newline_is_refused():
    base = {"service": "taas", "translation": {"provider": "bhashini", "model": "m"},
            "transliteration": {"provider": "bhashini", "model": "m"}}
    for bad in ({"option_dictionary": {"kn\n": {"ಇಲ್ಲ": "No"}}},
                {"translation": {"provider": "bhashini\n", "model": "m"}},
                {"translation": {"provider": "bhashini", "model": "m\n"}}):
        with pytest.raises(ValueError):
            validate_translation_config({**base, **bad})
    validate_translation_config({**base, "option_dictionary": {"kn": {"ಇಲ್ಲ": "No"}}})      # the valid key still passes
