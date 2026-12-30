"""
Real-Postgres tests of the feedback_translation step (the unit side: tests/test_feedback_translation_step.py): what is
stored and what is never overwritten, the per-answer record in meta_data.translation, the attempts and the
translation_failed state, the extraction guard against a real config and submission, and the retry sweep.

The engine and the TaaS client are fakes (no network). Opt-in: skipped unless FEEDBACK_TEST_DATABASE_URL names a
Postgres server (tests/pg_support.py creates a scratch database for this file and drops it afterwards). Synthetic data only.
"""
import asyncio
import json
import uuid

import asyncpg
import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

import pg_support
import app.temporal.feedback_extraction_activity as extraction_activity
import app.temporal.feedback_translation_activity as step
from app.config import settings
from app.database.db import db
from app.database.feedback_translation_operations import (
    TranslationSetupError,
    load_translation_inputs,
    save_translation_results,
    translation_guard_problem,
)
from app.database.operations import claim_submission_for_retry, fetch_retryable_submissions, insert_or_update_submission
from app.services.translation.types import (
    ERROR_AUTH, ERROR_SERVICE, STATUS_FAILED, STATUS_NEEDS_REVIEW, STATUS_OK, AnswerResult)
from seed_support import FEEDBACK_PROGRAM_NAME, PERSONAS, seed_config

DSN = pg_support.SERVER_URL
pytestmark = pytest.mark.skipif(
    DSN is None or DSN == "", reason="FEEDBACK_TEST_DATABASE_URL not set (real Postgres required)")

YOUTH = PERSONAS["Youth"]
# the block must carry the service and the provider + model of each task (required, no default in the code)
TRANSLATION_BLOCK = {"service": "taas",
                     "translation": {"provider": "test-provider", "model": "test/translation-model-v1"},
                     "transliteration": {"provider": "test-provider", "model": "test/transliteration-model-v2"},
                     "max_attempts": 3}
RECORD = dict(service="taas", translation_provider="p", translation_model="t", transliteration_provider="p",
              transliteration_model="x", glossary="off")


def _run(body):
    """Runs `body(conn, pool)` on a scratch database: schema, tenant 'mitra', seed, the Youth Google Forms config with the
    translation step and a block, db.pool pointing at it."""
    async def main():
        conn = await asyncpg.connect(DSN)
        pool = None
        try:
            await conn.execute(pg_support.schema_sql())
            await conn.execute("INSERT INTO tenant (name, code) VALUES ('Mitra', 'mitra') ON CONFLICT (code) DO NOTHING")
            await conn.execute("DELETE FROM submissions WHERE tenant_code = 'mitra'")
            await conn.execute("DELETE FROM config_version")
            await conn.execute("DELETE FROM config")
            await seed_config(conn)
            await _set_gforms_config(conn, ["feedback_translation", "feedback_metadata_extraction"], TRANSLATION_BLOCK)
            pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
            db.pool = pool
            return await body(conn, pool)
        finally:
            db.pool = None
            if pool is not None:
                await pool.close()
            await conn.execute("DELETE FROM submissions WHERE tenant_code = 'mitra'")
            await conn.close()
    return asyncio.run(main())


async def _set_gforms_config(conn, step_names, block):
    await conn.execute(
        """
        UPDATE config_version SET config = config || jsonb_build_object('process_steps', $1::jsonb, 'translation', $2::jsonb)
        WHERE is_active AND config_id IN (
            SELECT id FROM config WHERE config_type = 'feedback_upload' AND config_source = 'google_forms'
                                       AND session_type = $3)
        """,
        json.dumps([{"name": n} for n in step_names]), json.dumps(block), YOUTH["session_type"])


