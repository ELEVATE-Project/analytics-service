"""
Unit tests (fakes only: no database, no network, no Temporal server) of the feedback_translation step: config
validation, the per-answer record merge, the core `translate_submission` with a fake engine and client factory, the
activity's error conventions, the workflow branch, the worker registration, the extraction guard and the settings.
The real-SQL side is tests/test_feedback_translation_step_pg.py (opt-in). Synthetic data only.
"""
import asyncio
import copy
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import List

import pytest
from conftest import install_fake_workflow_context
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

import app.database.feedback_translation_operations as ops
import app.temporal.feedback_extraction_activity as extraction_activity
import app.temporal.feedback_translation_activity as step
import app.temporal.workflows as workflows_module
from app.config import settings
from app.services.feedback_adapter_config import validate_adapter_config
from app.services.feedback_config_validation import (
    FEEDBACK_PROCESS_STEP_NAMES,
    config_setting_problems,
    validate_config_value,
    validate_feedback_config_keys,
    validate_ingestion_schema_config,
)
from app.services.translation.types import (
    STATUS_FAILED, STATUS_NEEDS_REVIEW, STATUS_OK, STATUS_SKIPPED, AnswerResult, TranslationConfig)
from seed_support import gforms_config_v1, mitra_config_v1

TRANSLATION_STEP = "feedback_translation"
EXTRACTION_STEP = "feedback_metadata_extraction"


# ------------------------------------------------------------------------------------------------ config validation

# the translation block must carry the service and the provider + model of each task (required, no default in the code)
MODELS = {"service": "taas",
          "translation": {"provider": "test-provider", "model": "test/translation-model-v1"},
          "transliteration": {"provider": "test-provider", "model": "test/transliteration-model-v2"}}


def _gforms(steps=None, **extra):
    config = copy.deepcopy(gforms_config_v1("Youth"))
    config.pop("translation", None)
    config["process_steps"] = [{"name": n} for n in (steps if steps is not None else [EXTRACTION_STEP])]
    config.update(extra)
    return config


def test_the_registry_lists_translation_before_extraction():
    assert FEEDBACK_PROCESS_STEP_NAMES == (TRANSLATION_STEP, EXTRACTION_STEP)


# CHANGED: an empty block is no longer valid; a block with the two models alone means all other defaults
def test_both_steps_in_order_with_a_block_are_valid_and_a_block_with_only_the_tasks_means_all_defaults():
    validate_feedback_config_keys(_gforms([TRANSLATION_STEP, EXTRACTION_STEP], translation=dict(MODELS)))
    validate_feedback_config_keys(_gforms([TRANSLATION_STEP], translation={**MODELS, "max_attempts": 3}))
    assert config_setting_problems(_gforms([TRANSLATION_STEP, EXTRACTION_STEP], translation=dict(MODELS))) == {}


def test_a_block_without_the_service_and_the_two_tasks_is_refused_whatever_else_it_holds():
    for block in ({}, {"max_attempts": 3}, {"service": "taas", "translation": MODELS["translation"]},
                  {"service": "taas", "transliteration": MODELS["transliteration"]}, {"translation": MODELS["translation"],
                                                                                    "transliteration": MODELS["transliteration"]}):
        config = _gforms([TRANSLATION_STEP, EXTRACTION_STEP], translation=block)
        with pytest.raises(ValueError, match="must have"):
            validate_feedback_config_keys(config)
        assert "translation" in config_setting_problems(config)


def test_extraction_listed_before_translation_is_refused():
    config = _gforms([EXTRACTION_STEP, TRANSLATION_STEP], translation=dict(MODELS))
    with pytest.raises(ValueError, match="must be listed before"):
        validate_feedback_config_keys(config)
    assert "translation" in config_setting_problems(config)


def test_the_step_without_a_translation_block_is_refused():
    config = _gforms([TRANSLATION_STEP, EXTRACTION_STEP])
    with pytest.raises(ValueError, match="no 'translation' block"):
        validate_feedback_config_keys(config)
    assert "translation" in config_setting_problems(config)


def test_location_keys_must_be_question_keys_of_the_forms():
    keys = {q["question_key"] for form in _gforms()["forms"].values() for q in form["questions"]}
    real = sorted(keys)[0]
    validate_feedback_config_keys(_gforms([TRANSLATION_STEP, EXTRACTION_STEP],
                                          translation={**MODELS, "location": {real: "translate"}}))
    config = _gforms([TRANSLATION_STEP, EXTRACTION_STEP], translation={**MODELS, "location": {real: "translate", "STATE_IDENTIFCATION": "translate"}})
    with pytest.raises(ValueError, match="STATE_IDENTIFCATION"):
        validate_feedback_config_keys(config)
    assert "STATE_IDENTIFCATION" in config_setting_problems(config)["translation"]


def test_a_block_without_the_step_also_has_its_location_checked():
    with pytest.raises(ValueError, match="NO_SUCH_QUESTION"):
        validate_feedback_config_keys(_gforms([EXTRACTION_STEP], translation={**MODELS, "location": {"NO_SUCH_QUESTION": "translate"}}))


def test_the_language_column_may_not_be_a_question_header():
    config = _gforms([TRANSLATION_STEP, EXTRACTION_STEP], translation=dict(MODELS))
    validate_feedback_config_keys(config)
    column = config["language"]["column"]
    first_form = next(iter(config["forms"].values()))
    first_form["questions"][0]["headers"].append(f"  {column.upper()} ")
    with pytest.raises(ValueError, match="language.column"):
        validate_feedback_config_keys(config)
    assert "language.column" in config_setting_problems(config)["translation"]


@pytest.mark.parametrize("alias", ["भाषा / Language", "Language / भाषा", "ಭಾಷೆ / Language"])
def test_a_bilingual_header_that_the_upload_reduces_to_the_language_column_is_refused_too(alias):
    # the adapter reads "भाषा / Language" as the Language column and drops the question that lists it: say so at save time
    config = _gforms([TRANSLATION_STEP, EXTRACTION_STEP], translation=dict(MODELS))
    config["language"]["column"] = "Language"
    next(iter(config["forms"].values()))["questions"][0]["headers"].append(alias)
    with pytest.raises(ValueError, match="language.column"):
        validate_feedback_config_keys(config)


