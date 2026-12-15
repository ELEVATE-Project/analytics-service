"""
Real-Postgres tests of the statement category activity's llm_logs rows: every LLM fallback call (SetFit below its
threshold) writes one row, with its tokens and the provider's extras, 'failed' when the call raised or the answer was
not valid JSON; a statement SetFit resolves on its own makes no call and no row. The SetFit model is replaced by a
stub and the LLM by a fake: no model download, no network. SYNTHETIC statements only.

Opt-in: skipped unless FEEDBACK_TEST_DATABASE_URL names a Postgres server (tests/pg_support.py creates a scratch
database of its own for this file and drops it afterwards).
"""
import asyncio
import json
import uuid
from pathlib import Path

import asyncpg
import pytest

import pg_support
import app.services.llm as llm
import app.temporal.statement_category_activity as sca
from app.config import settings
from app.database.db import SEED_PROMPTS_FILE, db
from app.database.operations import insert_or_update_submission

DSN = pg_support.SERVER_URL
pytestmark = pytest.mark.skipif(
    DSN is None or DSN == "", reason="FEEDBACK_TEST_DATABASE_URL not set (real Postgres required)")

EVENT = Path(__file__).parent / "kafka_events" / "create" / "create_discussion.json"
CHALLENGES = ["Children walk twelve kilometres to the nearest high school.",
              "The school has no toilet for girls."]
SOLUTIONS = ["The panchayat will arrange a van for the girls."]
OPENROUTER_USAGE = {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150, "cost": 0.0001,
                    "is_byok": False, "completion_tokens_details": {"reasoning_tokens": 12}}
BEDROCK_USAGE = {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150, "input_tokens_uncached": 2,
                 "cache_read_input_tokens": 0, "cache_write_input_tokens": 118, "stop_reason": "end_turn"}


def _answer(category="Challenge", confidence=0.9):
    return json.dumps({"category": category, "confidence": confidence, "justification": "because"})


def _run(body):
    """Runs `body(conn, submission_id)` on a scratch database with the schema, tenant, seeded prompts and one stored discussion."""
    async def main():
        conn = await asyncpg.connect(DSN)
        pool = None
        try:
            await conn.execute(pg_support.schema_sql())
            await conn.execute("INSERT INTO tenant (name, code) VALUES ('Mitra', 'mitra') ON CONFLICT (code) DO NOTHING")
            # identical statement text in an earlier test would make these statements duplicates (children): start clean
            await conn.execute("DELETE FROM analysis_results")
            await conn.execute("DELETE FROM statements")
            await conn.execute("DELETE FROM submissions WHERE tenant_code = 'mitra'")
            await conn.execute("DELETE FROM llm_logs")
            await conn.execute("DELETE FROM prompt_version")
            await conn.execute("DELETE FROM prompts")
            await conn.execute(SEED_PROMPTS_FILE.read_text(encoding="utf-8"))
            event = json.loads(EVENT.read_text())
            sid = f"cat-{uuid.uuid4().hex[:10]}"
            event["submissionId"] = sid
            event["sessionId"] = f"sess-{sid}"
            event["data"].update(imageUrls=[], pdfUrls=None, transcriptLink=None, challenges=CHALLENGES, solutions=SOLUTIONS)
            await insert_or_update_submission(conn, event)
            pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
            db.pool = pool
            return await body(conn, sid)
        finally:
            db.pool = None
            if pool is not None:
                await pool.close()
            await conn.close()
    return asyncio.run(main())