def _event(answers, source="google_forms", language="hi"):
    """A form response: one question row and one answer row per entry of `answers` (sequences 1,2 / 3,4 / ...)."""
    sid = str(uuid.uuid4())
    messages = []
    for index, text in enumerate(answers):
        question_sequence = 2 * index + 1
        messages.append({"sequence": question_sequence, "questionKey": f"Q{index}", "isFollowUp": False,
                         "message": f"Question {index}?", "translatedMessage": None, "messageAt": None,
                         "parentSequence": None})
        messages.append({"sequence": question_sequence + 1, "questionKey": f"Q{index}", "isFollowUp": False,
                         "message": text, "translatedMessage": None, "messageAt": None,
                         "parentSequence": question_sequence})
    return {
        "submissionId": sid, "sessionId": sid, "submissionType": "feedback", "tenantCode": "mitra",
        "eventType": "create", "eventPublishedAt": "2026-11-10T00:00:00.000Z",
        "tags": {"programId": YOUTH["program_id"], "programName": FEEDBACK_PROGRAM_NAME,
                 "leaderCategoryId": YOUTH["leader_category_id"], "leaderCategoryName": "Youth",
                 "state": None, "district": None, "source": source},
        "data": {"source": source, "adapter": "wide_form", "sessionType": YOUTH["session_type"],
                 "questionnaireVersion": "V1", "language": language, "completionStatus": "COMPLETED",
                 "submissionDate": "2026-11-10T08:00:00.000Z", "sourceRef": f"ref-{uuid.uuid4().hex}",
                 "messages": messages},
    }


async def _store(conn, answers, **kwargs):
    event = _event(answers, **kwargs)
    await insert_or_update_submission(conn, event)
    return event["submissionId"]


async def _translations(conn, sid):
    rows = await conn.fetch(
        "SELECT sequence, message, translated_message FROM feedbacks WHERE submission_id = $1 AND parent_id IS NOT NULL "
        "ORDER BY sequence", sid)
    return {r["sequence"]: r["translated_message"] for r in rows}


async def _meta(conn, sid):
    raw = await conn.fetchval("SELECT meta_data FROM feedback_submissions WHERE submission_id = $1", sid)
    return json.loads(raw) if isinstance(raw, str) else raw


class FakeClient:
    def __init__(self):
        self.calls = []

    async def translate(self, texts, src, tgt="en"):
        self.calls.append(list(texts))
        return [f"EN({t})" for t in texts]

    async def transliterate(self, texts, src, tgt):
        raise AssertionError("not used")


class Env:
    """A fake engine + client factory: answers starting 'hi:' are translated through the client, 'bad:' ones fail
    while `failing` is True, everything else is English. Records what the engine was given."""

    def __init__(self):
        self.failing = True
        self.clients = []
        self.sent = []

    def factory(self):
        self.clients.append(FakeClient())
        return self.clients[-1]

    async def translate(self, answers, config, client):
        self.sent.append([a.sequence for a in answers])
        out = []
        for a in answers:
            if a.text.startswith("bad:") and self.failing:
                out.append(AnswerResult(a.sequence, "native", STATUS_FAILED, None, "translate", "hi", "service_unavailable"))
            elif a.text.startswith(("hi:", "bad:")):
                (translated,) = await client.translate([a.text], "hi")
                out.append(AnswerResult(a.sequence, "native", STATUS_OK, translated, "translate", "hi"))
            else:
                out.append(AnswerResult(a.sequence, "english", STATUS_OK, None, None, None))
        return out

    async def run(self, pool, sid):
        return await step.translate_submission(pool, sid, "mitra", client_factory=self.factory, translate_fn=self.translate)