@pytest.mark.parametrize("code", ["h", "HI", "hin1", "h-i", ""])
def test_an_option_dictionary_language_code_must_be_two_or_three_lower_case_letters(code):
    with pytest.raises(ValueError, match="option_dictionary"):
        validate_feedback_config_keys(_gforms([TRANSLATION_STEP], translation={**MODELS, "option_dictionary": {code: {"नहीं": "No"}}}))
    validate_feedback_config_keys(_gforms([TRANSLATION_STEP], translation={**MODELS, "option_dictionary": {"hi": {"नहीं": "No"}, "kan": {"ಇಲ್ಲ": "No"}}}))


def test_a_block_without_the_step_is_allowed():
    validate_feedback_config_keys(_gforms([EXTRACTION_STEP], translation={**MODELS, "max_attempts": 2}))


@pytest.mark.parametrize("bad", [{"max_attempts": 0}, {"no_such_key": 1}, {"romanized_weak": "maybe"}, [], "x", None])
def test_an_invalid_block_is_refused_with_the_key_named(bad):
    with pytest.raises(ValueError, match="translation"):
        validate_feedback_config_keys(_gforms([EXTRACTION_STEP], translation=bad))
    with pytest.raises(ValueError, match="translation"):
        validate_config_value("translation", bad)


def test_the_block_is_a_wide_form_only_key():
    config = mitra_config_v1("Youth")
    validate_adapter_config(config)
    config["translation"] = {}
    with pytest.raises(ValueError, match="only adapter wide_form reads: translation"):
        validate_adapter_config(config)
    validate_adapter_config(_gforms([EXTRACTION_STEP], translation=dict(MODELS)))


def test_the_existing_configs_without_the_step_are_unaffected():
    validate_feedback_config_keys(mitra_config_v1("Youth"))
    assert config_setting_problems(mitra_config_v1("Youth")) == {}


def test_data_submission_date_may_be_left_out_of_a_wide_form_schema_only():
    schema = copy.deepcopy(gforms_config_v1("Youth")["ingestion_schema"])
    schema["create"]["required"] = [p for p in schema["create"]["required"] if p != "data.submissionDate"]
    validate_ingestion_schema_config(schema, "wide_form")
    for adapter in ("conversation_rows", None):
        with pytest.raises(ValueError, match="data.submissionDate"):
            validate_ingestion_schema_config(schema, adapter)
    config = _gforms([EXTRACTION_STEP])
    config["ingestion_schema"] = schema
    validate_feedback_config_keys(config)                       # a wide_form config as a whole
    conversation = mitra_config_v1("Youth")
    conversation["ingestion_schema"] = copy.deepcopy(schema)
    conversation["ingestion_schema"]["create"]["required"] = [
        p for p in conversation["ingestion_schema"]["create"]["required"] if p != "data.submissionDate"]
    with pytest.raises(ValueError, match="data.submissionDate"):
        validate_feedback_config_keys(conversation)
    assert "ingestion_schema" in config_setting_problems(conversation)
    assert "ingestion_schema" not in config_setting_problems(config)


def test_a_wide_form_schema_that_lists_submission_date_is_still_valid():
    validate_ingestion_schema_config(mitra_config_v1("Youth")["ingestion_schema"], "wide_form")


# ------------------------------------------------------------------------------------------------ the record

NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)


def _result(sequence, status=STATUS_OK, translated=None, kind="native", method="translate", src="hi", error=None,
            error_kind=None):    # CHANGED: error_kind added (the auth tests)
    return AnswerResult(sequence=sequence, kind=kind, status=status, translated=translated, method=method, src=src,
                        error=error, error_kind=error_kind)


def _merge(existing, results, max_attempts=5, **kwargs):    # CHANGED: **kwargs (stored_sequences, count_attempt)
    options = dict(translation_provider="p-translate", transliteration_provider="p-translit", glossary="off")
    options.update(kwargs)
    return ops.merge_translation_meta(existing, results, max_attempts=max_attempts, run_at=NOW, service="taas",
                                      translation_model="t-model", transliteration_model="x-model", **options)


def test_the_record_has_the_documented_shape_and_no_text():
    meta = _merge(None, [_result(4, translated="Hello there"), _result(2, kind="english", method=None, src=None)])
    assert meta == {
        "service": "taas", "translation_provider": "p-translate", "translation_model": "t-model",
        "transliteration_provider": "p-translit", "transliteration_model": "x-model", "glossary": "off",
        "run_at": NOW.isoformat(), "attempts": 1, "status": "success",
        "cells": {"2": {"kind": "english", "method": None, "src": None, "status": "ok"},
                  "4": {"kind": "native", "method": "translate", "src": "hi", "status": "ok"}}}
    assert "Hello there" not in repr(meta)


def test_a_failed_cell_makes_the_run_failed_and_then_translation_failed_at_max_attempts():
    first = _merge(None, [_result(4, status=STATUS_FAILED), _result(6, translated="x")], max_attempts=2)
    assert first["status"] == "failed" and first["attempts"] == 1
    second = _merge(first, [_result(4, status=STATUS_FAILED)], max_attempts=2)
    assert second["status"] == "translation_failed" and second["attempts"] == 2
    assert second["cells"]["6"]["status"] == "ok"                  # the finished cell is kept
    recovered = _merge(first, [_result(4, translated="y")], max_attempts=2)
    assert recovered["status"] == "success" and recovered["attempts"] == 2


def test_a_manual_rerun_of_translation_failed_starts_a_new_budget():
    stuck = _merge(_merge(None, [_result(4, status=STATUS_FAILED)], 1), [], 1)
    assert stuck["status"] == "translation_failed"
    again = _merge(stuck, [_result(4, status=STATUS_FAILED)], 3)
    assert again["attempts"] == 1 and again["status"] == "failed"


@pytest.mark.parametrize("status", [STATUS_NEEDS_REVIEW, STATUS_SKIPPED])
def test_needs_review_and_skipped_are_finished_states(status):
    assert _merge(None, [_result(3, status=status)])["status"] == "success"


def test_a_failed_result_never_replaces_a_finished_cell():
    stored = _merge(None, [_result(4, translated="x"), _result(6, status=STATUS_NEEDS_REVIEW, translated="y"),
                           _result(8, status=STATUS_SKIPPED)])
    late = _merge(stored, [_result(4, status=STATUS_FAILED, error="late"), _result(6, status=STATUS_FAILED),
                           _result(8, status=STATUS_FAILED)])
    assert [late["cells"][k]["status"] for k in ("4", "6", "8")] == ["ok", "needs_review", "skipped"]
    assert late["status"] == "success"
    assert _merge(stored, [_result(4, status=STATUS_FAILED)], max_attempts=1)["status"] == "success"


