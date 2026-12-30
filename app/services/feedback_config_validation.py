"""
Pure validators (no I/O) for the settings that live in a feedback persona's upload config
(config_version.config of a `feedback_upload` config), because every feedback bot can have a different input
structure and .env must not carry things that change:

    "max_csv_upload_bytes": 104857600                       positive int; the size cap of one upload
    "ingestion_schema":     {"create": {...}, "update": {...}, "delete": {...}}   required / optional event paths
    "process_steps":        [{"name": "feedback_metadata_extraction"}]          steps run after ingestion
    "expect_stages":        ["AGE_IDENTIFICATION", ...]          OPTIONAL; report-only (never skips a session)
    "translation":          {...}                                OPTIONAL, wide_form (Google Forms) only; the settings of
                            the feedback_translation step. A config that lists that step MUST carry the block (with the two
                            required TaaS providers and models for translation and transliteration) and must list the step BEFORE feedback_metadata_extraction; a block
                            without the step is allowed (the step is simply not run).

Each validator returns the checked value and raises ValueError with a message that names the key, so a bad config
is rejected at the point of use with a clear reason (never silently replaced by a default). The seed is seed_config.sql and the
defaults are in app/services/feedback_constants.py; `python tools/feedback_config.py` shows / migrates / changes them.
"""
from typing import Any, Dict, List, Optional

from app.services.feedback_adapter_config import (
    CONFIG_KEY_COLUMN_MAP,
    CONFIG_KEY_COMPLETION_MAP,
    CONFIG_KEY_TRANSLATION,
    validate_adapter,
    validate_column_map,
    validate_completion_map,
)
from app.services.feedback_extraction_constants import MAX_LLM_TIMEOUT_SECONDS
from app.services.translation.config import validate_translation_config
from app.services.feedback_constants import (
    ADAPTER_WIDE_FORM,
    CONFIG_KEY_ADAPTER,
    CONFIG_KEY_EXPECT_STAGES,
    CONFIG_KEY_INGESTION_SCHEMA,
    CONFIG_KEY_MAX_CSV_UPLOAD_BYTES,
    CONFIG_KEY_PROCESS_STEPS,
    FEEDBACK_METADATA_EXTRACTION_STEP,
    MAX_UPLOAD_REQUEST_BYTES,
    REQUIRED_FEEDBACK_CONFIG_KEYS,
)

# Paths every feedback ingestion schema must require: the consumer cannot find the persona's config, stamp the
# version or store the session without them, and the ingest (app/database/operations.py) reads or rejects a missing
# submissionType, sessionId, data.completionStatus (a session is COMPLETED or IN_PROGRESS) and data.submissionDate
# (a missing one would silently become "now" and stamp the wrong questionnaire version). A config may require more,
# never fewer. (eventType is not here: the consumer reads a missing eventType as "create".)
MINIMUM_CREATE_REQUIRED = (
    "submissionId", "submissionType", "sessionId", "tenantCode", "tags.programId", "data.source",
    "data.sessionType", "data.questionnaireVersion", "data.completionStatus", "data.submissionDate",
    "data.messages",
)

# A wide_form (Google Forms) response may have no timestamp at all (a blank cell, no Timestamp column): its
# data.submissionDate is then null and the load time is stored. A wide_form config therefore MAY leave these paths out
# of create.required (it may still list them). conversation_rows keeps the full list.
OPTIONAL_CREATE_REQUIRED_WIDE_FORM = ("data.submissionDate",)

# A delete event is matched by these two (a delete carries no persona).
MINIMUM_DELETE_REQUIRED = ("submissionId", "tenantCode")

# Upper bound of max_csv_upload_bytes: the ceiling of one upload REQUEST (feedback_constants.MAX_UPLOAD_REQUEST_BYTES,
# 512 MiB, enforced by the upload route before the body is read). A larger per-persona cap could never be reached, so
# the config is refused instead of promising it, and `file.read(cap + 1)` stays bounded.
MAX_CSV_UPLOAD_BYTES_LIMIT = MAX_UPLOAD_REQUEST_BYTES

