"""
Database side of the Google Forms translation step (docs/feedback-translation-plan.md), used by the Temporal activity
app/temporal/feedback_translation_activity.py and by the extraction activity's guard.

What it reads and writes, per feedback submission:
  - the ANSWER rows (feedbacks rows with parent_id NOT NULL): sequence, question_key, message (the respondent's own
    words, never changed), translated_message (the English text, written once);
  - the submission's language (feedback_submissions.language) and its meta_data.translation record;
  - the persona's feedback_upload config (found by THE RULE of app/database/feedback_operations.py: the submission's own
    tenant, program, session_type and source, else the tenant's program-less default).

`meta_data.translation` holds NO respondent text, original or translated (both live in `feedbacks`):

    {"service": "taas", "translation_provider": ..., "translation_model": ..., "transliteration_provider": ...,
     "transliteration_model": ..., "glossary": "off" | "flag" | "replace", "run_at": <iso>, "attempts": n,
     "status": "success" | "failed" | "translation_failed",
     "cells": {"<answer sequence>": {"kind": ..., "method": ..., "src": ..., "status": ...}}}

Rules:
  - A stored `translated_message` is NEVER overwritten (the UPDATE has `AND translated_message IS NULL`).
  - A cell whose stored status is finished (ok / needs_review / skipped) is not sent again; a failed cell is.
  - A finished cell never goes back to failed: a late failed result of an overlapping run does not replace it, and an
    answer with a stored `translated_message` counts as finished whatever its cell says.
  - `attempts` counts runs of the step, except a run whose every failure was a rejected token (error_kind "auth": a
    setup problem, not the submission's), which does not use up an attempt and never reaches `translation_failed`. When it reaches the config's `max_attempts` and a cell still fails, the status
    becomes `translation_failed`: the retry sweep leaves the submission alone (app/database/operations.py,
    fetch_retryable_submissions) and an operator's retry starts a new budget of attempts.
  - Every other key of feedback_submissions.meta_data (`extraction`, bot_id, ...) survives: the object is merged with ||.
Nothing in here logs respondent text; error messages name configuration and counts only.
"""
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence, Tuple

from app.services.feedback_constants import CONFIG_TYPE_FEEDBACK_UPLOAD
from app.services.translation.types import (
    FINISHED_STATUSES,
    STATUS_OK,
    AnswerIn,
    AnswerResult,
)

META_KEY = "translation"
# meta_data.translation.status
STATUS_SUCCESS = "success"
STATUS_RUN_FAILED = "failed"                   # a cell failed; the retry sweep may run the step again
STATUS_TRANSLATION_FAILED = "translation_failed"   # max_attempts reached with a failing cell: needs a manual retry
TRANSLATION_STATUSES = (STATUS_SUCCESS, STATUS_RUN_FAILED, STATUS_TRANSLATION_FAILED)
# The config keys read here (the same names as app.services.feedback_config_validation / feedback_adapter_config).
_STEPS_KEY = "process_steps"
_TRANSLATION_STEP = "feedback_translation"


class TranslationSetupError(RuntimeError):
    """
    A deterministic problem retrying cannot fix: no upload config for the submission's persona, a config without its
    `translation` block, no TaaS settings, a submission that is not a stored feedback session. The message names
    configuration, never data (the activity reports it as non-retryable).
    """


class TranslationNotFinishedError(RuntimeError):
    """The persona's config lists the translation step and the submission's translation did not finish (the extraction guard)."""


@dataclass(frozen=True)
class TranslationInputs:
    """Everything the step needs about one submission, read in one go."""
    session_type: str
    source: str
    program_id: Optional[str]
    language: Optional[str]                      # feedback_submissions.language
    answers: Tuple[Dict[str, Any], ...]          # {sequence, question_key, message, translated_message}, by sequence
    translation_meta: Optional[Dict[str, Any]]   # meta_data.translation, None when the step never ran
    upload_config: Dict[str, Any] = field(default_factory=dict)


def _as_json(value: Any) -> Any:
    """asyncpg returns JSONB as text unless a codec is registered; accept both."""
    return json.loads(value) if isinstance(value, str) else value


def _as_object(value: Any) -> Dict[str, Any]:
    """A JSONB value as a dict ({} for NULL or anything that is not an object)."""
    loaded = _as_json(value)
    return dict(loaded) if isinstance(loaded, dict) else {}


# ------------------------------------------------------------------------------------------------ loading