def test_english_only_submission_makes_no_client_and_no_call_and_still_records_success():
    async def body(conn, pool):
        sid = await _store(conn, ["Yes", "Delhi", "17"])
        env = Env()
        result = await env.run(pool, sid)
        assert env.clients == [] and result["client_created"] is False
        assert await _translations(conn, sid) == {2: None, 4: None, 6: None}
        meta = (await _meta(conn, sid))["translation"]
        assert meta["status"] == "success" and meta["attempts"] == 1
        assert set(meta["cells"]) == {"2", "4", "6"} and all(c["kind"] == "english" for c in meta["cells"].values())
        again = await env.run(pool, sid)                         # a finished step is not run again
        assert env.sent == [[2, 4, 6]] and again["attempts"] == 1
        assert (await _meta(conn, sid))["translation"]["attempts"] == 1
    _run(body)


# NEW: a native-header question row keeps its original message and its config English; the step never reads or writes it
def test_question_rows_with_a_native_header_are_never_sent_nor_changed_by_the_step():
    async def body(conn, pool):
        event = _event(["hi:namaste", "Yes"])
        for m in event["data"]["messages"]:
            if m["parentSequence"] is None:
                m["message"] = "NATIVE-HEADER-" + str(m["sequence"])
                m["translatedMessage"] = "English question " + str(m["sequence"])
        await insert_or_update_submission(conn, event)
        sid = event["submissionId"]
        env = Env()
        await env.run(pool, sid)
        assert env.sent == [[2, 4]]                              # answers only: no question sequence went to the engine
        rows = await conn.fetch(
            "SELECT sequence, message, translated_message FROM feedbacks WHERE submission_id = $1 AND parent_id IS NULL "
            "ORDER BY sequence", sid)
        assert [(r["message"], r["translated_message"]) for r in rows] == [
            ("NATIVE-HEADER-1", "English question 1"), ("NATIVE-HEADER-3", "English question 3")]
        assert (await _translations(conn, sid)) == {2: "EN(hi:namaste)", 4: None}
        assert set((await _meta(conn, sid))["translation"]["cells"]) == {"2", "4"}
    _run(body)


def test_a_translation_is_written_once_and_never_overwritten_and_other_meta_keys_survive():
    async def body(conn, pool):
        sid = await _store(conn, ["hi:namaste", "Yes", "hi:dilli"])
        await conn.execute(
            "UPDATE feedback_submissions SET meta_data = $2::jsonb WHERE submission_id = $1", sid,
            json.dumps({"bot_id": "b1", "extraction": {"run_at": "x", "pii_types": []}}))
        env = Env()
        await env.run(pool, sid)
        assert await _translations(conn, sid) == {2: "EN(hi:namaste)", 4: None, 6: "EN(hi:dilli)"}
        meta = await _meta(conn, sid)
        assert meta["bot_id"] == "b1" and meta["extraction"] == {"run_at": "x", "pii_types": []}
        assert meta["translation"]["service"] == "taas" and meta["translation"]["status"] == "success"
        assert meta["translation"]["cells"]["2"] == {"kind": "native", "method": "translate", "src": "hi", "status": "ok"}
        assert "namaste" not in json.dumps(meta["translation"]) and "EN(" not in json.dumps(meta["translation"])
        # a corrected value is kept by a rerun, even when the record is gone (an operator forced the step again)
        await conn.execute("UPDATE feedbacks SET translated_message = 'Corrected' WHERE submission_id = $1 AND sequence = 2", sid)
        await conn.execute("UPDATE feedback_submissions SET meta_data = meta_data - 'translation' WHERE submission_id = $1", sid)
        env2 = Env()
        await env2.run(pool, sid)
        assert (await _translations(conn, sid))[2] == "Corrected" and env2.sent == [[4]]   # 4 is English (re-classified locally); 6 has a stored text
        # and the guarded UPDATE itself never replaces a stored text
        written = await save_translation_results(
            conn, submission_id=sid, tenant_code="mitra", max_attempts=3, **RECORD,
            results=[AnswerResult(2, "native", STATUS_OK, "Overwritten", "translate", "hi")])
        assert written.stored == 0 and (await _translations(conn, sid))[2] == "Corrected"
        assert (await _meta(conn, sid))["bot_id"] == "b1"
    _run(body)