# The step names the workflow (app/temporal/workflows.py) can run for a FEEDBACK submission. A name outside this
# registry makes every later submission of the persona fail in the workflow with "Unsupported step name", so the
# validator refuses it when it is written. The workflow's branch for a feedback step is expected to use this same
# constant (one place to add the next step).
FEEDBACK_TRANSLATION_STEP = "feedback_translation"
FEEDBACK_PROCESS_STEP_NAMES = (FEEDBACK_TRANSLATION_STEP, FEEDBACK_METADATA_EXTRACTION_STEP)

_STEP_KEYS = ("name", "columns", "llm_model", "max_tokens", "llm_timeout_seconds")


def _is_int(value: Any) -> bool:
    """A real int; bool is an int subclass in Python, so it is excluded explicitly."""
    return isinstance(value, int) and not isinstance(value, bool)


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and len(value.strip()) > 0


def validate_max_csv_upload_bytes(value: Any) -> int:
    if not _is_int(value) or value <= 0:
        raise ValueError(
            f"Feedback config '{CONFIG_KEY_MAX_CSV_UPLOAD_BYTES}' must be a positive integer (bytes), got {value!r}"
        )
    if value > MAX_CSV_UPLOAD_BYTES_LIMIT:
        raise ValueError(
            f"Feedback config '{CONFIG_KEY_MAX_CSV_UPLOAD_BYTES}' must be at most {MAX_CSV_UPLOAD_BYTES_LIMIT} bytes "
            f"(the upload request ceiling), got {value!r}"
        )
    return value


def validate_ingestion_schema_config(value: Any, adapter: Optional[str] = None) -> Dict[str, Any]:
    """The same structure the story/discussion schemas have: create / update / delete sections. `adapter` (the
    config's adapter, when the caller knows it) relaxes MINIMUM_CREATE_REQUIRED for wide_form only
    (OPTIONAL_CREATE_REQUIRED_WIDE_FORM); without it, or for any other adapter, the full minimum applies."""
    key = CONFIG_KEY_INGESTION_SCHEMA
    if not isinstance(value, dict) or not {"create", "update", "delete"} <= value.keys():
        raise ValueError(f"Feedback config '{key}' must be an object with 'create', 'update' and 'delete' sections")
    for section_name in ("create", "update", "delete"):
        section = value[section_name]
        if not isinstance(section, dict):
            raise ValueError(f"Feedback config '{key}.{section_name}' must be an object, got {type(section).__name__}")
        for list_field in ("required", "optional"):
            if list_field in section:
                items = section[list_field]
                if not isinstance(items, list) or not all(_non_empty_str(item) for item in items):
                    raise ValueError(
                        f"Feedback config '{key}.{section_name}.{list_field}' must be a list of non-empty strings"
                    )
        if "newValuesNoEmpty" in section and not isinstance(section["newValuesNoEmpty"], bool):
            raise ValueError(f"Feedback config '{key}.{section_name}.newValuesNoEmpty' must be a boolean")
    if "required" not in value["create"]:
        raise ValueError(f"Feedback config '{key}.create' needs a 'required' list")
    relaxed = OPTIONAL_CREATE_REQUIRED_WIDE_FORM if adapter == ADAPTER_WIDE_FORM else ()
    missing = [path for path in MINIMUM_CREATE_REQUIRED
               if path not in relaxed and path not in value["create"]["required"]]
    if len(missing) > 0:
        raise ValueError(f"Feedback config '{key}.create.required' must include: {', '.join(missing)}")
    if "required" not in value["delete"]:
        raise ValueError(f"Feedback config '{key}.delete' needs a 'required' list")
    missing = [path for path in MINIMUM_DELETE_REQUIRED if path not in value["delete"]["required"]]
    if len(missing) > 0:
        raise ValueError(f"Feedback config '{key}.delete.required' must include: {', '.join(missing)}")
    return value


