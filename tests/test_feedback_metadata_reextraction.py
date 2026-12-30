"""
The metadata-only reprocess (migrate-scripts/reprocess_feedback_extraction.py): the extraction call alone, never the
feedback_pii_and_abusive_language_detection (masking) call, the stored PII flags left as they are, and one Temporal
workflow per session. No database, no network, no Temporal server: fakes only. SYNTHETIC data only.
"""
import argparse
import asyncio
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import install_fake_workflow_context

import app.database.feedback_extraction_operations as ops
import app.temporal.feedback_extraction_activity as activity_module
import app.temporal.workflows as workflows_module
from app.services import feedback_extraction as fx
from app.services.feedback_extraction_constants import KIND_CATEGORY, KIND_FREE_TEXT
from seed_support import extraction_config_v1

ROOT = Path(__file__).resolve().parent.parent
FIELDS_ONLY_SYSTEM = "{{fields}} {{conversation}}"          # a v2 / v3 prompt: no {{pii_types}}
USER = "{{fields}} {{conversation}}"
ROWS = [
    {"sequence": 1, "parent_id": None, "question_key": "Q", "message": "Which state?", "translated_message": None},
    {"sequence": 2, "parent_id": "p", "question_key": "Q", "message": "Karnataka", "translated_message": None},
]
USAGE = {"prompt_tokens": 11, "completion_tokens": 5}


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _load("run_feedback_extraction_for_reextraction_tests", "tools/run_feedback_extraction.py")
reprocess = _load("reprocess_feedback_extraction_for_reextraction_tests",
                  "migrate-scripts/reprocess_feedback_extraction.py")


def _config():
    raw = extraction_config_v1("Youth")
    raw["pii"]["masking_prompt_name"] = "Feedback PII and Abusive-Language Detection"   # masking is configured
    return fx.parse_extraction_config(raw)


def _fields_only_answer(config):
    return json.dumps({"fields": {n: {"value": None, "raw": None, "confidence": None} for n in config.field_names()}})


# ------------------------------------------------------------------------------------------------ extract()

def test_metadata_only_makes_one_call_with_a_fields_only_prompt_and_no_pii_in_the_answer():
    config = _config()
    prompts = []

    def call(prompt):
        prompts.append(prompt)
        return _fields_only_answer(config), USAGE

    run = fx.extract(ROWS, config, FIELDS_ONLY_SYSTEM, USER, call, (), None, None, None, True)
    assert len(prompts) == 1 and run.llm_called is True and run.masking is None


def test_without_metadata_only_a_fields_only_prompt_still_needs_the_masking_step():
    config = _config()
    with pytest.raises(fx.ExtractionConfigError, match="requires a masking step"):
        fx.extract(ROWS, config, FIELDS_ONLY_SYSTEM, USER, lambda p: (_fields_only_answer(config), USAGE))


def test_metadata_only_refuses_a_masking_step():
    config = _config()
    with pytest.raises(ValueError, match="no masking call"):
        fx.extract(ROWS, config, FIELDS_ONLY_SYSTEM, USER, lambda p: pytest.fail("no call"), (), object(),
                   None, None, True)


# ------------------------------------------------------------------------------------------------ extract_submission()

class _FakeConn:
    def __init__(self):
        self.executed = []

    async def execute(self, sql, *args):
        self.executed.append((sql, args))


class _FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        pool = self

        class _Ctx:
            async def __aenter__(self):
                return pool.conn

            async def __aexit__(self, *exc):
                return False
        return _Ctx()


def _install_fake_loaders(monkeypatch, config, saved):
    async def inputs(conn, submission_id, tenant_code):
        return {"rows": ROWS, "config_row": {"config": config, "id": "cfg-1"}, "closing_keys": (),
                "questionnaire_version": None, "fingerprint": "fp", "identity": None,
                "loaded_at": datetime(2026, 12, 21, tzinfo=timezone.utc), "session_type": "Youth_Voice", "source": "mitra"}

    async def prompt_for_config(conn, cfg):
        return {"id": "prompt-3", "name": "Feedback Metadata Extraction - Youth",
                "system_prompt": FIELDS_ONLY_SYSTEM, "user_prompt": USER}

    async def masking_prompt(*args, **kwargs):
        pytest.fail("the masking prompt must not even be loaded")

    async def save(conn, **kwargs):
        saved.update(kwargs)

    async def status(*args, **kwargs):
        pytest.fail("a reprocess never changes the submission's status")

    monkeypatch.setattr(ops, "load_submission_inputs", inputs)
    monkeypatch.setattr(ops, "load_prompt_for_config", prompt_for_config)
    monkeypatch.setattr(ops, "load_prompt_by_name", masking_prompt)
    monkeypatch.setattr(ops, "save_extraction", save)
    monkeypatch.setattr(ops, "update_submission_status", status)


