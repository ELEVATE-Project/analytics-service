"""
The `translation` block with service "taas" (providers and models per task) and the TAAS_* settings. Synthetic data only.
Unit tests: no database, no network.
"""
import copy

import pytest

from app.config import Settings, settings
from app.services.feedback_config_validation import config_setting_problems, validate_feedback_config_keys
from app.services.translation import parse_translation_config, validate_translation_config
from app.services.translation.types import SERVICE_TAAS
from seed_support import gforms_config_v1

TAAS = {
    "service": "taas",
    "translation": {"provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4"},
    "transliteration": {"provider": "bhashini", "model": "ai4bharat/indicxlit--cpu-fsv2"},
}
OLD_BHASHINI_KEYS = {"translation_model": "a/b", "transliteration_model": "c/d"}     # the removed in-process service


def _block(**changes):
    block = copy.deepcopy(TAAS)
    for key, value in changes.items():
        if value is None:
            block.pop(key, None)
        else:
            block[key] = value
    return block


# ------------------------------------------------------------------------------------------------ the block

def test_a_taas_block_parses_into_providers_and_models_with_the_same_other_defaults():
    config = parse_translation_config(TAAS)
    assert config.service == SERVICE_TAAS
    assert (config.translation_provider, config.translation_model) == ("bhashini", "bhashini/bodhan/Indic-trans-v4")
    assert (config.transliteration_provider, config.transliteration_model) == ("bhashini", "ai4bharat/indicxlit--cpu-fsv2")
    assert config.max_attempts == 3 and config.romanized_weak == "convert_checked" and dict(config.location) == {}


def test_the_optional_keys_work_the_same_with_taas():
    config = parse_translation_config({**TAAS, "max_attempts": 2, "romanized_weak": "skip", "location": {"Q1": "translate"},
                                       "option_dictionary": {"kn": {"ಹೌದು": "Yes"}}})
    assert config.max_attempts == 2 and config.romanized_weak == "skip" and dict(config.location) == {"Q1": "translate"}
    assert config.option_dictionary == {"kn": {"ಹೌದು": "Yes"}}


def test_a_block_of_the_removed_bhashini_service_is_refused_not_translated_or_defaulted():
    with pytest.raises(ValueError, match="must have 'service'"):
        validate_translation_config(dict(OLD_BHASHINI_KEYS))
    with pytest.raises(ValueError, match="service must be one of 'taas', got 'bhashini'"):
        validate_translation_config({"service": "bhashini", **OLD_BHASHINI_KEYS})
    with pytest.raises(ValueError, match="unknown key.*'translation_model'"):
        validate_translation_config({**TAAS, **OLD_BHASHINI_KEYS})


def test_a_block_without_a_service_is_refused_there_is_no_default():
    block = _block(service=None)
    with pytest.raises(ValueError, match="must have 'service'"):
        validate_translation_config(block)
    with pytest.raises(ValueError, match="must have 'service'"):
        parse_translation_config(block)


@pytest.mark.parametrize("block,match", [
    (_block(translation=None), "must have 'translation'"),
    (_block(transliteration=None), "must have 'transliteration'"),
    ({"service": "taas"}, "must have 'translation', 'transliteration'"),
    (_block(translation="x"), "translation must be an object"),
    (_block(translation={"provider": "bhashini"}), "translation must have 'model'"),
    (_block(translation={"model": "m"}), "translation must have 'provider'"),
    (_block(translation={"provider": "bhashini", "model": "m", "extra": 1}), "unknown key"),
    (_block(translation={"provider": 5, "model": "m"}), "translation.provider must be a string"),
    (_block(translation={"provider": " ", "model": "m"}), "translation.provider must not be empty"),
    (_block(translation={"provider": "has space", "model": "m"}), "translation.provider must be letters"),
    (_block(translation={"provider": "p" * 51, "model": "m"}), "up to 50 characters"),
    (_block(transliteration={"provider": "p", "model": "m m"}), "transliteration.model must be letters"),
    (_block(transliteration={"provider": "p", "model": "m" * 201}), "up to 200 characters"),
    (_block(transliteration={"provider": "p", "model": None}), "transliteration.model must be a string"),
])
def test_a_bad_taas_block_is_refused_with_the_path(block, match):
    with pytest.raises(ValueError, match=match):
        validate_translation_config(block)


def test_taas_is_the_only_service_value():
    for value in ("google", "bhashini", "", 1):
        with pytest.raises(ValueError, match="service must be"):
            validate_translation_config({**TAAS, "service": value})


