import logging
import math
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.config import settings
from app.database.db import db
from app.database.feedback_translation_operations import (
    STATUS_SUCCESS,
    TranslationSetupError,
    answers_to_translate,
    load_translation_inputs,
    save_translation_results,
)
from app.services.translation import TaaSClient, parse_translation_config, translate_answers
from app.services.translation.types import (
    ERROR_AUTH,
    FINISHED_STATUSES,
    STATUS_FAILED,
    STATUS_NEEDS_REVIEW,
    STATUS_SKIPPED,
    AnswerIn,
    AnswerResult,
    TranslationConfig,
    TranslatorClient,
)

logger = logging.getLogger("analytics_service.temporal.feedback_translation")

STEP_NAME = "feedback_translation"
CONFIG_KEY_TRANSLATION = "translation"

TAAS_AUTH_REJECTED_MESSAGE = ("TaaS rejected the credentials (HTTP 401/403), or the provider token configured in TaaS was "
                              "rejected: check TAAS_TOKEN and TAAS_TENANT_ID, then the provider token of the TaaS deployment")

ClientFactory = Callable[[], TranslatorClient]
TranslateFunction = Callable[[Sequence[AnswerIn], TranslationConfig, TranslatorClient], Awaitable[List[AnswerResult]]]


class TranslationFailedError(RuntimeError):
    """
    One or more answers could not be translated (TaaS unreachable, an error answer, a malformed output after the
    client's own retries). What could be translated IS stored; the step fails so the workflow stops before PII masking
    and extraction. The message carries counts, answer sequences and the engine's safe reasons, never respondent text.
    """


def require_taas_settings() -> Dict[str, str]:
    """TAAS_URL, TAAS_TOKEN and TAAS_TENANT_ID from the settings. Raises TranslationSetupError, naming the missing
    variables and never a value, when any is empty."""
    values = {"url": settings.TAAS_URL, "token": settings.TAAS_TOKEN.get_secret_value(), "tenant_id": settings.TAAS_TENANT_ID}
    missing = [name for name, value in (("TAAS_URL", values["url"]), ("TAAS_TOKEN", values["token"]),
                                        ("TAAS_TENANT_ID", values["tenant_id"])) if len(value.strip()) == 0]
    if len(missing) > 0:
        raise TranslationSetupError(
            f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} not set: a persona config whose translation "
            f"service is 'taas' needs them in the service's environment")
    return values


def default_client_factory(config: TranslationConfig, trace_id: Optional[str] = None) -> TranslatorClient:
    """The real client: a TaaSClient with TAAS_URL, TAAS_TOKEN, TAAS_TENANT_ID and the timeout, retries and batch size from the
    settings, and the provider and model of each task and the glossary mode from the persona's `translation` block;
    `trace_id` (the submission id) goes to TaaS as the caller trace id."""
    taas = require_taas_settings()
    return TaaSClient(
        url=taas["url"], token=taas["token"], tenant_id=taas["tenant_id"],
        translation_provider=config.translation_provider, translation_model=config.translation_model,
        transliteration_provider=config.transliteration_provider, transliteration_model=config.transliteration_model,
        timeout_seconds=settings.TAAS_TIMEOUT_SECONDS, max_retries=settings.TAAS_MAX_RETRIES,
        max_batch_size=settings.TAAS_MAX_BATCH_SIZE, glossary=config.glossary, trace_id=trace_id)


class LazyTranslatorClient:
    """
    A TranslatorClient that builds the real client on its FIRST call. A submission whose answers are all English
    never reaches the engine's network code, so no client is created and nothing is sent. `created` says whether one was.
    (The token itself is NOT lazy: the activity checks it before anything else, see feedback_translation_activity.)
    """

    def __init__(self, factory: ClientFactory):
        self._factory = factory
        self._client: Optional[TranslatorClient] = None

    @property
    def created(self) -> bool:
        return self._client is not None

    def _get(self) -> TranslatorClient:
        if self._client is None:
            self._client = self._factory()
        return self._client

    @property
    def supports_transliterate_translate(self) -> bool:
        """Whether the real client converts Romanized text in one call. Asked only when a Romanized answer needs a call, so
        building the client here is no earlier than the call itself."""
        return getattr(self._get(), "supports_transliterate_translate", False) is True

    async def translate(self, texts: Sequence[str], src: str, tgt: str = "en") -> List[str]:
        return await self._get().translate(texts, src, tgt)

    async def transliterate(self, texts: Sequence[str], src: str, tgt: str) -> List[str]:
        return await self._get().transliterate(texts, src, tgt)

    async def transliterate_translate(self, texts: Sequence[str], src: str, tgt: str = "en") -> List[str]:
        return await self._get().transliterate_translate(texts, src, tgt)     # type: ignore[attr-defined]

    async def close(self) -> None:
        """Closes the real client when one was created and it has an async `aclose` (an httpx-style client)."""
        closer = getattr(self._client, "aclose", None)
        if closer is not None:
            await closer()