def test_skip_masking_never_loads_or_calls_the_masking_prompt_and_saves_metadata_only(monkeypatch):
    config = _config()
    saved = {}
    _install_fake_loaders(monkeypatch, config, saved)
    calls = []

    def llm(prompt, **kwargs):
        calls.append(prompt)
        return _fields_only_answer(config), USAGE

    outcome = asyncio.run(ops.extract_submission(_FakePool(_FakeConn()), "s1", "mitra", llm_function=llm,
                                                 skip_masking=True))
    assert len(calls) == 1
    assert saved["metadata_only"] is True and saved["masking"] is None and tuple(saved["extra_llm_logs"]) == ()
    assert saved["llm_log"]["analysis_type"] == "feedback_metadata_extraction"
    assert [s["name"] for s in outcome.stages] == ["metadata_extraction"]


# ------------------------------------------------------------------------------------------------ save_extraction()

def _result(config):
    return fx.parse_model_response(_fields_only_answer(config), config, require_pii=False)


def test_a_metadata_only_save_leaves_the_pii_flags_and_the_stored_masking_alone():
    config = _config()

    class Conn(_FakeConn):
        def transaction(self):
            class _T:
                async def __aenter__(self_inner):
                    return None

                async def __aexit__(self_inner, *exc):
                    return False
            return _T()

        async def fetchrow(self, sql, *args):
            if "FROM submissions" in sql:
                return {"program_id": None}
            return {"session_type": "Youth_Voice", "source": "mitra", "questionnaire_version": None}

        async def fetch(self, sql, *args):
            return []

    conn = Conn()
    original = ops.rows_fingerprint
    ops.rows_fingerprint = lambda rows: "fp"
    try:
        asyncio.run(ops.save_extraction(
            conn, submission_id="s1", tenant_code="mitra", input_fingerprint="fp", result=_result(config),
            config_version_id="cfg-1", prompt_version_id="prompt-3",
            run_at=datetime(2026, 12, 21, tzinfo=timezone.utc), responses={"extraction": "{}"},
            metadata_only=True))
    finally:
        ops.rows_fingerprint = original
    updates = [(sql, args) for sql, args in conn.executed if "UPDATE feedback_submissions" in sql]
    assert len(updates) == 1
    sql, args = updates[0]
    assert "pii_detected" not in sql and "abusive_language" not in sql
    assert "meta_data->'extraction'" in sql                     # merged into the stored object, never replaced
    ids = json.loads(args[2])
    assert ids["config_version_id"] == "cfg-1" and ids["prompt_version_id"] == "prompt-3"
    assert "pii_types" not in ids and "masking" not in ids
    assert json.loads(args[3]) == {"extraction": "{}"}         # only the extraction answer is replaced


def test_a_metadata_only_save_refuses_a_masking_result():
    config = _config()
    with pytest.raises(ValueError, match="no masking result"):
        asyncio.run(ops.save_extraction(
            _FakeConn(), submission_id="s1", tenant_code="mitra", input_fingerprint="fp", result=_result(config),
            config_version_id="c", prompt_version_id="p", run_at=datetime.now(timezone.utc),
            masking={"abusive_language": True}, metadata_only=True))


# ------------------------------------------------------------------------------------------------ outcome_summary()