def test_a_taas_model_may_use_the_characters_taas_accepts():
    parse_translation_config(_block(translation={"provider": "google", "model": "general/nmt"},
                                    transliteration={"provider": "p:1", "model": "a+b:c.d_e-f/g"}))


def test_the_persona_validator_accepts_a_taas_block_and_refuses_a_bad_one():
    config = copy.deepcopy(gforms_config_v1("Youth"))
    config["translation"] = copy.deepcopy(TAAS)
    validate_feedback_config_keys(config)
    assert "translation" not in config_setting_problems(config)
    config["translation"]["translation"]["provider"] = ""
    with pytest.raises(ValueError, match="translation.provider"):
        validate_feedback_config_keys(config)
    assert "translation" in config_setting_problems(config)


# ------------------------------------------------------------------------------------------------ the glossary mode

def test_the_glossary_mode_defaults_to_off_and_takes_flag_and_replace():
    assert parse_translation_config(TAAS).glossary == "off"
    for mode in ("off", "flag", "replace"):
        assert parse_translation_config({**TAAS, "glossary": mode}).glossary == mode


@pytest.mark.parametrize("value,match", [
    ("on", "must be one of 'off', 'flag', 'replace'"), ("", "must be one of"), ("Flag", "must be one of"),
    (True, "must be a string, got bool"), (None, "must be a string, got NoneType"), (["flag"], "must be a string, got list"),
])
def test_a_bad_glossary_mode_is_refused(value, match):
    with pytest.raises(ValueError, match=match):
        validate_translation_config({**TAAS, "glossary": value})


def test_the_persona_validator_checks_the_glossary_mode():
    config = copy.deepcopy(gforms_config_v1("Youth"))
    config["translation"] = {**copy.deepcopy(TAAS), "glossary": "replace"}
    validate_feedback_config_keys(config)
    config["translation"]["glossary"] = "maybe"
    with pytest.raises(ValueError, match="glossary"):
        validate_feedback_config_keys(config)
    assert "translation" in config_setting_problems(config)


# ------------------------------------------------------------------------------------------------ the settings

def test_the_in_process_bhashini_settings_are_gone():
    for name in ("BHASHINI_TOKEN", "BHASHINI_URL", "BHASHINI_TIMEOUT_SECONDS", "BHASHINI_MAX_RETRIES", "BHASHINI_MAX_BATCH_SIZE"):
        assert name not in Settings.model_fields


def test_taas_settings_default_to_not_configured_and_the_token_is_a_secret(monkeypatch):
    for name in ("TAAS_URL", "TAAS_TOKEN", "TAAS_TENANT_ID", "TAAS_TIMEOUT_SECONDS", "TAAS_MAX_RETRIES", "TAAS_MAX_BATCH_SIZE"):
        monkeypatch.delenv(name, raising=False)
    defaults = Settings(_env_file=None)         # not the developer's own .env: this is about the defaults in the code
    token_is_empty = defaults.TAAS_TOKEN.get_secret_value() == ""      # a boolean, so a failure never prints a token
    assert defaults.TAAS_URL == "" and defaults.TAAS_TENANT_ID == "" and token_is_empty
    assert defaults.TAAS_TIMEOUT_SECONDS > 120 and defaults.TAAS_MAX_RETRIES >= 0 and 1 <= defaults.TAAS_MAX_BATCH_SIZE <= 200
    marker = "svc_marker-token-xyz"
    built = Settings(_env_file=None, TAAS_TOKEN=marker)
    assert built.TAAS_TOKEN.get_secret_value() == marker
    assert marker not in repr(built) and marker not in str(built.TAAS_TOKEN) and marker not in repr(built.TAAS_TOKEN)


@pytest.mark.parametrize("value", ["https://taas.example.org", "http://localhost:8000", "http://127.0.0.1:8001", "http://[::1]:8000",
                                   "https://taas:8000", "https://h/base"])
def test_a_good_taas_url_is_accepted(value):
    assert Settings(TAAS_URL=value).TAAS_URL == value


@pytest.mark.parametrize("value", ["http://taas:8000", "http://taas.example.org", "http://10.0.0.5:8000", "http://host.docker.internal:8001"])
def test_plaintext_http_to_another_host_needs_the_explicit_opt_in(value):
    with pytest.raises(ValueError, match="TAAS_ALLOW_INSECURE_HTTP"):
        Settings(TAAS_URL=value)
    assert Settings(TAAS_URL=value, TAAS_ALLOW_INSECURE_HTTP=True).TAAS_URL == value
    assert Settings(TAAS_URL=value.replace("http://", "https://", 1)).TAAS_URL.startswith("https://")