def parse_step_config(upload_config: Dict[str, Any]) -> TranslationConfig:
    """The persona's `translation` block as a TranslationConfig. A config that lists the step has the block (the
    validator guarantees it); a config changed since then raises TranslationSetupError."""
    if CONFIG_KEY_TRANSLATION not in upload_config:
        raise TranslationSetupError(
            f"the persona's upload config has no '{CONFIG_KEY_TRANSLATION}' block, but the {STEP_NAME} step ran")
    try:
        return parse_translation_config(upload_config[CONFIG_KEY_TRANSLATION])
    except ValueError as exc:
        raise TranslationSetupError(f"the persona's '{CONFIG_KEY_TRANSLATION}' block is invalid: {str(exc)[:300]}") from None


async def translate_submission(
    pool,
    submission_id: str,
    tenant_code: str,
    *,
    client_factory: Optional[ClientFactory] = None,
    translate_fn: Optional[TranslateFunction] = None,
) -> Dict[str, Any]:
    """
    The core of the step, shared by the activity and the tests (which pass a fake `client_factory` / `translate_fn`).
    Without a `client_factory` the TaaSClient is built from the settings and
    the persona's provider and models, after the credentials are checked.

    Load the submission's answers and persona config; send only the answers with no finished cell and no stored
    translation to the engine (app.services.translation.translate_answers) through a client that is built only when
    the engine really makes a call; store every finished English text (never over an existing one) and merge the
    per-answer record into meta_data.translation in one transaction. When nothing is left to do and the stored
    status is already 'success' nothing is written (a finished step is not run again). Raises TranslationFailedError
    AFTER the write when any answer is still failed; the other answers are stored. When EVERY failed result of the run
    is an auth failure (error_kind "auth": the token was rejected) the run does not use up an attempt and the status
    stays 'failed'; the raised error is then a TranslationSetupError (the token needs fixing, retrying is futile).
    Returns {"status": "success", "translation_status", "attempts", "answers", "sent", "translated", "needs_review",
    "skipped", "client_created"}.
    """
    translate = translate_answers if translate_fn is None else translate_fn
    async with pool.acquire() as conn:
        inputs = await load_translation_inputs(conn, submission_id, tenant_code)
    config = parse_step_config(inputs.upload_config)
    if client_factory is None:
        require_taas_settings()     # fail fast, even for a submission whose answers all need no call
    todo = answers_to_translate(inputs)
    stored_status = None if inputs.translation_meta is None else inputs.translation_meta.get("status")
    summary: Dict[str, Any] = {
        "status": "success", "translation_status": stored_status, "attempts": None if inputs.translation_meta is None
        else inputs.translation_meta.get("attempts"), "answers": len(inputs.answers), "sent": len(todo),
        "translated": 0, "needs_review": 0, "skipped": 0, "client_created": False,
    }
    if len(todo) == 0 and stored_status == STATUS_SUCCESS:
        return summary

    client = LazyTranslatorClient(client_factory if client_factory is not None
                                  else (lambda: default_client_factory(config, trace_id=submission_id)))
    try:
        results = list(await translate(todo, config, client)) if len(todo) > 0 else []
    finally:
        await client.close()
    failed_results = [r for r in results if r.status == STATUS_FAILED]
    auth_only = len(failed_results) > 0 and all(r.error_kind == ERROR_AUTH for r in failed_results)
    async with pool.acquire() as conn:
        written = await save_translation_results(
            conn, submission_id=submission_id, tenant_code=tenant_code, results=results,
            max_attempts=config.max_attempts, service=config.service,
            translation_model=config.translation_model, transliteration_model=config.transliteration_model,
            translation_provider=config.translation_provider, transliteration_provider=config.transliteration_provider,
            glossary=config.glossary, count_attempt=not auth_only)
    summary.update(
        translation_status=written.status, attempts=written.attempts, client_created=client.created,
        translated=written.stored,
        needs_review=sum(1 for r in results if r.status == STATUS_NEEDS_REVIEW),
        skipped=sum(1 for r in results if r.status == STATUS_SKIPPED),
    )
    if len(written.failed_sequences) > 0 and auth_only:
        raise TranslationSetupError(TAAS_AUTH_REJECTED_MESSAGE)
    if len(written.failed_sequences) > 0:
        reasons = sorted({r.error[:80] for r in results if r.status not in FINISHED_STATUSES and r.error is not None})
        raise TranslationFailedError(
            f"Translation failed for {len(written.failed_sequences)} answer(s) (sequences "
            f"{list(written.failed_sequences)[:20]}); status {written.status}, attempt {written.attempts} of "
            f"{config.max_attempts}" + (f"; reasons: {'; '.join(reasons[:3])}" if len(reasons) > 0 else ""))
    return summary