def test_a_failed_cell_still_replaces_a_failed_cell_and_a_finished_result_replaces_a_failed_cell():
    first = _merge(None, [_result(4, status=STATUS_FAILED, method="transliterate")])
    assert _merge(first, [_result(4, status=STATUS_FAILED)])["cells"]["4"]["method"] == "translate"
    assert _merge(first, [_result(4, translated="z")])["cells"]["4"]["status"] == "ok"


def test_a_stored_translated_message_counts_as_finished_whatever_the_cell_says():
    failed = _merge(None, [_result(4, status=STATUS_FAILED), _result(6, status=STATUS_FAILED)], max_attempts=1)
    assert failed["status"] == "translation_failed"
    healed = _merge(failed, [], max_attempts=3, stored_sequences=[4, 6])
    assert healed["status"] == "success" and healed["cells"]["4"]["status"] == "ok"
    partly = _merge(failed, [], max_attempts=3, stored_sequences=[4])
    assert partly["status"] == "failed" and partly["cells"]["4"]["status"] == "ok" and partly["cells"]["6"]["status"] == "failed"
    late = _merge(None, [_result(4, status=STATUS_FAILED)], stored_sequences=[4])     # no cell yet, text stored by another run
    assert late["status"] == "success" and late["cells"]["4"]["status"] == "ok"


def test_a_late_success_does_not_replace_the_flags_of_a_cell_whose_text_an_earlier_run_stored():
    flagged = AnswerResult(sequence=4, kind="native", status="needs_review", translated="Stored text", method="translate",
                           src="hi", glossary="flagged")
    first = _merge(None, [flagged], stored_sequences=[4])
    assert first["cells"]["4"]["status"] == "needs_review" and first["cells"]["4"]["glossary"] == "flagged"
    # an overlapping run finishes the same answer later: its text was NOT written (the row was no longer NULL)
    late = _merge(first, [_result(4, translated="Other text")], stored_sequences=[4], already_stored=[4])
    assert late["cells"]["4"] == first["cells"]["4"]
    # a result whose text THIS run wrote does replace the cell, as before
    fresh = _merge(first, [_result(4, translated="Other text")], stored_sequences=[4], already_stored=[])
    assert fresh["cells"]["4"]["status"] == "ok" and "glossary" not in fresh["cells"]["4"]


def test_an_uncounted_attempt_keeps_the_count_and_never_reaches_translation_failed():
    first = _merge(None, [_result(4, status=STATUS_FAILED)], max_attempts=2)
    assert first["attempts"] == 1
    auth = _merge(first, [_result(4, status=STATUS_FAILED)], max_attempts=2, count_attempt=False)
    assert auth["attempts"] == 1 and auth["status"] == "failed"
    at_limit = _merge(None, [_result(4, status=STATUS_FAILED)], max_attempts=1, count_attempt=False)
    assert at_limit["attempts"] == 0 and at_limit["status"] == "failed"


def _inputs(answers, meta=None, language="hi", config=None):
    return ops.TranslationInputs(
        session_type="Youth_Voice", source="google_forms", program_id=None, language=language,
        answers=tuple({"sequence": s, "question_key": f"Q{s}", "message": m, "translated_message": t}
                      for s, m, t in answers),
        translation_meta=meta, upload_config={"translation": dict(MODELS)} if config is None else config)


def test_finished_cells_and_stored_translations_are_not_sent_again_but_failed_cells_are():
    meta = {"status": "failed", "attempts": 1, "cells": {
        "2": {"status": "ok"}, "4": {"status": "failed"}, "6": {"status": "skipped"}, "8": {"status": "needs_review"}}}
    inputs = _inputs([(2, "a", None), (4, "b", None), (6, "c", None), (8, "d", None), (10, "e", None), (12, "f", "stored")], meta)
    sent = ops.answers_to_translate(inputs)
    assert [a.sequence for a in sent] == [4, 10]
    assert all(a.language_hint == "hi" for a in sent)


# ------------------------------------------------------------------------------------------------ the core, with fakes

class FakeClient:
    def __init__(self):
        self.calls = []
        self.closed = False

    async def translate(self, texts, src, tgt="en"):
        self.calls.append(("translate", list(texts), src))
        return [f"EN({t})" for t in texts]

    async def transliterate(self, texts, src, tgt):
        raise AssertionError("not used")

    async def aclose(self):
        self.closed = True


class FakePool:
    def acquire(self):
        return self

    async def __aenter__(self):
        return object()

    async def __aexit__(self, *exc):
        return False


class Store:
    """In-memory stand-in for the two database calls of the core (the real SQL is covered by the PG tests)."""

    def __init__(self, inputs):
        self.inputs = inputs
        self.saved = []
        self.save_kwargs = []

    async def load(self, conn, submission_id, tenant_code):
        return self.inputs

    async def save(self, conn, *, results, max_attempts, **kwargs):
        self.save_kwargs.append(kwargs)
        meta = ops.merge_translation_meta(self.inputs.translation_meta, results, max_attempts=max_attempts, run_at=NOW,
                                          service=kwargs["service"], translation_model="t", transliteration_model="x",
                                          translation_provider="p", transliteration_provider="p", glossary=kwargs["glossary"],
                                          count_attempt=kwargs.get("count_attempt", True))   # CHANGED: the auth runs do not count
        self.saved.append((list(results), meta))
        failed = tuple(int(k) for k, c in meta["cells"].items() if c["status"] == STATUS_FAILED)
        return ops.TranslationWrite(meta["status"], meta["attempts"], sum(1 for r in results if r.translated), failed)


def _wire(monkeypatch, inputs):
    store = Store(inputs)
    monkeypatch.setattr(step, "load_translation_inputs", store.load)
    monkeypatch.setattr(step, "save_translation_results", store.save)
    return store


def _run(coro):
    return asyncio.run(coro)