def validate_process_steps(value: Any) -> List[Dict[str, Any]]:
    """Same format as PROCESS_CONFIG_STORY: a list of {"name", optional "columns", llm_model, max_tokens,
    llm_timeout_seconds}. An empty list is valid (a submission is then marked success at ingestion). The checks match
    what the runtime accepts: the name must be in FEEDBACK_PROCESS_STEP_NAMES and unique (the workflow keys its prior
    results by name), max_tokens and llm_timeout_seconds are whole numbers (resolve_llm_settings rejects anything
    else) and the timeout is at most MAX_LLM_TIMEOUT_SECONDS (the workflow derives the activity's timeout from it)."""
    key = CONFIG_KEY_PROCESS_STEPS
    if not isinstance(value, list):
        raise ValueError(f"Feedback config '{key}' must be a list of steps, got {type(value).__name__}")
    seen_names: Dict[str, int] = {}
    for position, step in enumerate(value):
        label = f"Feedback config '{key}[{position}]'"
        if not isinstance(step, dict):
            raise ValueError(f"{label} must be an object, got {type(step).__name__}")
        if not _non_empty_str(step.get("name")):
            raise ValueError(f"{label} needs a non-empty string 'name'")
        if step["name"] not in FEEDBACK_PROCESS_STEP_NAMES:
            raise ValueError(
                f"{label} has the unsupported step name {step['name']!r} "
                f"(supported: {', '.join(FEEDBACK_PROCESS_STEP_NAMES)})"
            )
        if step["name"] in seen_names:
            raise ValueError(
                f"{label} repeats the step name {step['name']!r} (first used at [{seen_names[step['name']]}]); "
                "a step runs once per submission"
            )
        seen_names[step["name"]] = position
        unknown = sorted(k for k in step if k not in _STEP_KEYS)
        if len(unknown) > 0:
            raise ValueError(f"{label} has unknown key(s): {', '.join(unknown)} (allowed: {', '.join(_STEP_KEYS)})")
        if "columns" in step:
            columns = step["columns"]
            if not isinstance(columns, list) or not all(_non_empty_str(c) for c in columns):
                raise ValueError(f"{label}.columns must be a list of non-empty strings")
        if "llm_model" in step and not _non_empty_str(step["llm_model"]):
            raise ValueError(f"{label}.llm_model must be a non-empty string")
        if "max_tokens" in step and (not _is_int(step["max_tokens"]) or step["max_tokens"] <= 0):
            raise ValueError(f"{label}.max_tokens must be a positive integer")
        if "llm_timeout_seconds" in step:
            timeout = step["llm_timeout_seconds"]
            if not _is_int(timeout) or timeout <= 0:
                raise ValueError(f"{label}.llm_timeout_seconds must be a positive integer (seconds)")
            if timeout > MAX_LLM_TIMEOUT_SECONDS:
                raise ValueError(
                    f"{label}.llm_timeout_seconds must be at most {MAX_LLM_TIMEOUT_SECONDS} seconds (the workflow "
                    f"derives the step's activity timeout from it and caps that), got {timeout}"
                )
    return value


def validate_expect_stages(value: Any) -> List[str]:
    """Optional list of stage names an upload expects (report-only): non-empty, unique strings."""
    key = CONFIG_KEY_EXPECT_STAGES
    if not isinstance(value, list) or not all(_non_empty_str(item) for item in value):
        raise ValueError(f"Feedback config '{key}' must be a list of non-empty strings")
    if len(set(value)) != len(value):
        raise ValueError(f"Feedback config '{key}' must not repeat a stage name")
    return value