def classify_failure(exc: BaseException) -> Optional[ApplicationError]:
    """
    None when Temporal's retry policy may retry `exc` (a database hiccup); otherwise a NON-retryable ApplicationError
    with the failure's type and a safe text. Not retryable: TranslationSetupError (config, token, not a feedback
    session), ValueError (a config the engine rejects), and TranslationFailedError: the translation client already
    retried inside the step and every Temporal attempt would use up one of the config's `max_attempts`; the retry
    sweep (or an operator) re-runs the failed cells later.
    """
    if isinstance(exc, (TranslationSetupError, TranslationFailedError, ValueError)):
        return ApplicationError(f"{type(exc).__name__}: {str(exc)[:500]}", type=type(exc).__name__, non_retryable=True)
    return None


@activity.defn
async def feedback_translation_activity(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    Temporal activity of the `feedback_translation` workflow step (Google Forms only; it runs BEFORE
    feedback_metadata_extraction).

    Every answer of the submission that is not English gets its English text in feedbacks.translated_message (written
    once, never overwritten); the per-answer record (kind, method, source language, status; no text) goes to
    feedback_submissions.meta_data.translation. See app.database.feedback_translation_operations and
    docs/feedback-translation-plan.md. The TaaS credentials are checked as soon as the persona's `translation`
    block is read (fail fast, by design: a persona config that lists the step with no TAAS_URL / TAAS_TOKEN /
    TAAS_TENANT_ID set fails every submission of that persona, all-English ones included). Once they are there, a submission whose answers are all English (or all done) makes no network call and
    creates no client.

    params: submission_id, tenant_code and the optional analysis_type (must be feedback_translation when given); the
    workflow's llm_* overrides are not used by this step. The service settings come from the environment
    (TAAS_URL, TAAS_TOKEN, TAAS_TENANT_ID, ...); a config that lists the step with no
    credentials set fails the step. A token the service rejects (HTTP 401/403) fails the step with TranslationSetupError
    and does not use up an attempt.
    Returns {"status": "success", ...counts}. When any answer could not be translated the rest is stored and the
    activity raises a NON-retryable ApplicationError (type TranslationFailedError): the workflow marks the step and the
    submission failed and never reaches PII masking or extraction. Setup problems (no token, no `translation` block, no
    upload config) are non-retryable ApplicationErrors of type TranslationSetupError. Like the other steps this does not
    set the submission's terminal status; the workflow does.
    """
    submission_id = params["submission_id"]
    tenant_code = params["tenant_code"]
    analysis_type = params.get("analysis_type")
    if analysis_type is not None and analysis_type != STEP_NAME:
        raise ValueError(f"feedback_translation_activity cannot run analysis_type {analysis_type!r}")
    try:
        return await translate_submission(db.pool, submission_id, tenant_code)
    except Exception as exc:
        # Type only: the messages are built without respondent text, a provider body is never repeated.
        logger.error("Feedback translation failed for submission %s: %s", submission_id, type(exc).__name__)
        non_retryable = classify_failure(exc)
        if non_retryable is not None:
            raise non_retryable from None
        raise


# What the budget assumes about one submission: at most this many (method, language) groups, each of at most this many
# distinct texts (a Google Forms response has about 20 to 30 answers). TAAS_MAX_BATCH_SIZE decides how many requests that is.
BUDGET_GROUPS = 4
BUDGET_TEXTS_PER_GROUP = 40
BUDGET_MAX_SECONDS = 4 * 3600


def translation_activity_timeout_seconds() -> int:
    """
    The start_to_close_timeout of the translation activity, from the TaaS settings. The worst case of ONE request is
    (retries + 1) attempts of TAAS_TIMEOUT_SECONDS each plus the doubling waits between them (1 s, 2 s ...). The requests of one
    submission run one after another: BUDGET_GROUPS groups of up to BUDGET_TEXTS_PER_GROUP texts, split into requests of
    TAAS_MAX_BATCH_SIZE (a small batch size means more requests). The budget is that many worst-case requests, at least
    30 minutes and at most BUDGET_MAX_SECONDS. A timeout of the activity would throw away the groups already translated
    (results are saved when all of them are back), so it must not come first.
    """
    worst_request = (settings.TAAS_MAX_RETRIES + 1) * settings.TAAS_TIMEOUT_SECONDS + sum(2 ** n for n in range(settings.TAAS_MAX_RETRIES))
    requests = BUDGET_GROUPS * math.ceil(BUDGET_TEXTS_PER_GROUP / settings.TAAS_MAX_BATCH_SIZE)
    return min(BUDGET_MAX_SECONDS, max(1800, math.ceil(requests * worst_request)))
