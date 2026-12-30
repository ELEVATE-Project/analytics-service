"""
Parsing and validation of the `translation` config block (feedback_upload config, source google_forms).

The calls go to the TaaS HTTP service (Translation as a Service, docs/translation-service-plan.md), which names the provider and
the model per task. "service" is required and "taas" is the only value:

    {"service": "taas",
     "translation": {"provider": "bhashini", "model": "<model id>"},                  # REQUIRED
     "transliteration": {"provider": "bhashini", "model": "<model id>"},              # REQUIRED
     "glossary": "off" | "flag" | "replace",                                           # optional, default "off"
     "location": {"<question_key>": "translate" | "transliterate"},
     "option_dictionary": {"<language code>": {"<native label>": "<English>"}},
     "romanized_weak": "convert_checked" | "skip",
     "max_attempts": <int, 1 to 4>}

"glossary" is the TaaS glossary mode: the corrections themselves (word lists per language) are kept in TaaS, this block only says
what to do with them. "flag" leaves the text and finishes the answer as needs_review, "replace" swaps the wrong word for the
recorded English term.

The provider and the model of each task are REQUIRED (there is no default in the code: the config says which model runs, and each
submission records the service, the providers and the models in meta_data.translation). The other keys are optional (the
TranslationConfig defaults apply); the block itself must be an object. The language column of the upload is not part of this block:
it is `language.column` in the adapter config.

max_attempts is at most 4 because the manual / sweep retry (app/database/operations.py) only runs while `retry_attempt < 5`:
a larger value would make the `translation_failed` state unreachable or not retryable.
"""
import re
from typing import Any, Dict, Mapping

from app.services.translation.types import (
    GLOSSARY_MODES, LOCATION_TRANSLATE, LOCATION_TRANSLITERATE, SERVICE_TAAS, WEAK_CONVERT_CHECKED, WEAK_SKIP,
    TranslationConfig)

SUPPORTED_SERVICES = (SERVICE_TAAS,)
LOCATION_METHODS = (LOCATION_TRANSLATE, LOCATION_TRANSLITERATE)
WEAK_MODES = (WEAK_CONVERT_CHECKED, WEAK_SKIP)
TAAS_REQUIRED_KEYS = ("translation", "transliteration")           # {"provider", "model"} each
TAAS_TASK_KEYS = ("provider", "model")
KNOWN_KEYS = ("service", "translation", "transliteration", "glossary", "location", "option_dictionary", "romanized_weak",
              "max_attempts")
# what TaaS accepts for a provider (up to 50 characters) and a model (up to 200): letters, digits and . _ / : + -
_TAAS_PROVIDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:+\-]{0,49}$")
_TAAS_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:+\-]{0,199}$")
MIN_MAX_ATTEMPTS = 1
MAX_MAX_ATTEMPTS = 4
_LANGUAGE_CODE_RE = re.compile(r"[a-z]{2,3}")      # used with fullmatch: "$" would let "kn\n" through


def _fail(path: str, message: str) -> None:
    raise ValueError(f"translation config: {path} {message}")


def _check_text(value: Any, path: str) -> None:
    """A non-empty string without leading or trailing whitespace."""
    if not isinstance(value, str):
        _fail(path, f"must be a string, got {type(value).__name__}")
    if value == "" or value.strip() == "":
        _fail(path, "must not be empty")
    if value != value.strip():
        _fail(path, f"must not start or end with whitespace: {value!r}")


def _check_object(value: Any, path: str) -> Mapping:
    if not isinstance(value, dict):
        _fail(path, f"must be an object, got {type(value).__name__}")
    return value


def _check_choice(value: Any, path: str, allowed: tuple) -> None:
    if not isinstance(value, str):
        _fail(path, f"must be a string, got {type(value).__name__}")
    if value not in allowed:
        _fail(path, f"must be one of {', '.join(repr(a) for a in allowed)}, got {value!r}")