def test_a_taas_run_records_the_service_and_the_provider_and_model_of_each_task():
    async def body(conn, pool):
        sid = await _store(conn, ["hi:namaste", "Yes"])
        written = await save_translation_results(
            conn, submission_id=sid, tenant_code="mitra", max_attempts=3, service="taas",
            translation_model="m-translate", transliteration_model="m-translit",
            translation_provider="bhashini", transliteration_provider="google", glossary="off",
            results=[AnswerResult(2, "native", STATUS_OK, "Hello", "translate", "hi")])
        assert written.stored == 1
        meta = (await _meta(conn, sid))["translation"]
        assert (meta["service"], meta["translation_provider"], meta["translation_model"]) == ("taas", "bhashini", "m-translate")
        assert (meta["transliteration_provider"], meta["transliteration_model"]) == ("google", "m-translit")
        assert meta["glossary"] == "off"
    _run(body)


def test_the_glossary_mode_and_the_cells_it_acted_on_are_recorded_without_any_word():
    async def body(conn, pool):
        sid = await _store(conn, ["kn:vyavasaya", "kn:shale"])
        await save_translation_results(
            conn, submission_id=sid, tenant_code="mitra", max_attempts=3, service="taas", translation_model="m-translate",
            transliteration_model="m-translit", translation_provider="bhashini", transliteration_provider="bhashini",
            glossary="flag", results=[
                AnswerResult(2, "native", STATUS_NEEDS_REVIEW, "business", "translate", "kn", glossary="flagged"),
                AnswerResult(4, "native", STATUS_OK, "School", "translate", "kn")])
        meta = (await _meta(conn, sid))["translation"]
        assert meta["glossary"] == "flag"
        assert meta["cells"]["2"]["glossary"] == "flagged" and meta["cells"]["2"]["status"] == "needs_review"
        assert "glossary" not in meta["cells"]["4"]
        assert meta["status"] == "success"                         # needs_review is a finished status
        assert (await _translations(conn, sid))[2] == "business"   # the text is stored as the model wrote it
    _run(body)


def test_one_failed_cell_keeps_the_others_fails_the_step_and_counts_attempts_until_translation_failed():
    async def body(conn, pool):
        sid = await _store(conn, ["hi:a", "bad:b", "hi:c"])
        await conn.execute("UPDATE feedback_submissions SET meta_data = '{\"keep\": 1}'::jsonb WHERE submission_id = $1", sid)
        env = Env()
        with pytest.raises(step.TranslationFailedError, match=r"\[4\]"):
            await env.run(pool, sid)
        assert await _translations(conn, sid) == {2: "EN(hi:a)", 4: None, 6: "EN(hi:c)"}
        meta = await _meta(conn, sid)
        assert meta["keep"] == 1 and meta["translation"]["status"] == "failed" and meta["translation"]["attempts"] == 1
        assert meta["translation"]["cells"]["4"]["status"] == "failed"
        with pytest.raises(step.TranslationFailedError):          # the 2nd run sends ONLY the failed cell
            await env.run(pool, sid)
        assert env.sent == [[2, 4, 6], [4]]
        assert (await _meta(conn, sid))["translation"]["attempts"] == 2
        with pytest.raises(step.TranslationFailedError, match="translation_failed"):   # max_attempts 3 reached
            await env.run(pool, sid)
        meta = (await _meta(conn, sid))["translation"]
        assert meta["status"] == "translation_failed" and meta["attempts"] == 3
        assert (await _translations(conn, sid))[2] == "EN(hi:a)" and len(env.clients) == 1   # only the first run made a call; the later ones failed before any
        # a manual retry once the service is back: a new budget, only the failed cell is sent, success
        env.failing = False
        await env.run(pool, sid)
        meta = (await _meta(conn, sid))["translation"]
        assert meta["status"] == "success" and meta["attempts"] == 1 and env.sent[-1] == [4]
        assert (await _translations(conn, sid))[4] == "EN(bad:b)"
    _run(body)