@pytest.fixture(autouse=True)
def _no_setfit(monkeypatch):
    """SetFit is below its threshold for every statement unless a test says otherwise (so the LLM fallback runs)."""
    monkeypatch.setattr(sca, "load_setfit_model", lambda *a, **k: None)
    monkeypatch.setattr(sca, "predict_setfit_batch", lambda model, texts: (["Other"] * len(texts), [0.0] * len(texts)))
    monkeypatch.setattr(settings, "LLM_MODEL", "")
    monkeypatch.setattr(settings, "OPENROUTER_MODEL", "vendor/default-model")
    # the app's own default threshold is 0.0 (SetFit is never doubted), so without this the LLM fallback runs only on a
    # developer's .env that sets SETFIT_CONFIDENCE_THRESHOLD (as .env.example does): pin it so CI and a laptop agree
    monkeypatch.setattr(settings, "SETFIT_CONFIDENCE_THRESHOLD",
                        {"challenge": 0.90, "solution or action": 0.80, "other": 0.70})


def _fake_llm(monkeypatch, answers):
    """Replaces the provider seam; `answers` is called with the prompt and returns (text, usage) or raises."""
    calls = []

    def fake(prompt, model=None, max_tokens=None, timeout=None):
        calls.append({"model": model})
        return answers(prompt)
    monkeypatch.setattr(llm, "llm_chat_completion", fake)
    return calls


async def _logs(conn, sid):
    rows = await conn.fetch("SELECT * FROM llm_logs WHERE submission_id = $1 ORDER BY called_at", sid)
    return [dict(r) for r in rows]


def test_every_fallback_call_writes_one_log_row_with_its_tokens_and_extras(monkeypatch):
    calls = _fake_llm(monkeypatch, lambda prompt: (_answer(), OPENROUTER_USAGE))

    async def body(conn, sid):
        result = await sca.statement_category_activity({"submission_id": sid, "tenant_code": "mitra"})
        logs = await _logs(conn, sid)
        prompt_id = await conn.fetchval(
            "SELECT pv.id FROM prompt_version pv JOIN prompts p ON p.id = pv.prompt_id "
            "WHERE p.name = 'Statement Category' AND pv.is_active")
        return result, logs, prompt_id
    result, logs, prompt_id = _run(body)
    assert result["llm_fallback"] == 3 and len(calls) == 3
    assert len(logs) == 3
    for row in logs:
        assert row["analysis_type"] == "statement_category"
        assert row["status"] == "success" and row["error_message"] is None
        assert (row["prompt_tokens"], row["completion_tokens"], row["total_tokens"]) == (120, 30, 150)
        assert row["model_name"] == "vendor/default-model"
        assert row["prompt_version_id"] == prompt_id
        meta = json.loads(row["meta_data"]) if isinstance(row["meta_data"], str) else row["meta_data"]
        assert meta["cost"] == 0.0001 and meta["completion_tokens_details"] == {"reasoning_tokens": 12}
        assert "prompt_tokens" not in meta and "total_tokens" not in meta


def test_a_bedrock_shaped_usage_keeps_its_own_extras(monkeypatch):
    _fake_llm(monkeypatch, lambda prompt: (_answer(), BEDROCK_USAGE))

    async def body(conn, sid):
        await sca.statement_category_activity({"submission_id": sid, "tenant_code": "mitra", "llm_model": "global.some.model"})
        return await _logs(conn, sid)
    logs = _run(body)
    assert {r["model_name"] for r in logs} == {"global.some.model"}
    meta = json.loads(logs[0]["meta_data"]) if isinstance(logs[0]["meta_data"], str) else logs[0]["meta_data"]
    assert meta == {"input_tokens_uncached": 2, "cache_read_input_tokens": 0, "cache_write_input_tokens": 118, "stop_reason": "end_turn"}
    assert logs[0]["prompt_tokens"] == 120


def test_a_statement_setfit_resolves_on_its_own_makes_no_call_and_no_log_row(monkeypatch):
    calls = _fake_llm(monkeypatch, lambda prompt: (_answer(), OPENROUTER_USAGE))
    monkeypatch.setattr(sca, "predict_setfit_batch", lambda model, texts: (["Challenge"] * len(texts), [0.99] * len(texts)))

    async def body(conn, sid):
        result = await sca.statement_category_activity({"submission_id": sid, "tenant_code": "mitra"})
        return result, await _logs(conn, sid), await conn.fetchval(
            "SELECT count(*) FROM analysis_results WHERE submission_id = $1 AND analysis_type = 'statement_category'", sid)
    result, logs, stored = _run(body)
    assert calls == [] and logs == []
    assert result["model_only"] == 3 and stored == 3