def _check_taas_task(value: Any, path: str) -> None:
    """A TaaS task block: exactly {"provider": ..., "model": ...}, both in the form TaaS accepts."""
    task = _check_object(value, path)
    unknown = sorted(str(k) for k in task if k not in TAAS_TASK_KEYS)
    if len(unknown) > 0:
        _fail(path, f"has unknown key(s) {', '.join(repr(k) for k in unknown)}; allowed: {', '.join(TAAS_TASK_KEYS)}")
    missing = [k for k in TAAS_TASK_KEYS if k not in task]
    if len(missing) > 0:
        _fail(path, f"must have {', '.join(repr(k) for k in missing)}")
    for key, pattern, limit in (("provider", _TAAS_PROVIDER_RE, 50), ("model", _TAAS_MODEL_RE, 200)):
        item = task[key]
        if not isinstance(item, str):
            _fail(f"{path}.{key}", f"must be a string, got {type(item).__name__}")
        if item.strip() == "":
            _fail(f"{path}.{key}", "must not be empty")
        if pattern.fullmatch(item) is None:
            _fail(f"{path}.{key}", f"must be letters, digits and . _ / : + - only (up to {limit} characters), got {item!r}")


def _check_tasks(block: Mapping) -> None:
    """Both task blocks are required, each {"provider", "model"}."""
    missing = [k for k in TAAS_REQUIRED_KEYS if k not in block]
    if len(missing) > 0:
        _fail("the block", f"must have {', '.join(repr(k) for k in missing)} (each with a provider and a model)")
    for key in TAAS_REQUIRED_KEYS:
        _check_taas_task(block[key], key)


def validate_translation_config(raw: Any) -> None:
    """Raises ValueError with a precise message when the block is not valid (unknown keys, wrong types, bad values)."""
    block = _check_object(raw, "the block")
    if "service" not in block:
        _fail("the block", f"must have 'service' (one of {', '.join(repr(a) for a in SUPPORTED_SERVICES)}); there is no default")
    _check_choice(block["service"], "service", SUPPORTED_SERVICES)
    unknown = sorted(str(k) for k in block if k not in KNOWN_KEYS)
    if len(unknown) > 0:
        _fail("the block", f"has unknown key(s) {', '.join(repr(k) for k in unknown)}; allowed: {', '.join(KNOWN_KEYS)}")
    _check_tasks(block)
    if "glossary" in block:
        _check_choice(block["glossary"], "glossary", GLOSSARY_MODES)

    if "location" in block:
        location = _check_object(block["location"], "location")
        for question_key, method in location.items():
            _check_text(question_key, "location key")
            _check_choice(method, f"location[{question_key!r}]", LOCATION_METHODS)

    if "option_dictionary" in block:
        dictionary = _check_object(block["option_dictionary"], "option_dictionary")
        for language, labels in dictionary.items():
            if not isinstance(language, str) or _LANGUAGE_CODE_RE.fullmatch(language) is None:
                _fail("option_dictionary", f"has the language key {language!r}; use a lower-case language code such as 'hi' or 'kn'")
            labels = _check_object(labels, f"option_dictionary[{language!r}]")
            for native, english in labels.items():
                _check_text(native, f"option_dictionary[{language!r}] key")
                _check_text(english, f"option_dictionary[{language!r}][{native!r}]")

    if "romanized_weak" in block:
        _check_choice(block["romanized_weak"], "romanized_weak", WEAK_MODES)

    if "max_attempts" in block:
        attempts = block["max_attempts"]
        if isinstance(attempts, bool) or not isinstance(attempts, int):
            _fail("max_attempts", f"must be an integer, got {type(attempts).__name__}")
        if attempts < MIN_MAX_ATTEMPTS or attempts > MAX_MAX_ATTEMPTS:
            _fail("max_attempts", f"must be between {MIN_MAX_ATTEMPTS} and {MAX_MAX_ATTEMPTS}, got {attempts}")


def parse_translation_config(raw: Any) -> TranslationConfig:
    """validate_translation_config + the dataclass."""
    validate_translation_config(raw)
    options: Dict[str, Any] = {
        "service": raw["service"],
        "translation_provider": raw["translation"]["provider"], "translation_model": raw["translation"]["model"],
        "transliteration_provider": raw["transliteration"]["provider"], "transliteration_model": raw["transliteration"]["model"],
    }
    if "glossary" in raw:
        options["glossary"] = raw["glossary"]
    if "location" in raw:
        options["location"] = dict(raw["location"])
    if "option_dictionary" in raw:
        options["option_dictionary"] = {lang: dict(labels) for lang, labels in raw["option_dictionary"].items()}
    if "romanized_weak" in raw:
        options["romanized_weak"] = raw["romanized_weak"]
    if "max_attempts" in raw:
        options["max_attempts"] = raw["max_attempts"]
    return TranslationConfig(**options)