def test_a_late_failed_save_never_undoes_a_cell_another_run_finished():
    async def body(conn, pool):
        sid = await _store(conn, ["hi:a", "bad:b", "hi:c"])
        gate = asyncio.Event()
        loaded = asyncio.Event()
        late_env = Env()

        async def late_translate(answers, config, client):       # run A: loaded its todo, then stalls, then fails seq 4
            loaded.set()
            await gate.wait()
            return [AnswerResult(a.sequence, "native", STATUS_FAILED, None, "translate", "hi", "service_unavailable",
                                 ERROR_SERVICE) for a in answers]
        run_a = asyncio.create_task(step.translate_submission(
            pool, sid, "mitra", client_factory=late_env.factory, translate_fn=late_translate))
        await loaded.wait()
        run_b = Env()
        run_b.failing = False
        await run_b.run(pool, sid)                                # run B stores every translation
        assert await _translations(conn, sid) == {2: "EN(hi:a)", 4: "EN(bad:b)", 6: "EN(hi:c)"}
        gate.set()
        result = await run_a                                      # A's late save: nothing is failed any more
        assert result["translation_status"] == "success"
        meta = (await _meta(conn, sid))["translation"]
        assert meta["status"] == "success" and all(c["status"] == "ok" for c in meta["cells"].values())
        assert await _translations(conn, sid) == {2: "EN(hi:a)", 4: "EN(bad:b)", 6: "EN(hi:c)"}
        later = Env()                                             # a later run is a no-op success
        again = await later.run(pool, sid)
        assert again["translation_status"] == "success" and later.sent == []
    _run(body)


def test_a_stored_translation_makes_its_failed_cell_finished_and_the_step_does_not_raise_again():
    async def body(conn, pool):
        sid = await _store(conn, ["hi:a", "bad:b"])
        env = Env()
        with pytest.raises(step.TranslationFailedError):
            await env.run(pool, sid)
        assert (await _meta(conn, sid))["translation"]["cells"]["4"]["status"] == "failed"
        await conn.execute("UPDATE feedbacks SET translated_message = 'By hand' WHERE submission_id = $1 AND sequence = 4", sid)
        again = Env()
        result = await again.run(pool, sid)                       # empty todo, no finished-cell record for 4: still success
        assert again.sent == [] and result["translation_status"] == "success" and result["sent"] == 0
        meta = (await _meta(conn, sid))["translation"]
        assert meta["status"] == "success" and meta["cells"]["4"]["status"] == "ok"
        assert (await _translations(conn, sid))[4] == "By hand"
        async with pool.acquire() as c:
            assert await translation_guard_problem(c, sid, "mitra") is None
    _run(body)


def test_auth_failures_fail_the_step_without_using_attempts_and_never_reach_translation_failed():
    async def body(conn, pool):
        sid = await _store(conn, ["hi:a", "bad:b"])

        async def rejected(answers, config, client):
            return [AnswerResult(a.sequence, "native", STATUS_FAILED, None, "translate", "hi", "rejected", ERROR_AUTH)
                    for a in answers]
        for _ in range(5):                                        # more runs than max_attempts (3)
            with pytest.raises(TranslationSetupError, match=r"TaaS rejected the credentials \(HTTP 401/403\)"):
                await step.translate_submission(pool, sid, "mitra", client_factory=Env().factory, translate_fn=rejected)
        meta = (await _meta(conn, sid))["translation"]
        assert meta["status"] == "failed" and meta["attempts"] == 0
        async with pool.acquire() as c:
            assert "status: failed" in await translation_guard_problem(c, sid, "mitra")
        env = Env()                                               # the token is fixed: the step runs and gets its attempt
        env.failing = False
        await env.run(pool, sid)
        meta = (await _meta(conn, sid))["translation"]
        assert meta["status"] == "success" and meta["attempts"] == 1
    _run(body)