def test_only_the_low_confidence_statements_are_logged(monkeypatch):
    _fake_llm(monkeypatch, lambda prompt: (_answer(), OPENROUTER_USAGE))
    # the first two statements are confident, the third is not
    monkeypatch.setattr(sca, "predict_setfit_batch",
                        lambda model, texts: (["Challenge"] * len(texts), [0.99, 0.99, 0.10][:len(texts)]))

    async def body(conn, sid):
        await sca.statement_category_activity({"submission_id": sid, "tenant_code": "mitra"})
        return await _logs(conn, sid)
    assert len(_run(body)) == 1


def test_a_failed_provider_call_is_logged_as_failed_with_the_status_only(monkeypatch):
    def answers(prompt):
        raise llm.LlmProviderError("OpenRouter request failed with HTTP 429", 429)
    _fake_llm(monkeypatch, answers)

    async def body(conn, sid):
        result = await sca.statement_category_activity({"submission_id": sid, "tenant_code": "mitra"})
        stored = await conn.fetch(
            "SELECT llm_prediction, llm_confidence_score FROM analysis_results WHERE submission_id = $1 AND analysis_type = 'statement_category'", sid)
        return result, await _logs(conn, sid), stored
    result, logs, stored = _run(body)
    assert result["status"] == "success"
    assert len(logs) == 3 and {r["status"] for r in logs} == {"failed"}
    assert {r["error_message"] for r in logs} == {"OpenRouter request failed with HTTP 429"}
    assert {(r["prompt_tokens"], r["completion_tokens"]) for r in logs} == {(0, 0)}
    assert {(r["llm_prediction"], r["llm_confidence_score"]) for r in stored} == {("Other", 0.0)}   # unchanged behaviour


def test_an_unexpected_exception_logs_only_its_class_never_its_text(monkeypatch):
    def answers(prompt):
        raise ValueError("respondent words that must not be logged")
    _fake_llm(monkeypatch, answers)

    async def body(conn, sid):
        await sca.statement_category_activity({"submission_id": sid, "tenant_code": "mitra"})
        stored = await conn.fetch(
            "SELECT justification FROM analysis_results WHERE submission_id = $1 AND analysis_type = 'statement_category'", sid)
        return await _logs(conn, sid), [r["justification"] for r in stored]
    logs, justifications = _run(body)
    assert {r["error_message"] for r in logs} == {"ValueError"}
    assert "respondent" not in json.dumps([r["error_message"] for r in logs])
    # the stored justification is as safe as the log row: the exception class, not its text
    assert set(justifications) == {"LLM error: ValueError"}


def test_an_answer_that_is_not_json_is_a_failed_row_that_keeps_its_tokens(monkeypatch):
    _fake_llm(monkeypatch, lambda prompt: ("this is not json", OPENROUTER_USAGE))

    async def body(conn, sid):
        await sca.statement_category_activity({"submission_id": sid, "tenant_code": "mitra"})
        return await _logs(conn, sid)
    logs = _run(body)
    assert len(logs) == 3 and {r["status"] for r in logs} == {"failed"}
    assert {r["error_message"] for r in logs} == {"LLM response was not valid JSON"}
    assert {(r["prompt_tokens"], r["completion_tokens"]) for r in logs} == {(120, 30)}


def test_the_log_rows_and_the_results_are_written_together(monkeypatch):
    """A log write that fails rolls the classifications back too: no half-written step."""
    _fake_llm(monkeypatch, lambda prompt: (_answer(), OPENROUTER_USAGE))

    async def boom(*args, **kwargs):
        raise RuntimeError("llm_logs unavailable")
    monkeypatch.setattr(sca, "insert_llm_log", boom)

    async def body(conn, sid):
        with pytest.raises(RuntimeError):
            await sca.statement_category_activity({"submission_id": sid, "tenant_code": "mitra"})
        return await conn.fetchval(
            "SELECT count(*) FROM analysis_results WHERE submission_id = $1 AND analysis_type = 'statement_category'", sid)
    assert _run(body) == 0