def _engine(failing=()):
    """A fake translate_answers: Hindi answers go through the client, 'bad' ones fail, English needs nothing."""
    seen = []

    async def translate(answers, config, client):
        seen.append([a.sequence for a in answers])
        out = []
        for a in answers:
            if a.text.startswith("hi:"):
                if a.sequence in failing:
                    out.append(AnswerResult(a.sequence, "native", STATUS_FAILED, None, "translate", "hi", "service_unavailable"))
                else:
                    (translated,) = await client.translate([a.text], "hi")
                    out.append(AnswerResult(a.sequence, "native", STATUS_OK, translated, "translate", "hi"))
            else:
                out.append(AnswerResult(a.sequence, "english", STATUS_OK, None, None, None))
        return out
    translate.seen = seen
    return translate


def test_all_english_answers_create_no_client_and_make_no_call(monkeypatch):
    store = _wire(monkeypatch, _inputs([(2, "Yes", None), (4, "Delhi", None)]))
    built = []
    result = _run(step.translate_submission(FakePool(), "s1", "mitra", client_factory=lambda: built.append(1) or FakeClient(),
                                            translate_fn=_engine()))
    assert built == [] and result["client_created"] is False
    assert result["status"] == "success" and result["translation_status"] == "success" and result["attempts"] == 1
    assert store.saved[0][1]["cells"]["2"]["kind"] == "english"


# the providers and models recorded with the run come from the persona's translation block
def test_the_models_of_the_config_are_recorded(monkeypatch):
    store = _wire(monkeypatch, _inputs([(2, "Yes", None)], config={"translation": {
        "service": "taas", "translation": {"provider": "bhashini", "model": "cfg/translate-9"},
        "transliteration": {"provider": "bhashini", "model": "cfg/translit-3"}}}))
    _run(step.translate_submission(FakePool(), "s1", "mitra", client_factory=lambda: pytest.fail("no client"),
                                   translate_fn=_engine()))
    assert store.save_kwargs[0]["translation_model"] == "cfg/translate-9"
    assert store.save_kwargs[0]["transliteration_model"] == "cfg/translit-3"


def test_the_client_is_built_on_first_use_and_closed(monkeypatch):
    _wire(monkeypatch, _inputs([(2, "hi:one", None), (4, "Yes", None)]))
    clients = []

    def factory():
        clients.append(FakeClient())
        return clients[-1]
    result = _run(step.translate_submission(FakePool(), "s1", "mitra", client_factory=factory, translate_fn=_engine()))
    assert len(clients) == 1 and clients[0].closed is True and clients[0].calls == [("translate", ["hi:one"], "hi")]
    assert result["client_created"] is True and result["translated"] == 1


def test_a_finished_step_is_a_noop_and_writes_nothing(monkeypatch):
    meta = {"status": "success", "attempts": 1, "cells": {"2": {"status": "ok"}}}
    store = _wire(monkeypatch, _inputs([(2, "hi:one", "EN(hi:one)")], meta))
    engine = _engine()
    result = _run(step.translate_submission(FakePool(), "s1", "mitra", client_factory=lambda: pytest.fail("no client"),
                                            translate_fn=engine))
    assert store.saved == [] and engine.seen == [] and result["sent"] == 0 and result["attempts"] == 1


def test_one_failed_answer_raises_after_the_rest_is_saved(monkeypatch):
    store = _wire(monkeypatch, _inputs([(2, "hi:a", None), (4, "hi:b", None)]))
    with pytest.raises(step.TranslationFailedError) as caught:
        _run(step.translate_submission(FakePool(), "s1", "mitra", client_factory=FakeClient,
                                       translate_fn=_engine(failing=(4,))))
    assert "[4]" in str(caught.value) and "service_unavailable" in str(caught.value)
    assert "hi:b" not in str(caught.value) and "hi:a" not in str(caught.value)
    assert len(store.saved) == 1 and store.saved[0][1]["status"] == "failed"
    assert store.saved[0][1]["cells"]["2"]["status"] == "ok"


def test_a_missing_or_invalid_translation_block_is_a_setup_error(monkeypatch):
    _wire(monkeypatch, _inputs([(2, "Yes", None)], config={"process_steps": []}))
    with pytest.raises(ops.TranslationSetupError, match="no 'translation' block"):
        _run(step.translate_submission(FakePool(), "s1", "mitra", client_factory=FakeClient, translate_fn=_engine()))
    _wire(monkeypatch, _inputs([(2, "Yes", None)], config={"translation": {**MODELS, "max_attempts": 0}}))
    with pytest.raises(ops.TranslationSetupError, match="invalid"):
        _run(step.translate_submission(FakePool(), "s1", "mitra", client_factory=FakeClient, translate_fn=_engine()))


def _auth_engine(kinds):
    """A fake engine that fails the answer with sequence s with error kind kinds[s] and finishes the others."""
    async def translate(answers, config, client):
        return [AnswerResult(a.sequence, "native", STATUS_FAILED, None, "translate", "hi", "rejected", kinds[a.sequence])
                if a.sequence in kinds else AnswerResult(a.sequence, "native", STATUS_OK, f"EN({a.text})", "translate", "hi")
                for a in answers]
    return translate


def test_a_run_whose_every_failure_is_an_auth_failure_uses_no_attempt_and_raises_a_setup_error(monkeypatch):
    meta = {"status": "failed", "attempts": 2, "cells": {"2": {"status": "failed"}}}
    store = _wire(monkeypatch, _inputs([(2, "hi:a", None), (4, "hi:b", None)], meta,
                                       config={"translation": {**MODELS, "max_attempts": 3}}))
    with pytest.raises(ops.TranslationSetupError) as caught:
        _run(step.translate_submission(FakePool(), "s1", "mitra", client_factory=FakeClient,
                                       translate_fn=_auth_engine({2: "auth", 4: "auth"})))
    assert str(caught.value) == step.TAAS_AUTH_REJECTED_MESSAGE
    saved = store.saved[0][1]
    assert saved["attempts"] == 2 and saved["status"] == "failed"      # not 3, not translation_failed (3 = max_attempts)
    assert step.classify_failure(caught.value).non_retryable is True


def test_an_auth_failure_next_to_finished_answers_keeps_them_and_never_becomes_translation_failed(monkeypatch):
    store = _wire(monkeypatch, _inputs([(2, "hi:a", None), (4, "hi:b", None)], config={"translation": {**MODELS, "max_attempts": 1}}))
    with pytest.raises(ops.TranslationSetupError, match="rejected the credentials"):
        _run(step.translate_submission(FakePool(), "s1", "mitra", client_factory=FakeClient,
                                       translate_fn=_auth_engine({4: "auth"})))
    saved = store.saved[0][1]
    assert saved["status"] == "failed" and saved["attempts"] == 0 and saved["cells"]["2"]["status"] == "ok"