def test_load_is_tenant_scoped_and_reads_answers_language_and_config():
    async def body(conn, pool):
        sid = await _store(conn, ["hi:a", "Yes"], language="kn")
        async with pool.acquire() as c:
            inputs = await load_translation_inputs(c, sid, "mitra")
            assert [a["sequence"] for a in inputs.answers] == [2, 4] and inputs.language == "kn"
            assert inputs.translation_meta is None and inputs.upload_config["translation"] == TRANSLATION_BLOCK
            with pytest.raises(TranslationSetupError, match="not a stored feedback session"):
                await load_translation_inputs(c, sid, "other_tenant")
            with pytest.raises(TranslationSetupError):
                await save_translation_results(c, submission_id=sid, tenant_code="other_tenant", results=[], max_attempts=1,
                                               **RECORD)
    _run(body)


def test_the_translation_activity_runs_against_the_database_with_a_token_and_a_fake_engine(monkeypatch):
    async def body(conn, pool):
        sid = await _store(conn, ["hi:a", "Yes"])
        env = Env()
        monkeypatch.setattr(settings, "TAAS_URL", "https://taas.example.org")
        monkeypatch.setattr(settings, "TAAS_TENANT_ID", "mitra")
        monkeypatch.setattr(settings, "TAAS_TOKEN", type(settings.TAAS_TOKEN)("svc_synthetic-token"))
        monkeypatch.setattr(step, "default_client_factory", lambda config, **_: env.factory())
        monkeypatch.setattr(step, "translate_answers", env.translate)
        out = await ActivityEnvironment().run(step.feedback_translation_activity, {
            "submission_id": sid, "tenant_code": "mitra", "analysis_type": "feedback_translation"})
        assert out["status"] == "success" and (await _translations(conn, sid))[2] == "EN(hi:a)"
        monkeypatch.setattr(settings, "TAAS_TOKEN", type(settings.TAAS_TOKEN)(""))
        with pytest.raises(ApplicationError) as caught:
            await ActivityEnvironment().run(step.feedback_translation_activity, {"submission_id": sid, "tenant_code": "mitra"})
        assert caught.value.non_retryable is True and caught.value.type == "TranslationSetupError"
    _run(body)


# ------------------------------------------------------------------------------------------------ extraction guard

def test_the_extraction_guard_follows_the_stored_translation_status_and_ignores_personas_without_the_step():
    async def body(conn, pool):
        sid = await _store(conn, ["hi:a", "Yes"])
        async with pool.acquire() as c:
            assert "status: not run" in await translation_guard_problem(c, sid, "mitra")
        for status, blocked in (("failed", True), ("translation_failed", True), ("success", False)):
            await conn.execute(
                "UPDATE feedback_submissions SET meta_data = jsonb_build_object('translation', jsonb_build_object('status', $2::text)) "
                "WHERE submission_id = $1", sid, status)
            async with pool.acquire() as c:
                assert (await translation_guard_problem(c, sid, "mitra") is not None) is blocked
        # the same persona with a config that does not list the step (or only has the block): extraction is unaffected
        await conn.execute("UPDATE feedback_submissions SET meta_data = NULL WHERE submission_id = $1", sid)
        for names in (["feedback_metadata_extraction"], []):
            await _set_gforms_config(conn, names, TRANSLATION_BLOCK)
            async with pool.acquire() as c:
                assert await translation_guard_problem(c, sid, "mitra") is None
    _run(body)