@pytest.mark.parametrize("message,usage", [
    ("OpenRouter response did not include content.", OPENROUTER_USAGE),
    ("Bedrock response did not include content (stop reason: max_tokens).", BEDROCK_USAGE),
])
def test_an_answer_without_content_keeps_the_tokens_it_was_billed_for(monkeypatch, message, usage):
    def answers(prompt):
        raise llm.LlmProviderError(message, usage=dict(usage))
    _fake_llm(monkeypatch, answers)

    async def body(conn, sid):
        await sca.statement_category_activity({"submission_id": sid, "tenant_code": "mitra"})
        return await _logs(conn, sid)
    logs = _run(body)
    assert len(logs) == 3 and {r["status"] for r in logs} == {"failed"}
    assert {r["error_message"] for r in logs} == {message}
    assert {(r["prompt_tokens"], r["completion_tokens"]) for r in logs} == {(120, 30)}
    meta = [json.loads(r["meta_data"]) if isinstance(r["meta_data"], str) else r["meta_data"] for r in logs]
    assert all(m is not None and "prompt_tokens" not in m for m in meta)
    if "stop reason" in message:
        assert {m["stop_reason"] for m in meta} == {"end_turn"}


def test_a_failure_without_usage_still_logs_zero_tokens_and_no_meta_data(monkeypatch):
    def answers(prompt):
        raise llm.LlmProviderError("Bedrock response did not include content (stop reason: None).", usage={})
    _fake_llm(monkeypatch, answers)

    async def body(conn, sid):
        await sca.statement_category_activity({"submission_id": sid, "tenant_code": "mitra"})
        return await _logs(conn, sid)
    logs = _run(body)
    assert {(r["prompt_tokens"], r["completion_tokens"], r["meta_data"]) for r in logs} == {(0, 0, None)}


class _ReasoningOnlyBedrock:
    """A Bedrock client whose model spent the whole output budget thinking: billed usage, no text block."""

    def converse(self, **kwargs):
        return {"output": {"message": {"content": [{"reasoningContent": {"reasoningText": {"text": "thinking"}}}]}},
                "stopReason": "max_tokens", "usage": {"inputTokens": 120, "outputTokens": 2048, "totalTokens": 2168},
                "metrics": {"latencyMs": 9}}


def test_through_the_real_bedrock_backend_a_reasoning_only_answer_keeps_its_tokens(monkeypatch):
    import app.services.llm_bedrock as llm_bedrock
    monkeypatch.setattr(settings, "LLM_PROVIDER", "bedrock")
    monkeypatch.setattr(settings, "LLM_MODEL", "global.test.model")
    monkeypatch.setattr(settings, "BEDROCK_ACCESS_KEY_ID", "FAKEKEYID")
    monkeypatch.setattr(settings, "BEDROCK_SECRET_ACCESS_KEY", "FAKESECRET")
    monkeypatch.setattr(llm_bedrock, "_client", lambda timeout: _ReasoningOnlyBedrock())

    async def body(conn, sid):
        await sca.statement_category_activity({"submission_id": sid, "tenant_code": "mitra"})
        return await _logs(conn, sid)
    logs = _run(body)
    assert len(logs) == 3 and {r["status"] for r in logs} == {"failed"}
    assert {r["error_message"] for r in logs} == {"Bedrock response did not include content (stop reason: max_tokens)."}
    assert {(r["prompt_tokens"], r["completion_tokens"]) for r in logs} == {(120, 2048)}
    meta = [json.loads(r["meta_data"]) if isinstance(r["meta_data"], str) else r["meta_data"] for r in logs]
    assert {m["stop_reason"] for m in meta} == {"max_tokens"}