@pytest.mark.parametrize("other", ["service", "bad_request", "empty", None])
def test_mixed_failures_count_an_attempt_and_raise_the_translation_failed_error(monkeypatch, other):
    store = _wire(monkeypatch, _inputs([(2, "hi:a", None), (4, "hi:b", None)], config={"translation": {**MODELS, "max_attempts": 1}}))
    with pytest.raises(step.TranslationFailedError, match="status translation_failed"):
        _run(step.translate_submission(FakePool(), "s1", "mitra", client_factory=FakeClient,
                                       translate_fn=_auth_engine({2: "auth", 4: other})))
    assert store.saved[0][1]["attempts"] == 1 and store.saved[0][1]["status"] == "translation_failed"


def test_an_auth_failure_through_the_activity_is_non_retryable_and_safe(monkeypatch):
    _wire(monkeypatch, _inputs([(2, "hi:a", None)]))
    monkeypatch.setattr(step, "db", SimpleNamespace(pool=FakePool()))
    _taas_env(monkeypatch)
    monkeypatch.setattr(step, "translate_answers", _auth_engine({2: "auth"}))
    monkeypatch.setattr(step, "default_client_factory", lambda config, **_: FakeClient())
    with pytest.raises(ApplicationError) as caught:
        _run(ActivityEnvironment().run(step.feedback_translation_activity, {"submission_id": "s1", "tenant_code": "mitra"}))
    assert caught.value.non_retryable is True and caught.value.type == "TranslationSetupError"
    assert caught.value.message == f"TranslationSetupError: {step.TAAS_AUTH_REJECTED_MESSAGE}"
    assert "hi:a" not in caught.value.message


def test_a_submission_with_nothing_to_send_and_every_answer_finished_does_not_raise_again(monkeypatch):
    # a failed record whose only failed answer got its text from another run: nothing to send, nothing failed
    meta = {"status": "failed", "attempts": 1, "cells": {"2": {"status": "ok"}, "4": {"status": "failed"}}}
    inputs = _inputs([(2, "hi:a", "EN(a)"), (4, "hi:b", "EN(b)")], meta)
    store = Store(inputs)

    async def save(conn, *, results, max_attempts, **kwargs):          # the real merge, with what the database holds
        merged = ops.merge_translation_meta(inputs.translation_meta, results, max_attempts=max_attempts, run_at=NOW,
                                            service="taas", translation_model="t", transliteration_model="x",
                                            translation_provider="p", transliteration_provider="p", glossary="off",
                                            stored_sequences=[2, 4], count_attempt=kwargs.get("count_attempt", True))
        store.saved.append((list(results), merged))
        return ops.TranslationWrite(merged["status"], merged["attempts"], 0, ())
    monkeypatch.setattr(step, "load_translation_inputs", store.load)
    monkeypatch.setattr(step, "save_translation_results", save)
    engine = _engine()
    result = _run(step.translate_submission(FakePool(), "s1", "mitra", client_factory=FakeClient, translate_fn=engine))
    assert engine.seen == [] and result["translation_status"] == "success" and result["sent"] == 0
    assert store.saved[0][1]["cells"]["4"]["status"] == "ok"


def test_max_attempts_of_the_config_reaches_the_record(monkeypatch):
    store = _wire(monkeypatch, _inputs([(2, "hi:a", None)], config={"translation": {**MODELS, "max_attempts": 1}}))
    with pytest.raises(step.TranslationFailedError, match="status translation_failed"):
        _run(step.translate_submission(FakePool(), "s1", "mitra", client_factory=FakeClient,
                                       translate_fn=_engine(failing=(2,))))
    assert store.saved[0][1]["status"] == "translation_failed"


# ------------------------------------------------------------------------------------------------ the activity

def _activity_env(monkeypatch, inputs, token="svc_synthetic-token"):
    store = _wire(monkeypatch, inputs)
    monkeypatch.setattr(step, "db", SimpleNamespace(pool=FakePool()))
    monkeypatch.setattr(settings, "TAAS_URL", "https://taas.example.org")
    monkeypatch.setattr(settings, "TAAS_TOKEN", type(settings.TAAS_TOKEN)(token))
    monkeypatch.setattr(settings, "TAAS_TENANT_ID", "mitra")
    return store


def test_the_activity_returns_status_success_and_checks_the_analysis_type(monkeypatch):
    _activity_env(monkeypatch, _inputs([(2, "Yes", None)]))
    monkeypatch.setattr(step, "translate_answers", _engine())
    out = _run(ActivityEnvironment().run(step.feedback_translation_activity,
                                         {"submission_id": "s1", "tenant_code": "mitra", "analysis_type": TRANSLATION_STEP}))
    assert out["status"] == "success"
    with pytest.raises(ValueError, match="cannot run analysis_type"):
        _run(ActivityEnvironment().run(step.feedback_translation_activity,
                                       {"submission_id": "s1", "tenant_code": "mitra", "analysis_type": "x"}))


def test_a_listed_step_without_a_token_fails_non_retryable_and_safe_even_for_english_only_answers(monkeypatch):
    _activity_env(monkeypatch, _inputs([(2, "Yes", None)]), token="")
    with pytest.raises(ApplicationError) as caught:
        _run(ActivityEnvironment().run(step.feedback_translation_activity, {"submission_id": "s1", "tenant_code": "mitra"}))
    assert caught.value.non_retryable is True and caught.value.type == "TranslationSetupError"
    assert "TAAS_TOKEN is not set" in caught.value.message


def test_a_failed_answer_is_a_non_retryable_failure_of_type_translation_failed(monkeypatch):
    _activity_env(monkeypatch, _inputs([(2, "hi:a", None)]))
    monkeypatch.setattr(step, "translate_answers", _engine(failing=(2,)))
    monkeypatch.setattr(step, "default_client_factory", lambda config, **_: FakeClient())
    with pytest.raises(ApplicationError) as caught:
        _run(ActivityEnvironment().run(step.feedback_translation_activity, {"submission_id": "s1", "tenant_code": "mitra"}))
    assert caught.value.non_retryable is True and caught.value.type == "TranslationFailedError"