def test_the_summary_keeps_category_labels_and_hashes_free_text():
    result = fx.ExtractionResult((
        fx.FieldResult("gender", "Female", "girl", "extracted", None),
        fx.FieldResult("district", "Mysuru", "mysore", "extracted", None),
    ), False, ())
    run = fx.ExtractionRun(result, USAGE, True, 2)
    outcome = ops.SubmissionOutcome("s1", "mitra", "Youth_Voice", None, run, "m", "c", "p", True,
                                    {"gender": KIND_CATEGORY, "district": KIND_FREE_TEXT})
    summary = ops.outcome_summary(outcome)
    by_name = {f["name"]: f for f in summary["fields"]}
    assert by_name["gender"]["value"] == "Female"
    assert by_name["district"]["value"].startswith("h:") and "Mysuru" not in json.dumps(summary)
    assert summary["tokens"] == {"prompt": 11, "completion": 5} and summary["masking_called"] is False


# ------------------------------------------------------------------------------------------------ activity / workflow

async def _translation_finished(pool, submission_id, tenant_code):       # the guard of the translation step needs a real pool
    return None


def test_the_activity_refuses_a_session_whose_translation_is_not_finished_and_extracts_nothing(monkeypatch):
    from temporalio.exceptions import ApplicationError
    from temporalio.testing import ActivityEnvironment
    called = []

    async def not_finished(pool, submission_id, tenant_code):
        return "The persona config lists the feedback_translation step but the translation of this submission is not finished"

    async def fake(*args, **kwargs):
        called.append(1)

    monkeypatch.setattr(activity_module, "extract_submission", fake)
    monkeypatch.setattr(activity_module, "db", SimpleNamespace(pool="POOL"))
    monkeypatch.setattr(activity_module, "_translation_problem", not_finished)
    with pytest.raises(ApplicationError) as caught:
        asyncio.run(ActivityEnvironment().run(activity_module.feedback_metadata_reextraction_activity,
                                              {"submission_id": "s1", "tenant_code": "mitra"}))
    assert caught.value.non_retryable is True and caught.value.type == "TranslationNotFinishedError"
    assert called == []                                # no LLM call, and nothing is overwritten


def test_the_activity_skips_masking_never_marks_processing_and_honours_dry_run(monkeypatch):
    from temporalio.testing import ActivityEnvironment
    seen = {}

    async def fake(pool, submission_id, tenant_code, **kwargs):
        seen.update(kwargs)
        result = fx.empty_result(_config())
        run = fx.ExtractionRun(result, {}, False, 0, fx.SKIP_NO_ANSWER)
        return ops.SubmissionOutcome(submission_id, tenant_code, "Youth_Voice", None, run, "m", "c", "p", False)

    monkeypatch.setattr(activity_module, "extract_submission", fake)
    monkeypatch.setattr(activity_module, "db", SimpleNamespace(pool="POOL"))
    monkeypatch.setattr(activity_module, "_translation_problem", _translation_finished)
    out = asyncio.run(ActivityEnvironment().run(activity_module.feedback_metadata_reextraction_activity,
                                                {"submission_id": "s1", "tenant_code": "mitra", "dry_run": True}))
    assert seen["skip_masking"] is True and seen["mark_processing"] is False and seen["write"] is False
    assert out["status"] == "success" and out["summary"]["skip_reason"] == fx.SKIP_NO_ANSWER


def test_a_deterministic_failure_of_the_activity_is_not_retried(monkeypatch):
    from temporalio.exceptions import ApplicationError
    from temporalio.testing import ActivityEnvironment

    async def no_config(*args, **kwargs):
        raise ops.ExtractionSetupError("No extraction config")

    monkeypatch.setattr(activity_module, "extract_submission", no_config)
    monkeypatch.setattr(activity_module, "db", SimpleNamespace(pool="POOL"))
    monkeypatch.setattr(activity_module, "_translation_problem", _translation_finished)
    with pytest.raises(ApplicationError) as caught:
        asyncio.run(ActivityEnvironment().run(activity_module.feedback_metadata_reextraction_activity,
                                              {"submission_id": "s1", "tenant_code": "mitra"}))
    assert caught.value.non_retryable is True and caught.value.type == "ExtractionSetupError"


def test_the_workflow_runs_only_the_reextraction_activity(monkeypatch):
    async def run():
        exec_mock, _, _ = install_fake_workflow_context(
            monkeypatch, activity_results={workflows_module.feedback_metadata_reextraction_activity: {"status": "success"}})
        params = {"submission_id": "s1", "tenant_code": "mitra", "dry_run": False}
        out = await workflows_module.FeedbackMetadataReextractionWorkflow().run(params)
        assert out == {"status": "success"}
        assert [c.args[0] for c in exec_mock.call_args_list] == [workflows_module.feedback_metadata_reextraction_activity]
        assert exec_mock.call_args_list[0].args[1] == params
    asyncio.run(run())