def test_the_insecure_http_opt_in_is_off_by_default():
    assert Settings(_env_file=None).TAAS_ALLOW_INSECURE_HTTP is False


@pytest.mark.parametrize("kwargs", [
    dict(TAAS_TIMEOUT_SECONDS=150, TAAS_MAX_RETRIES=2, TAAS_MAX_BATCH_SIZE=1),         # 160 requests of up to 456 s
    dict(TAAS_TIMEOUT_SECONDS=600, TAAS_MAX_RETRIES=5, TAAS_MAX_BATCH_SIZE=10),
])
def test_a_request_plan_that_cannot_fit_the_activity_deadline_is_refused_at_startup(kwargs):
    with pytest.raises(ValueError, match="TAAS_MAX_BATCH_SIZE"):
        Settings(_env_file=None, **kwargs)


@pytest.mark.parametrize("kwargs", [
    dict(),                                                                             # the defaults: about 30 minutes
    dict(TAAS_TIMEOUT_SECONDS=600, TAAS_MAX_RETRIES=5, TAAS_MAX_BATCH_SIZE=100),        # the largest timeout and retries, default batch: 14,524 s
    dict(TAAS_TIMEOUT_SECONDS=150, TAAS_MAX_RETRIES=2, TAAS_MAX_BATCH_SIZE=10),
])
def test_a_request_plan_that_fits_is_accepted(kwargs):
    from app.services.taas_budget import BUDGET_MAX_SECONDS, worst_case_translation_seconds
    built = Settings(_env_file=None, **kwargs)
    assert worst_case_translation_seconds(built.TAAS_TIMEOUT_SECONDS, built.TAAS_MAX_RETRIES, built.TAAS_MAX_BATCH_SIZE) <= BUDGET_MAX_SECONDS


@pytest.mark.parametrize("host, expected", [
    ("localhost", True), ("LOCALHOST", True), ("a.localhost", True), ("127.0.0.1", True), ("127.9.9.9", True), ("::1", True),
    ("[::1]", True), ("taas", False), ("localhost.example.org", False), ("10.0.0.5", False), ("0.0.0.0", False), ("", False), (None, False),
])
def test_loopback_hosts(host, expected):
    from app.services.loopback import is_loopback_host
    assert is_loopback_host(host) is expected


@pytest.mark.parametrize("value", ["ftp://x", "taas.example.org", "http://", "https://u:p@h", "https://h/?a=1", "https://h/#x",
                                   "https://h:99999", " https://h", "https://h "])
def test_a_bad_taas_url_is_refused_without_echoing_a_secret(value):
    with pytest.raises(ValueError) as caught:
        Settings(TAAS_URL=value)
    assert "TAAS_URL" in str(caught.value) and "u:p" not in str(caught.value).replace("credentials", "")


@pytest.mark.parametrize("name,value", [
    ("TAAS_TIMEOUT_SECONDS", 0), ("TAAS_TIMEOUT_SECONDS", -1), ("TAAS_TIMEOUT_SECONDS", float("inf")),
    ("TAAS_TIMEOUT_SECONDS", float("nan")), ("TAAS_MAX_RETRIES", -1), ("TAAS_MAX_BATCH_SIZE", 0),
    ("TAAS_TENANT_ID", " mitra"),
    ("TAAS_TIMEOUT_SECONDS", 601), ("TAAS_MAX_RETRIES", 6), ("TAAS_MAX_BATCH_SIZE", 201),
])
def test_a_bad_taas_number_or_tenant_is_refused(name, value):
    with pytest.raises(ValueError, match=name):
        Settings(**{name: value})


def test_the_running_settings_object_has_the_taas_fields():
    for name in ("TAAS_URL", "TAAS_TOKEN", "TAAS_TENANT_ID", "TAAS_TIMEOUT_SECONDS", "TAAS_MAX_RETRIES", "TAAS_MAX_BATCH_SIZE"):
        assert hasattr(settings, name)


def test_the_largest_allowed_taas_numbers_are_accepted():
    settings = Settings(TAAS_TIMEOUT_SECONDS=600, TAAS_MAX_RETRIES=5, TAAS_MAX_BATCH_SIZE=200)
    assert (settings.TAAS_TIMEOUT_SECONDS, settings.TAAS_MAX_RETRIES, settings.TAAS_MAX_BATCH_SIZE) == (600, 5, 200)