async def load_persona_upload_config(conn, submission_id: str, tenant_code: str) -> Dict[str, Any]:
    """
    The ACTIVE feedback_upload config of the submission's persona: {"session_type", "source", "program_id", "version",
    "config"}. Same rule as the process steps (app/database/feedback_operations._persona_process_steps): the config
    of exactly the submission's (source, session_type, tenant, program), else the tenant's program-less default for
    (source, session_type); another program's config is never used. Raises TranslationSetupError when the submission
    is not a stored feedback session or its persona has no active upload config.
    """
    head = await conn.fetchrow(
        """
        SELECT fs.session_type, fs.source, s.program_id
        FROM feedback_submissions fs
        JOIN submissions s ON s.submission_id = fs.submission_id AND s.tenant_code = fs.tenant_code
        WHERE fs.submission_id = $1 AND fs.tenant_code = $2
        """,
        submission_id, tenant_code,
    )
    if head is None:
        raise TranslationSetupError(f"submission {submission_id} (tenant {tenant_code}) is not a stored feedback session")
    row = await conn.fetchrow(
        """
        SELECT v.version, v.config
        FROM config c
        JOIN config_version v ON v.config_id = c.id AND v.is_active
        WHERE c.config_type = $1 AND c.config_source = $2 AND c.session_type = $3 AND c.tenant_code = $4
          AND (c.program_id = $5::uuid OR c.program_id IS NULL)
        ORDER BY (c.program_id IS NOT NULL) DESC, c.id
        LIMIT 1
        """,
        CONFIG_TYPE_FEEDBACK_UPLOAD, head["source"], head["session_type"], tenant_code, head["program_id"],
    )
    if row is None:
        raise TranslationSetupError(
            f"No active {head['source']} {CONFIG_TYPE_FEEDBACK_UPLOAD} config for session_type {head['session_type']!r} "
            f"(tenant {tenant_code!r}); cannot read its translation settings")
    return {
        "session_type": head["session_type"], "source": head["source"],
        "program_id": None if head["program_id"] is None else str(head["program_id"]),
        "version": row["version"], "config": _as_object(row["config"]),
    }


async def load_translation_inputs(conn, submission_id: str, tenant_code: str) -> TranslationInputs:
    """The submission's answer rows, language, stored translation record and persona upload config (tenant scoped)."""
    persona = await load_persona_upload_config(conn, submission_id, tenant_code)
    meta_row = await conn.fetchrow(
        "SELECT language, meta_data FROM feedback_submissions WHERE submission_id = $1 AND tenant_code = $2",
        submission_id, tenant_code,
    )
    rows = await conn.fetch(
        """
        SELECT sequence, question_key, message, translated_message
        FROM feedbacks
        WHERE submission_id = $1 AND tenant_code = $2 AND parent_id IS NOT NULL
        ORDER BY sequence
        """,
        submission_id, tenant_code,
    )
    stored = _as_object(meta_row["meta_data"]).get(META_KEY)
    return TranslationInputs(
        session_type=persona["session_type"], source=persona["source"], program_id=persona["program_id"],
        language=meta_row["language"],
        answers=tuple(dict(r) for r in rows),
        translation_meta=dict(stored) if isinstance(stored, dict) else None,
        upload_config=persona["config"],
    )


def cell_status(translation_meta: Optional[Mapping[str, Any]], sequence: int) -> Optional[str]:
    """The stored status of the cell of answer `sequence` (None when the step never recorded it)."""
    if translation_meta is None:
        return None
    cells = translation_meta.get("cells")
    cell = cells.get(str(sequence)) if isinstance(cells, dict) else None
    return cell.get("status") if isinstance(cell, dict) else None


def answers_to_translate(inputs: TranslationInputs) -> List[AnswerIn]:
    """
    The answers that still need the step: no finished cell (ok / needs_review / skipped) and no stored translation.
    A failed cell is sent again; a stored `translated_message` is never replaced, so such an answer is not sent.
    """
    todo: List[AnswerIn] = []
    for row in inputs.answers:
        if cell_status(inputs.translation_meta, row["sequence"]) in FINISHED_STATUSES:
            continue
        if row["translated_message"] is not None:
            continue
        todo.append(AnswerIn(sequence=row["sequence"], question_key=row["question_key"], text=row["message"],
                             language_hint=inputs.language))
    return todo


def config_lists_translation_step(upload_config: Mapping[str, Any]) -> bool:
    """True when the persona's upload config has the feedback_translation step in its process_steps."""
    steps = upload_config.get(_STEPS_KEY)
    if not isinstance(steps, list):
        return False
    return any(isinstance(step, dict) and step.get("name") == _TRANSLATION_STEP for step in steps)