def validate_translation_block(value: Any) -> Dict[str, Any]:
    """The optional `translation` block: an object with the service and the two required provider + model tasks, validated by the translation
    engine's own validator (unknown keys, wrong types, bad values raise ValueError there)."""
    if not isinstance(value, dict):
        raise ValueError(f"Feedback config '{CONFIG_KEY_TRANSLATION}' must be an object, got {type(value).__name__}")
    try:
        validate_translation_config(value)
    except ValueError as exc:
        raise ValueError(f"Feedback config '{CONFIG_KEY_TRANSLATION}' is invalid: {exc}") from None
    return value


def _header_key(header: Any) -> str:
    """A header compared the way a person reads it: whitespace collapsed, case ignored."""
    return " ".join(str(header).split()).casefold()


def _check_translation_against_forms(config: Dict[str, Any]) -> None:
    """
    Cross-checks of a present `translation` block against the config's own `forms` (a typo here would silently change
    how an answer is handled): every `location` key must be the question_key of at least one question of some form, and
    `language.column` (the Language column, which is not a question) must not be listed among the questions' headers.
    A config without a usable `forms` object is left to the adapter's own validation. Raises ValueError.
    """
    forms = config.get("forms")
    if not isinstance(forms, dict):
        return
    questions = [q for form in forms.values() if isinstance(form, dict) and isinstance(form.get("questions"), list)
                 for q in form["questions"] if isinstance(q, dict)]
    block = config[CONFIG_KEY_TRANSLATION]
    location = block.get("location")
    if isinstance(location, dict):
        known = {q["question_key"] for q in questions if isinstance(q.get("question_key"), str)}
        unknown = sorted(str(k) for k in location if k not in known)
        if len(unknown) > 0:
            raise ValueError(
                f"Feedback config '{CONFIG_KEY_TRANSLATION}' location names question_key(s) "
                f"{', '.join(repr(k) for k in unknown)} that no question of the config's forms has")
    language = config.get("language")
    column = language.get("column") if isinstance(language, dict) else None
    if isinstance(column, str):
        # compared the way the upload reads the file: the adapter reduces a bilingual header to its English text, so
        # "भाषा / Language" IS the Language column and would silently drop the question that lists it
        from app.api.services.feedback_gforms import normalise_header      # at call time: the upload module imports this one's package
        wanted = _header_key(normalise_header(column))
        for q in questions:
            headers = q.get("headers")
            if isinstance(headers, list) and any(isinstance(h, str) and _header_key(normalise_header(h)) == wanted for h in headers):
                raise ValueError(
                    f"Feedback config language.column {column!r} is also a header of the question "
                    f"{q.get('question_key')!r}: the Language column is not a question; remove it from the forms")


def validate_translation_setup(config: Dict[str, Any]) -> None:
    """
    The checks that need the whole config: a `translation` block, when present, is valid; a config that lists the
    feedback_translation step carries the block (with its two required model ids); when both steps are listed feedback_translation comes
    BEFORE feedback_metadata_extraction (extraction must never see untranslated text). A block without the step is
    allowed. An invalid process_steps list is left to validate_process_steps. Raises ValueError.
    """
    has_block = CONFIG_KEY_TRANSLATION in config
    if has_block:
        validate_translation_block(config[CONFIG_KEY_TRANSLATION])
    steps = config.get(CONFIG_KEY_PROCESS_STEPS)
    if not isinstance(steps, list):
        return
    names = [step.get("name") for step in steps if isinstance(step, dict)]
    if has_block:
        _check_translation_against_forms(config)
    if FEEDBACK_TRANSLATION_STEP not in names:
        return
    if not has_block:
        raise ValueError(
            f"Feedback config lists the '{FEEDBACK_TRANSLATION_STEP}' step but has no '{CONFIG_KEY_TRANSLATION}' block "
            f"(add one; {{}} keeps every default). Only a wide_form (Google Forms) config can carry it"
        )
    if FEEDBACK_METADATA_EXTRACTION_STEP in names and names.index(FEEDBACK_TRANSLATION_STEP) > names.index(
            FEEDBACK_METADATA_EXTRACTION_STEP):
        raise ValueError(
            f"Feedback config '{CONFIG_KEY_PROCESS_STEPS}': '{FEEDBACK_TRANSLATION_STEP}' must be listed before "
            f"'{FEEDBACK_METADATA_EXTRACTION_STEP}' (extraction must run on the translated text)"
        )