def test_an_unexpected_error_is_left_to_the_retry_policy(monkeypatch):
    _activity_env(monkeypatch, _inputs([(2, "hi:a", None)]))

    async def broken(*args, **kwargs):
        raise ConnectionError("db hiccup")
    monkeypatch.setattr(step, "translate_answers", broken)
    with pytest.raises(ConnectionError):
        _run(ActivityEnvironment().run(step.feedback_translation_activity, {"submission_id": "s1", "tenant_code": "mitra"}))


# ------------------------------------------------------------------------------------------------ workflow + worker

def _payload(steps):
    return {"submission_id": "s1", "tenant_code": "mitra", "process_steps": [{"name": n} for n in steps]}


def test_the_workflow_runs_translation_before_extraction_with_the_budget_of_the_taas_settings(monkeypatch):    # CHANGED: was ten minutes, then a fixed thirty
    async def run():
        exec_mock, _, _ = install_fake_workflow_context(monkeypatch, activity_results={
            workflows_module.feedback_translation_activity: {"status": "success"},
            workflows_module.feedback_metadata_extraction_activity: {"status": "success"}})
        result = await workflows_module.ConfigDrivenProcessingWorkflow().run(_payload([TRANSLATION_STEP, EXTRACTION_STEP]))
        order = [c.args[0] for c in exec_mock.call_args_list]
        assert order.index(workflows_module.feedback_translation_activity) < order.index(
            workflows_module.feedback_metadata_extraction_activity)
        call = next(c for c in exec_mock.call_args_list if c.args[0] is workflows_module.feedback_translation_activity)
        assert call.args[1] == {"submission_id": "s1", "tenant_code": "mitra", "analysis_type": TRANSLATION_STEP}
        from app.temporal.feedback_translation_activity import translation_activity_timeout_seconds
        assert call.kwargs["start_to_close_timeout"].total_seconds() == translation_activity_timeout_seconds() >= 1800   # CHANGED: was 600
        assert "heartbeat_timeout" not in call.kwargs                            # the activity does not heartbeat
        assert [s["status"] for s in result["steps"]] == ["success", "success"]
    asyncio.run(run())


def test_a_failed_translation_stops_the_workflow_before_extraction(monkeypatch):
    async def run():
        exec_mock, _, _ = install_fake_workflow_context(monkeypatch, activity_results={
            workflows_module.feedback_translation_activity: RuntimeError("translation failed"),
            workflows_module.feedback_metadata_extraction_activity: {"status": "success"}})
        with pytest.raises(RuntimeError):
            await workflows_module.ConfigDrivenProcessingWorkflow().run(_payload([TRANSLATION_STEP, EXTRACTION_STEP]))
        called = [c.args[0] for c in exec_mock.call_args_list]
        assert workflows_module.feedback_metadata_extraction_activity not in called
        last = exec_mock.call_args_list[-1].args[1]
        assert last["status"] == "failed" and last["process_status"]["failed_at_step"] == TRANSLATION_STEP
        statuses = {s["name"]: s["status"] for s in last["process_status"]["steps"]}
        assert statuses == {TRANSLATION_STEP: "failed", EXTRACTION_STEP: "skipped"}
    asyncio.run(run())


class _ActivityFailure(RuntimeError):
    """What the workflow sees of a failed activity: an ActivityError whose cause is an ApplicationError with a type."""
    def __init__(self, cause_type):
        super().__init__("Activity task failed")
        self.cause = type("Cause", (), {"type": cause_type, "details": ()})()


@pytest.mark.parametrize("cause_type, prior, recorded", [
    ("TranslationSetupError", 3, 2),         # a rejected token or a bad config: the attempt claimed on dispatch is given back
    ("TranslationSetupError", None, 0),      # the first run of a submission: nothing is used up
    ("TranslationFailedError", 3, 3),        # a real translation failure keeps its attempt
    ("RuntimeError", None, 1),
])
def test_a_translation_setup_failure_does_not_use_up_a_retry_attempt(monkeypatch, cause_type, prior, recorded):
    async def run():
        exec_mock, _, _ = install_fake_workflow_context(monkeypatch, activity_results={
            workflows_module.feedback_translation_activity: _ActivityFailure(cause_type)})
        payload = _payload([TRANSLATION_STEP, EXTRACTION_STEP])
        if prior is not None:
            payload["process_status"] = {"retry_attempt": prior}
        with pytest.raises(RuntimeError):
            await workflows_module.ConfigDrivenProcessingWorkflow().run(payload)
        last = exec_mock.call_args_list[-1].args[1]
        assert last["status"] == "failed" and last["process_status"]["retry_attempt"] == recorded
    asyncio.run(run())


def test_a_step_already_marked_success_is_skipped(monkeypatch):
    async def run():
        exec_mock, _, _ = install_fake_workflow_context(monkeypatch, activity_results={
            workflows_module.feedback_metadata_extraction_activity: {"status": "success"}})
        payload = _payload([TRANSLATION_STEP, EXTRACTION_STEP])
        payload["existing_steps"] = [{"name": TRANSLATION_STEP, "status": "success", "error": None,
                                      "completed_timestamp": "2026-12-03T00:00:00"}]
        await workflows_module.ConfigDrivenProcessingWorkflow().run(payload)
        called = [c.args[0] for c in exec_mock.call_args_list]
        assert workflows_module.feedback_translation_activity not in called
        assert workflows_module.feedback_metadata_extraction_activity in called
    asyncio.run(run())


def test_the_worker_registers_the_translation_activity(monkeypatch):
    import app.temporal.worker as worker_module
    captured = {}

    class FakeWorker:
        def __init__(self, client, **kwargs):
            captured.update(kwargs)

        async def run(self):
            return None

    class FakeClient2:
        pass

    async def connect(*args, **kwargs):
        return FakeClient2()

    async def db_connect():
        return None

    async def db_disconnect():
        return None
    monkeypatch.setattr(worker_module, "Worker", FakeWorker)
    monkeypatch.setattr(worker_module.Client, "connect", connect)
    monkeypatch.setattr(worker_module.db, "connect", db_connect)
    monkeypatch.setattr(worker_module.db, "disconnect", db_disconnect)
    monkeypatch.setattr(worker_module.settings, "PROCESSING_MODE", "real-time")
    monkeypatch.setattr(worker_module.settings, "ENABLE_RETRY_CRON", False)
    monkeypatch.setattr(worker_module.settings, "ENABLE_MIGRATION_CRON", False)
    try:
        asyncio.run(worker_module.start_worker())
    except Exception:
        pass
    assert step.feedback_translation_activity in captured["activities"]