async def translation_guard_problem(conn, submission_id: str, tenant_code: str) -> Optional[str]:
    """
    The extraction guard: None when extraction may run, else a safe message. Extraction must refuse a submission whose
    persona config lists feedback_translation while meta_data.translation.status is not 'success' (a single-step retry
    would otherwise extract from untranslated text). A persona without the step (Mitra, the existing Google Forms
    configs), or a submission whose persona config cannot be found (extraction reports that itself), is unaffected.
    """
    try:
        persona = await load_persona_upload_config(conn, submission_id, tenant_code)
    except TranslationSetupError:
        return None
    if not config_lists_translation_step(persona["config"]):
        return None
    meta_data = await conn.fetchval(
        "SELECT meta_data FROM feedback_submissions WHERE submission_id = $1 AND tenant_code = $2",
        submission_id, tenant_code,
    )
    stored = _as_object(meta_data).get(META_KEY)
    status = stored.get("status") if isinstance(stored, dict) else None
    if status == STATUS_SUCCESS:
        return None
    shown = "not run" if status is None else str(status)[:40]
    return (f"The persona config lists the {_TRANSLATION_STEP} step but the translation of this submission is not "
            f"finished (status: {shown}); metadata extraction runs only on a translated submission")


# ------------------------------------------------------------------------------------------------ writing

def merge_translation_meta(
    existing: Optional[Mapping[str, Any]],
    results: Sequence[AnswerResult],
    *,
    max_attempts: int,
    run_at: datetime,
    service: str,
    translation_provider: str,
    translation_model: str,
    transliteration_provider: str,
    transliteration_model: str,
    glossary: str,
    stored_sequences: Collection[int] = (),
    already_stored: Collection[int] = (),
    count_attempt: bool = True,
) -> Dict[str, Any]:
    """
    The new meta_data.translation object: the stored cells overlaid with this run's results (a result replaces the cell
    of its sequence, EXCEPT that a failed result never replaces a stored finished cell: an overlapping run may have
    finished that answer meanwhile), `attempts` = the stored count + 1 (a stored `translation_failed` starts a new
    budget: it is only ever re-run by an operator; `count_attempt=False` leaves the count as it is, for a run that failed
    only because the token was rejected), and the status: success when no cell is failed, else translation_failed once
    attempts reached `max_attempts` (never when the attempt was not counted), else failed.
    `stored_sequences` are the answers whose `translated_message` is stored (read under the lock): such an answer is
    finished, so a failed cell of it is recorded as ok. `already_stored` are those among them whose text was stored BEFORE
    this run's own write (by an overlapping run): the text of this run was not written for them, so their stored finished
    cell keeps its metadata (a needs_review or glossary flag of the stored text must not be replaced by an `ok`).
    No text of any answer goes in.
    """
    cells: Dict[str, Any] = {}
    previous_attempts = 0
    if existing is not None:
        stored_cells = existing.get("cells")
        if isinstance(stored_cells, dict):
            cells = {str(k): dict(v) for k, v in stored_cells.items() if isinstance(v, dict)}
        stored_attempts = existing.get("attempts")
        if isinstance(stored_attempts, int) and not isinstance(stored_attempts, bool) \
                and existing.get("status") != STATUS_TRANSLATION_FAILED:
            previous_attempts = stored_attempts
    earlier = set(already_stored)
    for result in results:
        stored_cell = cells.get(str(result.sequence))
        if stored_cell is not None and stored_cell.get("status") in FINISHED_STATUSES \
                and (result.status not in FINISHED_STATUSES or result.sequence in earlier):
            continue                       # a late failure must not undo a finished cell, nor a late success change its flags
        cells[str(result.sequence)] = {
            "kind": result.kind, "method": result.method, "src": result.src, "status": result.status}
        if result.glossary is not None:         # the TaaS glossary acted on this answer: "corrected" or "flagged", never the words
            cells[str(result.sequence)]["glossary"] = result.glossary
    for sequence in stored_sequences:
        cell = cells.get(str(sequence))
        if cell is not None and cell.get("status") not in FINISHED_STATUSES:
            cell["status"] = STATUS_OK     # the English text is stored, so the answer is done
    attempts = previous_attempts + 1 if count_attempt else previous_attempts
    any_failed = any(cell.get("status") not in FINISHED_STATUSES for cell in cells.values())
    if not any_failed:
        status = STATUS_SUCCESS
    elif count_attempt and attempts >= max_attempts:
        status = STATUS_TRANSLATION_FAILED
    else:
        status = STATUS_RUN_FAILED
    meta: Dict[str, Any] = {
        "service": service, "translation_provider": translation_provider, "translation_model": translation_model,
        "transliteration_provider": transliteration_provider, "transliteration_model": transliteration_model,
        "glossary": glossary, "run_at": run_at.isoformat(), "attempts": attempts, "status": status,
        "cells": dict(sorted(cells.items(), key=lambda item: int(item[0]) if item[0].lstrip("-").isdigit() else 0)),
    }
    return meta


