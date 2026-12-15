import json
import logging
import re
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple
from app.config import settings

logger = logging.getLogger("analytics_service.services.llm")


class LlmProviderError(RuntimeError):
    """
    A provider call failed. `status` is the provider's HTTP status when it answered, None for a timeout or a
    connection failure. The message holds the provider name and the status only (never the prompt, never the
    provider's error body, which can echo the prompt); it keeps the form `<Provider> request failed with HTTP <code>`
    that `sanitize_llm_error` also reads from an error that has no `status`.

    `usage` is set only when the provider DID answer (and was billed) but the answer was not usable, such as an
    answer without text because the model spent its whole output budget on reasoning: the same usage dict a
    successful call returns (token counts and provider extras, never the answer), so the caller can still log the
    tokens. None for every failure that carries no usage (a refused or unanswered call).
    """

    def __init__(self, message: str, status: Optional[int] = None, usage: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status = status
        self.usage = usage


_UNSAFE_ID_CHARS = re.compile(r"[^A-Za-z0-9_.-]")


def safe_request_id(value: Any) -> Optional[str]:
    """
    The id a provider gave a request (OpenRouter's generation id, Bedrock's RequestId) as it may be stored in
    llm_logs.meta_data: only letters, digits, '_', '.' and '-', at most 128 characters. None when it is not a string or
    nothing safe is left. The characters are filtered BEFORE the cut, so the limit applies to what is stored.
    """
    if not isinstance(value, str):
        return None
    cleaned = _UNSAFE_ID_CHARS.sub("", value)[:128]
    return cleaned or None


def default_model() -> str:
    """
    The global default model: LLM_MODEL when set, otherwise OPENROUTER_MODEL (kept so an existing env keeps working).
    Read at call time, so a test or a worker restart with a new env sees the new value.
    """
    configured = settings.LLM_MODEL.strip()
    if len(configured) > 0:
        return configured
    return settings.OPENROUTER_MODEL


def llm_chat_completion(
    prompt: str,
    model: Optional[str] = None,
    max_tokens: Optional[int] = None,
    timeout: Optional[int] = None,
) -> Tuple[str, Dict[str, Any]]:
    """
    The one entry point of every LLM call of the pipeline: sends `prompt` to the provider chosen at startup by
    LLM_PROVIDER and returns (answer text, usage). Same arguments for every provider; `model`, `max_tokens` and
    `timeout` override the global settings for this call only (None: the setting).

    Contract of every provider: the answer is never empty (an empty one raises); `usage` is a dict with integer
    `prompt_tokens` and `completion_tokens`, plus provider-native extras that `split_llm_usage` puts in meta_data;
    a failure raises LlmProviderError (a RuntimeError) with the HTTP status when the provider answered; nothing
    retries inside (Temporal retries); neither the prompt nor the provider's error body is logged or put in a message.

    The backend is looked up by name when called (not stored at import) so a test can patch it.
    """
    provider = settings.LLM_PROVIDER
    if provider == "openrouter":
        return openrouter_chat_completion(prompt, model=model, max_tokens=max_tokens, timeout=timeout)
    if provider == "bedrock":
        from app.services.llm_bedrock import bedrock_chat_completion
        return bedrock_chat_completion(prompt, model=model, max_tokens=max_tokens, timeout=timeout)
    raise ValueError(f"Unknown LLM_PROVIDER {provider!r}")


def openrouter_chat_completion(
    prompt: str,
    model: Optional[str] = None,
    max_tokens: Optional[int] = None,
    timeout: Optional[int] = None,
) -> Tuple[str, Dict[str, Any]]:
    """
    Makes a synchronous HTTP request to OpenRouter to generate content.
    Independent of Temporal and can be called from CLI/scripts.

    model/max_tokens/timeout override the global settings for this call only;
    omit (or pass None) to fall back to the default model (LLM_MODEL, else OPENROUTER_MODEL)/LLM_MAX_TOKENS/
    LLM_TIMEOUT_SECONDS. The OpenRouter backend of llm_chat_completion.

    Returns (content, usage) — usage is OpenRouter's raw `usage` object (exact
    prompt_tokens/completion_tokens/total_tokens, cost, and provider-specific
    breakdowns), or {} in the unexpected case the response omitted it.
    """
    api_key = settings.OPENROUTER_API_KEY
    model = model or default_model()
    max_tokens = max_tokens or settings.LLM_MAX_TOKENS
    timeout = timeout or settings.LLM_TIMEOUT_SECONDS

    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY environment variable is not set")

    # Never the prompt by default: it can hold respondents' words. Model and size only; the full text is an opt-in.
    logger.debug("OpenRouter call: model=%s prompt_chars=%d max_tokens=%s", model, len(prompt), max_tokens)
    if settings.LLM_LOG_PAYLOADS:
        logger.debug("[LLM CALL] RAW PROMPT SENT TO MODEL '%s' (LLM_LOG_PAYLOADS is on):\n%s", model, prompt)

    request_body = {
        "model": model,
        "temperature": settings.LLM_TEMPERATURE,
        "max_tokens": max_tokens,
        "messages": [
            {
                "role": "user",
                "content": prompt,
            }
        ],
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://github.com/shikshalokam/analytics-temporal-poc",
        "X-Title": "analytics-temporal-poc",
    }

    request = urllib.request.Request(
        f"{settings.OPENROUTER_BASE_URL.rstrip('/')}/chat/completions",
        data=json.dumps(request_body).encode("utf-8"),
        headers=headers,
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response_data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # Status, model and size only: the provider's error body can echo the prompt (moderation errors quote the
        # flagged input), so it is neither logged nor put in the exception unless LLM_LOG_PAYLOADS is on.
        logger.error("OpenRouter HTTP error: status=%s model=%s prompt_chars=%d", e.code, model, len(prompt))
        if settings.LLM_LOG_PAYLOADS:
            logger.error("OpenRouter error body (LLM_LOG_PAYLOADS is on): %s", e.read().decode("utf-8", errors="replace"))
        raise LlmProviderError(f"OpenRouter request failed with HTTP {e.code}", e.code) from None
    except Exception as e:
        logger.error("OpenRouter connection error: %s model=%s", type(e).__name__, model)
        raise LlmProviderError(f"Failed to connect to OpenRouter: {type(e).__name__}") from None

    try:
        choice = response_data["choices"][0]
        message = choice["message"]
        content = message.get("content")
    except (KeyError, IndexError, TypeError) as e:
        # The answer can hold the respondents' words: report its shape, not its content.
        shape = sorted(response_data) if isinstance(response_data, dict) else type(response_data).__name__
        raise LlmProviderError(f"Unexpected OpenRouter response shape (top-level keys: {shape})") from None

    if isinstance(content, list):
        content = "\n".join(str(part.get("text", part)) for part in content)

    usage = response_data.get("usage") or {}
    # The generation id of OpenRouter (what its dashboard and support look a call up by), under the same key the
    # Bedrock backend uses for the id of its request.
    request_id = safe_request_id(response_data.get("id"))
    # Only to a usage that has content: an empty one must stay empty, because the activities read `if usage:` as "the
    # provider reported tokens" and otherwise log 0 tokens instead of their estimate.
    if isinstance(usage, dict) and len(usage) > 0 and request_id is not None:
        usage = {**usage, "request_id": request_id}

    if not content:
        # The call was answered and billed: the usage travels with the error (see LlmProviderError).
        raise LlmProviderError("OpenRouter response did not include content.", usage=usage if isinstance(usage, dict) else None)
    return content.strip(), usage


def split_llm_usage(usage: Optional[Dict[str, Any]]) -> Tuple[int, int, Dict[str, Any]]:
    """
    Splits a provider's `usage` dict (OpenRouter's usage object, or the same keys built by another provider) into (prompt_tokens, completion_tokens, meta_data)
    for llm_logs: the first two map to their own dedicated columns (total_tokens is a
    DB-generated column, derived automatically from those two — not stored directly).
    Everything else (cost, cached/reasoning token breakdowns, etc.) goes into meta_data
    for the full audit trail.
    """
    usage = usage or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    meta_data = {k: v for k, v in usage.items() if k not in ("prompt_tokens", "completion_tokens", "total_tokens")}
    return prompt_tokens, completion_tokens, meta_data