def test_the_tool_names_the_workflow_class_the_worker_registers():
    assert tool.REEXTRACTION_WORKFLOW == workflows_module.FeedbackMetadataReextractionWorkflow.__name__


def test_the_worker_registers_the_reextraction_workflow_and_activity(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    import app.temporal.worker as worker_module
    captured = {}

    class FakeWorker:
        def __init__(self, client, **kwargs):
            captured.update(kwargs)

        async def run(self):
            pass

    client = MagicMock()
    client.get_schedule_handle.return_value.delete = AsyncMock()
    client.create_schedule = AsyncMock()
    monkeypatch.setattr(worker_module.Client, "connect", AsyncMock(return_value=client))
    monkeypatch.setattr(worker_module, "Worker", FakeWorker)
    monkeypatch.setattr(worker_module.db, "connect", AsyncMock())
    monkeypatch.setattr(worker_module.db, "disconnect", AsyncMock())
    monkeypatch.setattr(worker_module.torch, "set_num_threads", MagicMock())
    asyncio.run(worker_module.start_worker())
    assert workflows_module.FeedbackMetadataReextractionWorkflow in captured["workflows"]
    assert activity_module.feedback_metadata_reextraction_activity in captured["activities"]


# ------------------------------------------------------------------------------------------------ the tool, via Temporal

class _FakeClient:
    def __init__(self, results):
        self.results = results
        self.started = []

    async def execute_workflow(self, workflow, params, **kwargs):
        self.started.append((workflow, params, kwargs))
        result = self.results[params["submission_id"]]
        if isinstance(result, Exception):
            raise result
        return result


def _summary(gender="Female", district="h:abc"):
    return {"status": "success", "summary": {
        "llm_called": True, "skip_reason": None, "tokens": {"prompt": 10, "completion": 4}, "masking_called": False,
        "fields": [{"name": "gender", "kind": KIND_CATEGORY, "status": "extracted", "value": gender},
                   {"name": "district", "kind": KIND_FREE_TEXT, "status": "extracted", "value": district}]}}


def test_one_workflow_per_session_with_a_findable_id_and_failures_counted_by_type():
    from temporalio.exceptions import ApplicationError
    failure = RuntimeError("workflow failed")
    failure.cause = SimpleNamespace(type=None, cause=ApplicationError("x", type="LlmCallError"))
    client = _FakeClient({"s1": _summary(), "s2": _summary("Male", "h:def"), "s3": failure})
    args = argparse.Namespace(tenant_code="mitra", dry_run=False, concurrency=2, workflow_timeout=600, top=15)
    agg = tool._new_aggregates("Youth_Voice", False)
    agg["submissions"]["selected"] = 3
    out = asyncio.run(tool._run_temporal(args, ["s1", "s2", "s3"], agg, {}, {"llm_model": None}, client=client))

    assert {kw["id"] for _, _, kw in client.started} == {
        "feedback-metadata-reextract-mitra-s1", "feedback-metadata-reextract-mitra-s2",
        "feedback-metadata-reextract-mitra-s3"}
    assert all(wf == "FeedbackMetadataReextractionWorkflow" for wf, _, _ in client.started)
    assert all(p["dry_run"] is False for _, p, _ in client.started)
    assert out["submissions"]["processed"] == 2 and out["submissions"]["failed"] == 1
    assert out["errors"] == {"LlmCallError": 1}
    assert out["submissions"]["llm_calls"] == 2 and out["tokens"] == {"prompt": 20, "completion": 8}
    assert out["fields"]["gender"]["top_values"] == {"Female": 1, "Male": 1}
    assert out["fields"]["district"]["distinct_values"] == 2 and "top_values" not in out["fields"]["district"]
    assert "skipped" in out["pii"]


def test_temporal_needs_metadata_only(capsys):
    with pytest.raises(SystemExit):
        tool.main(["run", "--tenant-code", "mitra", "--session-type", "Youth_Voice", "--temporal"])
    assert "--temporal needs --metadata-only" in capsys.readouterr().err


# ------------------------------------------------------------------------------------------------ the reprocess script

def _reprocess_args(*extra):
    return reprocess.build_parser().parse_args(["--tenant-code", "mitra", "--apply", *extra])


def test_the_reprocess_always_runs_metadata_only_through_temporal_by_default():
    command = reprocess.run_command("Youth_Voice", _reprocess_args())
    assert "--metadata-only" in command and "--temporal" in command
    command = reprocess.run_command("Youth_Voice", _reprocess_args("--workflow-timeout", "900"))
    assert command[command.index("--workflow-timeout") + 1] == "900"


def test_no_temporal_still_runs_metadata_only():
    command = reprocess.run_command("Youth_Voice", _reprocess_args("--no-temporal"))
    assert "--metadata-only" in command and "--temporal" not in command


def test_the_report_states_the_scope_and_the_runner():
    configs = [{"session_type": "Youth_Voice", "program_id": "p", "version": 2, "change_note": "",
                "config": {"prompt_name": "Feedback Metadata Extraction - Youth", "fields": []}}]
    calls = []

    def runner(command):
        calls.append(command)
        if command[0] == "show-config":
            return SimpleNamespace(returncode=0, stdout=json.dumps(configs), stderr="")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"submissions": {"failed": 0}}), stderr="")

    def database(args, session_types, prompt_names, want_failed):
        return {"Feedback Metadata Extraction - Youth": {"version": 3, "change_note": ""}}, []

    code, report = reprocess.execute(_reprocess_args("--session-type", "Youth_Voice"), runner=runner, database=database)
    assert code == 0 and report["runner"] == "temporal" and "no PII" in report["scope"]
    assert "--metadata-only" in calls[-1] and "--temporal" in calls[-1]