def test_the_extraction_activity_refuses_an_untranslated_submission_before_any_llm_call(monkeypatch):
    async def body(conn, pool):
        sid = await _store(conn, ["hi:a"])

        def no_llm(*args, **kwargs):
            raise AssertionError("no LLM call may be made")
        monkeypatch.setattr(extraction_activity, "extract_submission", no_llm)
        with pytest.raises(ApplicationError) as caught:
            await ActivityEnvironment().run(extraction_activity.feedback_metadata_extraction_activity,
                                            {"submission_id": sid, "tenant_code": "mitra"})
        assert caught.value.non_retryable is True and caught.value.type == "TranslationNotFinishedError"
        assert "hi:a" not in caught.value.message
        assert await conn.fetchval("SELECT status FROM submissions WHERE submission_id = $1", sid) != "processing"
    _run(body)


# ------------------------------------------------------------------------------------------------ retry sweep

def test_the_retry_sweep_skips_translation_failed_but_takes_an_ordinary_failed_translation():
    async def body(conn, pool):
        exhausted = await _store(conn, ["bad:a"])
        ordinary = await _store(conn, ["bad:b"])
        english = await _store(conn, ["Yes"])
        mitra_like = await _store(conn, ["Yes"], source="google_forms")
        await conn.execute("UPDATE submissions SET status = 'failed'")
        await conn.execute(
            "UPDATE feedback_submissions SET meta_data = jsonb_build_object('translation', jsonb_build_object('status', 'translation_failed')) "
            "WHERE submission_id = $1", exhausted)
        await conn.execute(
            "UPDATE feedback_submissions SET meta_data = jsonb_build_object('translation', jsonb_build_object('status', 'failed')) "
            "WHERE submission_id = $1", ordinary)
        async with pool.acquire() as c:
            rows = await fetch_retryable_submissions(c, "mitra", 50)
        ids = {r["submission_id"] for r in rows}
        assert exhausted not in ids
        assert {ordinary, english, mitra_like} <= ids
        # a manual retry reads the row directly (not through the sweep query), so it is still possible
        from app.database.operations import fetch_retryable_submission_for_retry
        async with pool.acquire() as c:
            assert await fetch_retryable_submission_for_retry(c, exhausted, exhausted, "mitra") is not None
    _run(body)


def test_a_manual_retry_of_translation_failed_gets_a_fresh_global_budget_and_an_ordinary_failure_does_not():
    async def body(conn, pool):
        exhausted = await _store(conn, ["bad:a"])
        ordinary = await _store(conn, ["bad:b"])
        await conn.execute(
            "UPDATE submissions SET status = 'failed', process_status = jsonb_build_object('retry_attempt', 5)")
        await conn.execute(
            "UPDATE feedback_submissions SET meta_data = jsonb_build_object('translation', jsonb_build_object('status', 'translation_failed')) "
            "WHERE submission_id = $1", exhausted)
        await conn.execute(
            "UPDATE feedback_submissions SET meta_data = jsonb_build_object('translation', jsonb_build_object('status', 'failed')) "
            "WHERE submission_id = $1", ordinary)
        async with pool.acquire() as c:
            assert await claim_submission_for_retry(c, ordinary, "mitra") is None          # the global cap of 5 still holds
            claimed = await claim_submission_for_retry(c, exhausted, "mitra")
        assert claimed is not None and claimed["retry_attempt"] == 1                      # fresh: the counter restarts
        assert claimed["process_status"]["retry_attempt"] == 1
        stored = await conn.fetchval("SELECT (process_status->>'retry_attempt')::int FROM submissions WHERE submission_id = $1", exhausted)
        assert stored == 1
    _run(body)


def test_the_claim_still_refuses_a_submission_that_is_neither_failed_nor_processing():
    async def body(conn, pool):
        done = await _store(conn, ["bad:a"])
        await conn.execute("UPDATE submissions SET status = 'success'")
        await conn.execute(
            "UPDATE feedback_submissions SET meta_data = jsonb_build_object('translation', jsonb_build_object('status', 'translation_failed')) "
            "WHERE submission_id = $1", done)
        async with pool.acquire() as c:
            assert await claim_submission_for_retry(c, done, "mitra") is None
    _run(body)