_VALIDATORS = {
    CONFIG_KEY_ADAPTER: validate_adapter,  # owned by app/services/feedback_adapter_config.py; only delegated to here
    CONFIG_KEY_MAX_CSV_UPLOAD_BYTES: validate_max_csv_upload_bytes,
    CONFIG_KEY_INGESTION_SCHEMA: validate_ingestion_schema_config,
    CONFIG_KEY_PROCESS_STEPS: validate_process_steps,
    CONFIG_KEY_EXPECT_STAGES: validate_expect_stages,
    # optional, owned by app/services/feedback_adapter_config.py; only delegated to here so `set` can change them
    CONFIG_KEY_COLUMN_MAP: validate_column_map,
    CONFIG_KEY_COMPLETION_MAP: validate_completion_map,
    CONFIG_KEY_TRANSLATION: validate_translation_block,
}


def validate_config_value(key: str, value: Any) -> Any:
    """Validate one of the four keys by name. Raises ValueError (also for an unknown key)."""
    validator = _VALIDATORS.get(key)
    if validator is None:
        raise ValueError(f"'{key}' is not one of: {', '.join(_VALIDATORS)}")
    return validator(value)


# Settings this module can validate and the `set` tool can change (`adapter` is delegated to its owner,
# app/services/feedback_adapter_config.py). A required key outside it is only checked for presence here.
SETTABLE_CONFIG_KEYS = tuple(_VALIDATORS)


def validate_feedback_config_keys(config: Dict[str, Any]) -> None:
    """
    Every required key must be present, the ones this module validates must be valid, and the optional expect_stages
    valid when present. Raises ValueError naming the first problem; the hint tells ops how to add a missing key to an
    older config.
    """
    if not isinstance(config, dict):
        raise ValueError(f"Feedback config must be an object, got {type(config).__name__}")
    for key in REQUIRED_FEEDBACK_CONFIG_KEYS:
        if key not in config:
            raise ValueError(
                f"Feedback config is missing '{key}' (add it with: python tools/feedback_config.py migrate; or migrate-legacy for a database created before session_type existed)"
            )
        if key == CONFIG_KEY_INGESTION_SCHEMA:
            validate_ingestion_schema_config(config[key], config.get(CONFIG_KEY_ADAPTER))   # adapter-aware minimum
        elif key in _VALIDATORS:
            validate_config_value(key, config[key])
    if CONFIG_KEY_EXPECT_STAGES in config:
        validate_expect_stages(config[CONFIG_KEY_EXPECT_STAGES])
    validate_translation_setup(config)


def config_setting_problems(config: Dict[str, Any]) -> Dict[str, str]:
    """{key: message} for every required key that is missing or invalid (and expect_stages / translation when invalid)."""
    problems: Dict[str, str] = {}
    for key in (*REQUIRED_FEEDBACK_CONFIG_KEYS, CONFIG_KEY_EXPECT_STAGES):
        if key not in config:
            if key in REQUIRED_FEEDBACK_CONFIG_KEYS:
                problems[key] = "missing"
            continue
        if key not in _VALIDATORS:
            continue  # present; its content is checked by its owner (see SETTABLE_CONFIG_KEYS)
        try:
            if key == CONFIG_KEY_INGESTION_SCHEMA:
                validate_ingestion_schema_config(config[key], config.get(CONFIG_KEY_ADAPTER))
            else:
                validate_config_value(key, config[key])
        except ValueError as exc:
            problems[key] = str(exc)
    try:
        validate_translation_setup(config)
    except ValueError as exc:
        problems[CONFIG_KEY_TRANSLATION] = str(exc)
    return problems
