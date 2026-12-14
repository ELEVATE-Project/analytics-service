import logging
import re
import threading
from typing import Any, Dict, Optional, Set, Tuple

import boto3
from botocore.config import Config
from botocore.exceptions import (
    ClientError,
    InvalidRegionError,
    NoCredentialsError,
    ParamValidationError,
    PartialCredentialsError,
)

from app.config import settings
from app.services.llm import LlmProviderError, default_model

logger = logging.getLogger("analytics_service.services.llm_bedrock")

# botocore's connect timeout never needs more than this, whatever the call's timeout is.
_CONNECT_TIMEOUT_SECONDS = 10

# One client per read-timeout bucket (the timeout is a client setting in botocore, and a few steps use different
# ones). boto3 clients are thread-safe; creating one is not, hence the lock. Region and credentials are process-wide
# settings, so they are not part of the key.
_clients: Dict[int, Any] = {}
_clients_lock = threading.Lock()
# The extraction engine shortens the timeout of each call to what is left of the activity budget, so the value is
# different almost every time. Rounding DOWN to a multiple of this many seconds (never up: the call must still end
# inside the budget) keeps the number of clients, each with its own connection pool, small.
_TIMEOUT_BUCKET_SECONDS = 5


def _timeout_bucket(timeout: int) -> int:
    if timeout < _TIMEOUT_BUCKET_SECONDS:
        return max(1, timeout)
    return (timeout // _TIMEOUT_BUCKET_SECONDS) * _TIMEOUT_BUCKET_SECONDS

# Models that answered a validation error naming `temperature` (some reasoning models accept no sampling settings).
# OpenRouter silently drops a parameter the model does not take; Bedrock refuses the request, so the backend leaves
# the field out for such a model: once the model has said so, for every later call of the process.
_no_temperature_models: Set[str] = set()

# What goes into an error message of a failed call: the provider's error code name, nothing else of its answer.
_SAFE_CODE_RE = re.compile(r"[^A-Za-z0-9_.-]")


def _client(timeout: int) -> Any:
    timeout = _timeout_bucket(timeout)
    with _clients_lock:
        client = _clients.get(timeout)
        if client is None:
            # retries off: Temporal retries the activity, and a retry in here would multiply the attempts
            config = Config(
                read_timeout=timeout,
                connect_timeout=min(_CONNECT_TIMEOUT_SECONDS, timeout),
                retries={"max_attempts": 0},
            )
            # Explicit credentials only, always: with none given boto3 would fall back to its default chain, which
            # reads the S3 AWS_* variables of the process environment. bedrock_chat_completion refuses before here.
            credentials: Dict[str, str] = {
                "aws_access_key_id": settings.BEDROCK_ACCESS_KEY_ID.strip(),
                "aws_secret_access_key": settings.BEDROCK_SECRET_ACCESS_KEY.strip(),
            }
            if len(settings.BEDROCK_SESSION_TOKEN.strip()) > 0:
                credentials["aws_session_token"] = settings.BEDROCK_SESSION_TOKEN.strip()
            client = boto3.session.Session().client(
                "bedrock-runtime", region_name=settings.BEDROCK_REGION.strip(), config=config, **credentials,
            )
            _clients[timeout] = client
        return client


def _converse(model: str, prompt: str, max_tokens: int, timeout: int, with_temperature: bool = True) -> Dict[str, Any]:
    inference_config: Dict[str, Any] = {"maxTokens": max_tokens}
    if with_temperature:
        inference_config["temperature"] = settings.LLM_TEMPERATURE
    return _client(timeout).converse(
        modelId=model,
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig=inference_config,
    )


def _rejects_temperature(error: ClientError) -> bool:
    """
    True for Bedrock's 400 validation error saying the model does not support `temperature` ("This model doesn't
    support the temperature field"). A message that only mentions the word, such as an out-of-range value, is not this
    refusal: dropping the field would silently ignore LLM_TEMPERATURE and be remembered for the life of the process.
    """
    details = error.response.get("Error") or {}
    status = (error.response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    message = str(details.get("Message") or "").lower()
    return (
        status == 400
        and details.get("Code") == "ValidationException"
        and "temperature" in message
        and "support" in message
    )


def _usage(response: Dict[str, Any]) -> Dict[str, Any]:
    """The Converse `usage` in the keys the pipeline reads (prompt_tokens, completion_tokens), plus the extras: the raw usage object, latency and request id."""
    raw = response.get("usage")
    raw = raw if isinstance(raw, dict) else {}
    # Bedrock reports `inputTokens` for the part of the prompt that was NOT served from or written to its prompt cache
    # (a long prompt can show inputTokens=2 next to cacheWriteInputTokens=2874: the model caches it by itself). The
    # whole prompt is the sum of the three, which is also what the OpenRouter provider's prompt_tokens means; taking
    # inputTokens alone would log a few tokens for a prompt of thousands.
    uncached = int(raw.get("inputTokens") or 0)
    usage: Dict[str, Any] = {
        "prompt_tokens": uncached + int(raw.get("cacheReadInputTokens") or 0) + int(raw.get("cacheWriteInputTokens") or 0),
        "completion_tokens": int(raw.get("outputTokens") or 0),
    }
    if raw.get("inputTokens") is not None:
        usage["input_tokens_uncached"] = uncached
    for source, target in (
        ("totalTokens", "total_tokens"),
        ("cacheReadInputTokens", "cache_read_input_tokens"),
        ("cacheWriteInputTokens", "cache_write_input_tokens"),
    ):
        if raw.get(source) is not None:
            usage[target] = raw[source]
    stop_reason = response.get("stopReason")
    if isinstance(stop_reason, str) and len(stop_reason) > 0:
        usage["stop_reason"] = stop_reason
    # The complete usage object exactly as Bedrock returned it (also fields we do not map, such as the duplicate
    # cache counts or a field AWS adds later), so llm_logs.meta_data loses nothing.
    if len(raw) > 0:
        usage["raw_usage"] = dict(raw)
    # Bedrock's own measure of the model call, in milliseconds (our end-to-end time also includes the network).
    metrics = response.get("metrics")
    latency = metrics.get("latencyMs") if isinstance(metrics, dict) else None
    if isinstance(latency, int) and not isinstance(latency, bool):
        usage["latency_ms"] = latency
    # The id AWS gives the request (boto3 reads the x-amzn-requestid header): what support asks for. Only safe
    # characters are kept, and it is cut, since it ends up in a log table.
    metadata = response.get("ResponseMetadata")
    request_id = metadata.get("RequestId") if isinstance(metadata, dict) else None
    if isinstance(request_id, str):
        request_id = _SAFE_CODE_RE.sub("", request_id)[:128]
        if len(request_id) > 0:
            usage["request_id"] = request_id
    return usage


def bedrock_chat_completion(
    prompt: str,
    model: Optional[str] = None,
    max_tokens: Optional[int] = None,
    timeout: Optional[int] = None,
) -> Tuple[str, Dict[str, Any]]:
    """
    The Amazon Bedrock backend of llm_chat_completion (Converse API of bedrock-runtime): one user message in, the
    text blocks of the answer out. `model` is a Bedrock model id or inference-profile id (for example
    `global.openai.gpt-6-luna`). Same contract as the other backends, see llm_chat_completion.
    """
    model = model or default_model()
    max_tokens = max_tokens or settings.LLM_MAX_TOKENS
    timeout = int(timeout or settings.LLM_TIMEOUT_SECONDS)

    if len(settings.BEDROCK_ACCESS_KEY_ID.strip()) == 0 or len(settings.BEDROCK_SECRET_ACCESS_KEY.strip()) == 0:
        # Settings validation stops the service at startup; this is the same rule for a caller that changed the
        # settings afterwards. Deterministic (401), nothing was sent.
        raise LlmProviderError("Bedrock request not sent (BEDROCK_ACCESS_KEY_ID / BEDROCK_SECRET_ACCESS_KEY not set)", 401)

    # Never the prompt by default: it can hold respondents' words. Model and size only; the full text is an opt-in.
    logger.debug("Bedrock call: model=%s prompt_chars=%d max_tokens=%s", model, len(prompt), max_tokens)
    if settings.LLM_LOG_PAYLOADS:
        logger.debug("[LLM CALL] RAW PROMPT SENT TO MODEL '%s' (LLM_LOG_PAYLOADS is on):\n%s", model, prompt)

    # Decided once per call, from the shared set as it is NOW: the refusal below is judged by whether THIS call sent the
    # field, not by the set (a concurrent call of the same model may have added it in between, and its refusal is just
    # as valid for this call).
    sent_temperature = model not in _no_temperature_models
    try:
        try:
            response = _converse(model, prompt, max_tokens, timeout, sent_temperature)
        except ClientError as first:
            if not sent_temperature or not _rejects_temperature(first):
                raise
            # The request was refused before the model ran (nothing billed): send it again without the field, and
            # leave the field out for this model from now on. The only repeat inside this backend; the message of
            # the refusal is read here and goes nowhere else.
            if model not in _no_temperature_models:
                _no_temperature_models.add(model)
                logger.info("Bedrock model %s accepts no temperature setting; it is left out from now on", model)
            response = _converse(model, prompt, max_tokens, timeout, False)
    except ClientError as e:
        error = e.response.get("Error") or {}
        status = (e.response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        status = status if isinstance(status, int) and not isinstance(status, bool) else None
        code = _SAFE_CODE_RE.sub("", str(error.get("Code") or ""))[:60]
        # Status, code name, model and size only: the provider's message can echo the prompt, so it is neither
        # logged nor put in the exception unless LLM_LOG_PAYLOADS is on (and then only in the log).
        logger.error("Bedrock HTTP error: status=%s code=%s model=%s prompt_chars=%d", status, code, model, len(prompt))
        if settings.LLM_LOG_PAYLOADS:
            logger.error("Bedrock error message (LLM_LOG_PAYLOADS is on): %s", error.get("Message"))
        suffix = f" ({code})" if len(code) > 0 else ""
        if status is None:
            raise LlmProviderError(f"Bedrock request failed{suffix}") from None
        raise LlmProviderError(f"Bedrock request failed with HTTP {status}{suffix}", status) from None
    except (ParamValidationError, InvalidRegionError, NoCredentialsError, PartialCredentialsError) as e:
        # Raised by botocore on this side, before any request is sent: a bad parameter, an invalid region, no or half
        # a credential. Retrying can never help, so the error gets a deterministic 4xx status (the same rule that
        # stops retrying a 400/401 answer of the provider); no call was made, so none was billed.
        status = 401 if isinstance(e, (NoCredentialsError, PartialCredentialsError)) else 400
        logger.error("Bedrock request not sent: %s model=%s", type(e).__name__, model)
        raise LlmProviderError(f"Bedrock request not sent ({type(e).__name__})", status) from None
    except Exception as e:  # noqa: BLE001  (a read or connect timeout, a connection error)
        logger.error("Bedrock connection error: %s model=%s", type(e).__name__, model)
        raise LlmProviderError(f"Failed to connect to Bedrock: {type(e).__name__}") from None

    try:
        blocks = response["output"]["message"]["content"]
        # reasoning blocks (and any other non-text block) are not part of the answer
        texts = [block["text"] for block in blocks if isinstance(block, dict) and isinstance(block.get("text"), str)]
    except (KeyError, TypeError):
        # The answer can hold the respondents' words: report its shape, not its content.
        shape = sorted(response) if isinstance(response, dict) else type(response).__name__
        raise LlmProviderError(f"Unexpected Bedrock response shape (top-level keys: {shape})") from None

    text = "\n".join(texts).strip()
    usage = _usage(response)
    if len(text) == 0:
        # A reasoning model can spend the whole max_tokens on thinking and return no text: say so (the stop reason
        # is a fixed word, not content).
        # The call was answered and billed: the usage travels with the error (see LlmProviderError).
        raise LlmProviderError(f"Bedrock response did not include content (stop reason: {usage.get('stop_reason')}).", usage=usage)
    return text, usage