@dataclass(frozen=True)
class TranslationWrite:
    """What save_translation_results stored."""
    status: str                 # the new meta_data.translation.status
    attempts: int
    stored: int                 # translated_message values written by this call (rows that were still NULL)
    failed_sequences: Tuple[int, ...]   # every cell that is still failed after this run


async def save_translation_results(
    conn,
    *,
    submission_id: str,
    tenant_code: str,
    results: Sequence[AnswerResult],
    max_attempts: int,
    service: str,
    translation_provider: str,
    translation_model: str,
    transliteration_provider: str,
    transliteration_model: str,
    glossary: str,
    run_at: Optional[datetime] = None,
    count_attempt: bool = True,
) -> TranslationWrite:
    """
    ONE transaction: lock the submissions row, then the feedback_submissions row (the order of the ingest path and of
    save_extraction), write every finished result's English text with `UPDATE ... WHERE translated_message IS NULL`
    (a stored translation is never overwritten; a rerun changes nothing), then merge the new `translation` object into
    meta_data (other keys stay) built from the record read UNDER the lock, so two overlapping runs cannot lose each
    other's cells. Failed results store no text and never replace a finished cell; an answer whose English text is stored
    (read under the lock too) counts as finished. `count_attempt=False` (every failure of the run was a rejected token)
    keeps `attempts` as it was. Raises TranslationSetupError when the submission is not a stored
    feedback session.
    """
    moment = datetime.now(timezone.utc) if run_at is None else run_at
    sequences = [r.sequence for r in results
                 if r.status in FINISHED_STATUSES and r.translated is not None and len(r.translated) > 0]
    texts = [r.translated for r in results
             if r.status in FINISHED_STATUSES and r.translated is not None and len(r.translated) > 0]
    async with conn.transaction():
        master = await conn.fetchrow(
            "SELECT 1 FROM submissions WHERE submission_id = $1 AND tenant_code = $2 FOR NO KEY UPDATE",
            submission_id, tenant_code,
        )
        feedback = None if master is None else await conn.fetchrow(
            "SELECT meta_data FROM feedback_submissions WHERE submission_id = $1 AND tenant_code = $2 FOR UPDATE",
            submission_id, tenant_code,
        )
        if feedback is None:
            raise TranslationSetupError(
                f"submission {submission_id} (tenant {tenant_code}) is not a stored feedback session")
        stored_count = 0
        if len(sequences) > 0:
            updated = await conn.fetch(
                """
                UPDATE feedbacks f
                SET translated_message = t.text, updated_at = now()
                FROM unnest($3::int[], $4::text[]) AS t(sequence, text)
                WHERE f.submission_id = $1 AND f.tenant_code = $2 AND f.sequence = t.sequence
                  AND f.parent_id IS NOT NULL AND f.translated_message IS NULL
                RETURNING f.sequence
                """,
                submission_id, tenant_code, sequences, texts,
            )
            stored_count = len(updated)
        written_now = {row["sequence"] for row in updated} if len(sequences) > 0 else set()
        stored_rows = await conn.fetch(
            """
            SELECT sequence FROM feedbacks
            WHERE submission_id = $1 AND tenant_code = $2 AND parent_id IS NOT NULL AND translated_message IS NOT NULL
            """,
            submission_id, tenant_code,
        )
        existing = _as_object(feedback["meta_data"]).get(META_KEY)
        merged = merge_translation_meta(
            existing if isinstance(existing, dict) else None, results, max_attempts=max_attempts, run_at=moment,
            service=service, translation_provider=translation_provider, translation_model=translation_model,
            transliteration_provider=transliteration_provider, transliteration_model=transliteration_model, glossary=glossary,
            stored_sequences=[r["sequence"] for r in stored_rows],
            already_stored=[r["sequence"] for r in stored_rows if r["sequence"] not in written_now],
            count_attempt=count_attempt)
        await conn.execute(
            """
            UPDATE feedback_submissions
            SET meta_data = COALESCE(meta_data, '{}'::jsonb) || jsonb_build_object('translation', $3::jsonb),
                updated_at = now()
            WHERE submission_id = $1 AND tenant_code = $2
            """,
            submission_id, tenant_code, json.dumps(merged),
        )
    failed = tuple(sorted(int(k) for k, cell in merged["cells"].items() if cell.get("status") not in FINISHED_STATUSES))
    return TranslationWrite(status=merged["status"], attempts=merged["attempts"], stored=stored_count,
                            failed_sequences=failed)