# ------------------------------------------------------------------------------------------------ the extraction guard

class ScriptedConn:
    """fetchrow / fetchval answers by SQL keyword, for translation_guard_problem."""

    def __init__(self, config, meta, stored=True):
        self.config, self.meta, self.stored = config, meta, stored

    async def fetchrow(self, sql, *args):
        if "FROM feedback_submissions fs" in sql:
            return {"session_type": "Youth_Voice", "source": "google_forms", "program_id": None} if self.stored else None
        return {"version": 1, "config": self.config}

    async def fetchval(self, sql, *args):
        return self.meta


def _guard(config, meta, stored=True):
    return _run(ops.translation_guard_problem(ScriptedConn(config, meta, stored), "s1", "mitra"))


def test_the_guard_refuses_unless_the_translation_status_is_success():
    listed = {"process_steps": [{"name": TRANSLATION_STEP}, {"name": EXTRACTION_STEP}], "translation": dict(MODELS)}
    assert "not finished (status: not run)" in _guard(listed, None)
    assert "not finished (status: not run)" in _guard(listed, {"extraction": {}})
    for status in ("failed", "translation_failed"):
        assert f"status: {status}" in _guard(listed, {"translation": {"status": status}})
    assert _guard(listed, {"translation": {"status": "success"}, "extraction": {}}) is None
    assert _guard(listed, '{"translation": {"status": "success"}}') is None          # JSONB as text


def test_the_guard_leaves_personas_without_the_step_and_unknown_submissions_alone():
    assert _guard({"process_steps": [{"name": EXTRACTION_STEP}]}, None) is None
    assert _guard({"process_steps": [{"name": EXTRACTION_STEP}], "translation": dict(MODELS)}, None) is None   # block alone: no step
    assert _guard({}, None) is None
    assert _guard({"process_steps": [{"name": TRANSLATION_STEP}]}, None, stored=False) is None


def test_the_extraction_activity_refuses_a_submission_whose_translation_is_not_finished(monkeypatch):
    async def refuse(pool, submission_id, tenant_code):
        return "translation is not finished (status: failed)"

    async def must_not_run(*args, **kwargs):
        raise AssertionError("extraction must not start")
    monkeypatch.setattr(extraction_activity, "db", SimpleNamespace(pool="POOL"))
    monkeypatch.setattr(extraction_activity, "_translation_problem", refuse)
    monkeypatch.setattr(extraction_activity, "extract_submission", must_not_run)
    with pytest.raises(ApplicationError) as caught:
        _run(ActivityEnvironment().run(extraction_activity.feedback_metadata_extraction_activity,
                                       {"submission_id": "s1", "tenant_code": "mitra"}))
    assert caught.value.non_retryable is True and caught.value.type == "TranslationNotFinishedError"


# ------------------------------------------------------------------------------------------------ service "taas"

TAAS_BLOCK = {"service": "taas",
              "translation": {"provider": "bhashini", "model": "cfg/translate-9"},
              "transliteration": {"provider": "google", "model": "cfg/translit-3"}}


def _taas_env(monkeypatch, url="https://taas.example.org", token="svc_synthetic-token", tenant="mitra"):
    monkeypatch.setattr(settings, "TAAS_URL", url)
    monkeypatch.setattr(settings, "TAAS_TOKEN", type(settings.TAAS_TOKEN)(token))
    monkeypatch.setattr(settings, "TAAS_TENANT_ID", tenant)


def test_taas_settings_missing_are_named_and_never_valued(monkeypatch):
    _taas_env(monkeypatch, url="", token="  ", tenant="")
    with pytest.raises(ops.TranslationSetupError) as caught:
        step.require_taas_settings()
    assert str(caught.value).startswith("TAAS_URL, TAAS_TOKEN, TAAS_TENANT_ID are not set")
    _taas_env(monkeypatch, tenant="")
    with pytest.raises(ops.TranslationSetupError, match="^TAAS_TENANT_ID is not set"):
        step.require_taas_settings()
    _taas_env(monkeypatch)
    assert step.require_taas_settings() == {"url": "https://taas.example.org", "token": "svc_synthetic-token", "tenant_id": "mitra"}


def test_the_taas_client_gets_the_providers_models_and_settings_of_the_config_and_the_trace_id(monkeypatch):
    _taas_env(monkeypatch)
    monkeypatch.setattr(settings, "TAAS_TIMEOUT_SECONDS", 99.0)
    monkeypatch.setattr(settings, "TAAS_MAX_RETRIES", 4)
    monkeypatch.setattr(settings, "TAAS_MAX_BATCH_SIZE", 25)
    config = step.parse_step_config({"translation": TAAS_BLOCK})
    client = step.default_client_factory(config, trace_id="sub-42")
    assert isinstance(client, step.TaaSClient)
    text = repr(client)
    assert "cfg/translate-9" in text and "cfg/translit-3" in text and "google" in text and "mitra" in text
    assert "svc_synthetic-token" not in text
    assert (client._trace_id, client._max_retries, client._max_batch_size) == ("sub-42", 4, 25)
    assert client._base_url == "https://taas.example.org"
    _run(client.aclose())


def test_a_taas_persona_without_taas_settings_fails_before_anything_is_sent_even_for_english_only_answers(monkeypatch):
    _taas_env(monkeypatch, url="", token="", tenant="")
    store = _wire(monkeypatch, _inputs([(2, "Yes", None)], config={"translation": TAAS_BLOCK}))
    monkeypatch.setattr(step, "db", SimpleNamespace(pool=FakePool()))
    with pytest.raises(ApplicationError) as caught:
        _run(ActivityEnvironment().run(step.feedback_translation_activity, {"submission_id": "s1", "tenant_code": "mitra"}))
    assert caught.value.non_retryable is True and caught.value.type == "TranslationSetupError"
    assert "TAAS_URL, TAAS_TOKEN, TAAS_TENANT_ID are not set" in caught.value.message
    assert store.saved == []