# ------------------------------------------------------------------------------------------------ --submission-id

def test_a_submission_id_with_a_comma_is_one_id_and_the_flag_repeats_for_several():
    args = _reprocess_args("--submission-id", "11,189", "--submission-id", " 12,221 ", "--submission-id", "11,189")
    command = reprocess.run_command("Youth_Voice", args)
    passed = [command[i + 1] for i, part in enumerate(command) if part == "--submission-id"]
    assert passed == ["11,189", "12,221"]                       # whole ids, duplicates dropped
    assert "--submission-id" not in reprocess.run_command("Youth_Voice", _reprocess_args())


def test_an_empty_submission_id_is_refused(capsys):
    with pytest.raises(SystemExit):
        _reprocess_args("--submission-id", "  ")
    assert "cannot be empty" in capsys.readouterr().err


def test_the_tool_selects_ids_with_commas_whole():
    seen = {}

    class Conn:
        async def fetch(self, sql, *params):
            seen["sql"], seen["params"] = sql, params
            return [{"submission_id": "11,189"}]

    args = tool.build_parser().parse_args(["run", "--session-type", "General_Public_Voice_V2", "--tenant-code", "mitra",
                                           "--submission-id", "11,189", "--submission-id", "12,221"])
    assert args.submission_id == ["11,189", "12,221"]
    asyncio.run(tool._select_submissions(Conn(), "mitra", "General_Public_Voice_V2", args.submission_id, False, None))
    assert "fs.submission_id = ANY($3::text[])" in seen["sql"] and seen["params"][2] == ["11,189", "12,221"]
    asyncio.run(tool._select_submissions(Conn(), "mitra", "General_Public_Voice_V2", "11,189", False, None))
    assert seen["params"][2] == ["11,189"]


def test_retry_failed_is_limited_to_the_given_sessions_too():
    seen = {}

    class Conn:
        async def fetch(self, sql, *params):
            seen["sql"], seen["params"] = sql, params
            return []

    asyncio.run(reprocess.failed_sessions(Conn(), "mitra", ["Youth_Voice"], ["11,189"]))
    assert "submission_id = ANY($3::text[])" in seen["sql"] and seen["params"][2] == ["11,189"]
    asyncio.run(reprocess.failed_sessions(Conn(), "mitra", ["Youth_Voice"]))
    assert "$3" not in seen["sql"] and len(seen["params"]) == 2