def test_the_providers_and_the_submission_id_reach_the_save_and_the_client_factory(monkeypatch):
    _taas_env(monkeypatch)
    store = _wire(monkeypatch, _inputs([(2, "hi:a", None)], config={"translation": TAAS_BLOCK}))
    built = []

    def factory(config, **kwargs):
        built.append(kwargs)
        return FakeClient()
    monkeypatch.setattr(step, "default_client_factory", factory)
    _run(step.translate_submission(FakePool(), "sub-42", "mitra", translate_fn=_engine()))
    assert built == [{"trace_id": "sub-42"}]
    saved = store.save_kwargs[0]
    assert saved["service"] == "taas" and (saved["translation_model"], saved["transliteration_model"]) == ("cfg/translate-9", "cfg/translit-3")
    assert (saved["translation_provider"], saved["transliteration_provider"]) == ("bhashini", "google")


def test_the_glossary_mode_of_the_config_reaches_the_taas_client_and_the_save(monkeypatch):
    _taas_env(monkeypatch)
    block = {**TAAS_BLOCK, "glossary": "replace"}
    config = step.parse_step_config({"translation": block})
    client = step.default_client_factory(config, trace_id="sub-1")
    assert client._glossary == "replace" and "glossary='replace'" in repr(client)
    _run(client.aclose())
    store = _wire(monkeypatch, _inputs([(2, "hi:a", None)], config={"translation": block}))
    monkeypatch.setattr(step, "default_client_factory", lambda config, **_: FakeClient())
    _run(step.translate_submission(FakePool(), "sub-1", "mitra", translate_fn=_engine()))
    assert store.save_kwargs[0]["glossary"] == "replace"
    # without the key the mode is off, and it is still recorded for a taas run
    store = _wire(monkeypatch, _inputs([(2, "hi:a", None)], config={"translation": TAAS_BLOCK}))
    _run(step.translate_submission(FakePool(), "sub-1", "mitra", translate_fn=_engine()))
    assert store.save_kwargs[0]["glossary"] == "off"


def test_the_lazy_client_passes_the_one_call_conversion_through_and_builds_the_client_only_when_asked():
    class Combined(FakeClient):
        supports_transliterate_translate = True

        async def transliterate_translate(self, texts, src, tgt="en"):
            return [f"one-call:{t}" for t in texts]
    built = []
    lazy = step.LazyTranslatorClient(lambda: built.append(1) or Combined())
    assert built == [] and lazy.created is False
    assert lazy.supports_transliterate_translate is True and len(built) == 1
    assert _run(lazy.transliterate_translate(["a"], "kn", "en")) == ["one-call:a"]
    plain = step.LazyTranslatorClient(FakeClient)
    assert plain.supports_transliterate_translate is False


def test_a_taas_auth_failure_is_a_non_retryable_setup_error_that_names_taas(monkeypatch):
    _taas_env(monkeypatch)
    _wire(monkeypatch, _inputs([(2, "hi:a", None)], config={"translation": TAAS_BLOCK}))
    monkeypatch.setattr(step, "db", SimpleNamespace(pool=FakePool()))
    monkeypatch.setattr(step, "translate_answers", _auth_engine({2: "auth"}))
    monkeypatch.setattr(step, "default_client_factory", lambda config, **_: FakeClient())
    with pytest.raises(ApplicationError) as caught:
        _run(ActivityEnvironment().run(step.feedback_translation_activity, {"submission_id": "s1", "tenant_code": "mitra"}))
    assert caught.value.non_retryable is True and caught.value.type == "TranslationSetupError"
    assert caught.value.message == f"TranslationSetupError: {step.TAAS_AUTH_REJECTED_MESSAGE}"
    assert "TAAS_TOKEN" in caught.value.message and "svc_synthetic-token" not in caught.value.message


def test_the_record_names_the_glossary_mode_and_the_cells_it_acted_on_never_the_words():
    glossary_cell = AnswerResult(4, "native", STATUS_NEEDS_REVIEW, "business", "translate", "kn", glossary="flagged")
    meta = _merge(None, [glossary_cell, _result(6, translated="x")], glossary="flag")
    assert meta["glossary"] == "flag"
    assert meta["cells"]["4"] == {"kind": "native", "method": "translate", "src": "kn", "status": "needs_review", "glossary": "flagged"}
    assert "glossary" not in meta["cells"]["6"]
    assert _merge(None, [_result(4, translated="x")])["glossary"] == "off"          # the mode is always recorded


def test_the_record_always_names_the_providers():
    meta = _merge(None, [_result(4, translated="x")], translation_provider="bhashini", transliteration_provider="google")
    assert meta["translation_provider"] == "bhashini" and meta["transliteration_provider"] == "google"


def test_the_translation_activity_budget_follows_the_taas_settings(monkeypatch):
    from app.config import settings
    from app.temporal.feedback_translation_activity import translation_activity_timeout_seconds
    monkeypatch.setattr(settings, "TAAS_TIMEOUT_SECONDS", 150.0)
    monkeypatch.setattr(settings, "TAAS_MAX_RETRIES", 2)
    monkeypatch.setattr(settings, "TAAS_MAX_BATCH_SIZE", 100)
    assert translation_activity_timeout_seconds() == 1812          # 4 groups x 1 request x (3 x 150 + 1 + 2)
    monkeypatch.setattr(settings, "TAAS_TIMEOUT_SECONDS", 30.0)
    assert translation_activity_timeout_seconds() == 1800          # never below 30 minutes
    monkeypatch.setattr(settings, "TAAS_TIMEOUT_SECONDS", 600.0)
    monkeypatch.setattr(settings, "TAAS_MAX_RETRIES", 5)
    assert translation_activity_timeout_seconds() == 14524         # the largest settings with the default batch: 4 x (6 x 600 + 31), under the cap


def test_a_small_batch_size_means_more_requests_and_a_bigger_budget(monkeypatch):
    from app.config import settings
    from app.temporal.feedback_translation_activity import translation_activity_timeout_seconds
    monkeypatch.setattr(settings, "TAAS_TIMEOUT_SECONDS", 150.0)
    monkeypatch.setattr(settings, "TAAS_MAX_RETRIES", 2)
    monkeypatch.setattr(settings, "TAAS_MAX_BATCH_SIZE", 25)
    assert translation_activity_timeout_seconds() == 8 * 453       # 4 groups x 2 requests of up to 25 of the 40 texts
    monkeypatch.setattr(settings, "TAAS_MAX_BATCH_SIZE", 1)
    assert translation_activity_timeout_seconds() == 5 * 3600      # 160 requests: capped, never unbounded (the settings validator refuses this plan)
