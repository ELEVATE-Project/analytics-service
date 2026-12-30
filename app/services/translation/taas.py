"""
Async client of TaaS (Translation as a Service, docs/translation-service-plan.md): a TranslatorClient on `POST /v1/translate`
and `POST /v1/transliterate` of the separate TaaS HTTP service, which runs the call on Bhashini or Google.

The contract of the engine's TranslatorClient: `translate` and `transliterate` take a batch and return one output per input in the same
order, and raise TranslationServiceError (with a `kind`) when the batch could not be done. On top of that:
  * `transliterate_translate` converts Romanized text (Latin letters) to English in ONE call (`POST /v1/transliterate-translate`)
    instead of the engine's two. It is offered only when both tasks run on the same provider (TaaS requires that); the engine
    checks `supports_transliterate_translate`.
  * the glossary mode ("off" / "flag" / "replace", from the persona config) is sent as `options.glossary` on the translating
    calls into English. Every output is a ConvertedText whose `.glossary` says what the glossary did to that text:
    "corrected" (a wrong word was replaced) or "flagged" (left as is, a person should look), else None.

How TaaS answers are mapped:
  * HTTP 200 with every item ok (or needs_review, which still carries a text) -> the texts, in the order sent. The items are
    matched by the id this client gives them ("0", "1", ...), never by position alone.
  * HTTP 200 with failed items -> the whole batch raises: ERROR_AUTH when an item was refused for credentials, ERROR_SERVICE
    when an item failed for a provider reason (service / quota), ERROR_BAD_REQUEST when every failed item was refused for its
    text. A bad_request batch of several texts is then retried text by text by the engine, so only the failing text fails.
  * HTTP 401 / 403 (our token or tenant is refused) -> ERROR_AUTH. HTTP 502 whose reason is "HTTP 401" / "HTTP 403" (TaaS's own
    provider credentials were refused) -> ERROR_AUTH too: not our submission's fault, and retrying cannot help.
  * HTTP 408, 429, 5xx and network errors -> retried with exponential backoff, then ERROR_SERVICE.
  * HTTP 404 / 405 (a wrong TAAS_URL) -> ERROR_SERVICE at once (not bad_request: that would multiply the calls).
  * any other 4xx (422 for a pair or text the service refuses, 413 for a too large body) -> ERROR_BAD_REQUEST.

Safety rules: the token is sent only as the Authorization header and never appears in an exception, a log line or a repr;
messages carry the HTTP status or the error class only, never respondent text and never a response body. Redirects are not
followed (they would forward the Authorization header) and a response body is read up to MAX_RESPONSE_BYTES only. The only
header of a response that is logged is TaaS's request id, and only when it has the exact shape `req_` + 26 characters, so a log
line can be matched to TaaS's log.
"""
import asyncio
import json
import logging
import math
import re
import urllib.parse
from typing import Any, Dict, List, Mapping, Optional, Sequence

import httpx

from app.services.loopback import is_loopback_host
from app.services.translation.types import (
    ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_SERVICE, GLOSSARY_CORRECTED, GLOSSARY_FLAGGED, GLOSSARY_MODES, ConvertedText,
    TranslationServiceError)

logger = logging.getLogger(__name__)

TRANSLATE_PATH = "/v1/translate"
TRANSLITERATE_PATH = "/v1/transliterate"
TRANSLITERATE_TRANSLATE_PATH = "/v1/transliterate-translate"

AUTH_STATUSES = (401, 403)
WRONG_URL_STATUSES = (404, 405)
RETRIED_STATUSES = (408, 429)
MAX_RESPONSE_BYTES = 10 * 1024 * 1024      # a response body larger than this is an error, never read to the end
MAX_TRACE_ID_CHARS = 200                   # TaaS accepts a caller trace id of 1 to 200 characters
MAX_ITEMS_PER_REQUEST = 200                # TaaS refuses a request with more items (its MAX_ITEMS_PER_REQUEST)
MAX_RETRIES_LIMIT = 5                      # the wait doubles on every retry: 20 retries would sleep for days
MAX_TIMEOUT_SECONDS = 600                  # one attempt, as a whole

_ITEM_ERROR_KINDS = ("auth", "bad_request", "service")        # the failure kinds an item of a TaaS answer may carry

_PROVIDER_AUTH_REASON = re.compile(r"\bHTTP (?:401|403)\b")     # a 502 detail: "provider 'x' is unavailable: HTTP 401"
_REQUEST_ID = re.compile(r"req_[0-9A-Z]{26}")


class _Retryable(Exception):
    """Internal: this attempt failed in a way worth another try. The text is already safe."""


def _check_text(name: str, value: Any) -> str:
    if not isinstance(value, str) or value.strip() == "":
        raise ValueError(f"TaaSClient needs a non-empty {name}")
    return value.strip()


class TaaSClient:
    """TranslatorClient on the TaaS service. See the module docstring for the error mapping.

    A call is split into requests of at most `max_batch_size` texts (TaaS refuses more than its MAX_ITEMS_PER_REQUEST, 200
    by default). A failed attempt is retried up to `max_retries` more times with exponential backoff
    (backoff_seconds * 2^n). The provider and the model of each task come from the persona's config; `trace_id` (for
    example the submission id) is sent as TaaS's `caller_trace_id` so a call can be followed from here to TaaS's log."""

    def __init__(self, url: str, token: str, tenant_id: str, *, translation_provider: str, translation_model: str,
                 transliteration_provider: str, transliteration_model: str, timeout_seconds: float = 150.0,
                 max_retries: int = 2, backoff_seconds: float = 1.0, max_batch_size: int = 100, glossary: str = "off",
                 trace_id: Optional[str] = None, transport: Optional[httpx.AsyncBaseTransport] = None,
                 allow_insecure_http: bool = False):
        url = _check_text("url", url)
        parts = urllib.parse.urlsplit(url)
        if parts.scheme.lower() not in ("http", "https") or parts.hostname is None:
            raise ValueError("TaaSClient url must be an http:// or https:// URL")
        if parts.scheme.lower() == "http" and not allow_insecure_http and not is_loopback_host(parts.hostname):
            # the bearer token and the respondents' answers are in every request
            raise ValueError("TaaSClient url is plaintext http:// to a host other than this machine; use https:// "
                             "or pass allow_insecure_http=True for a service inside your own network")
        self._base_url = url.rstrip("/")
        self._token = _check_text("token", token)
        self._tenant_id = _check_text("tenant_id", tenant_id)
        self._translation = (_check_text("translation_provider", translation_provider),
                             _check_text("translation_model", translation_model))
        self._transliteration = (_check_text("transliteration_provider", transliteration_provider),
                                 _check_text("transliteration_model", transliteration_model))
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) \
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be a positive number")
        if timeout_seconds > MAX_TIMEOUT_SECONDS:
            raise ValueError(f"timeout_seconds must be at most {MAX_TIMEOUT_SECONDS}")
        if max_retries < 0 or max_retries > MAX_RETRIES_LIMIT:
            raise ValueError(f"max_retries must be between 0 and {MAX_RETRIES_LIMIT} (the wait doubles on every retry)")
        if backoff_seconds < 0:
            raise ValueError("backoff_seconds must be 0 or more")
        if max_batch_size < 1 or max_batch_size > MAX_ITEMS_PER_REQUEST:
            raise ValueError(f"max_batch_size must be between 1 and {MAX_ITEMS_PER_REQUEST} (TaaS refuses more items in one request)")
        if trace_id is not None and not (isinstance(trace_id, str) and 0 < len(trace_id) <= MAX_TRACE_ID_CHARS):
            raise ValueError(f"trace_id must be a string of 1 to {MAX_TRACE_ID_CHARS} characters")
        if glossary not in GLOSSARY_MODES:
            raise ValueError(f"glossary must be one of {', '.join(repr(m) for m in GLOSSARY_MODES)}")
        self._glossary = glossary
        self._trace_id = trace_id
        self._timeout_seconds = float(timeout_seconds)
        self._max_retries = max_retries
        self._backoff_seconds = backoff_seconds
        self._max_batch_size = max_batch_size
        # follow_redirects stays False: a redirect would forward the Authorization header to another host
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(float(timeout_seconds)), follow_redirects=False, transport=transport)

    def __repr__(self) -> str:
        return (f"TaaSClient(url={self._base_url!r}, tenant={self._tenant_id!r}, translation={self._translation!r}, "
                f"transliteration={self._transliteration!r}, glossary={self._glossary!r}, max_batch_size={self._max_batch_size}, "
                f"max_retries={self._max_retries})")

    async def aclose(self) -> None:
        await self._http.aclose()

    @property
    def supports_transliterate_translate(self) -> bool:
        """TaaS serves the one-call conversion only when both tasks run on the same provider."""
        return self._translation[0] == self._transliteration[0]

    async def translate(self, texts: Sequence[str], src: str, tgt: str = "en") -> List[str]:
        """Native -> target language (English by default). One output per input, same order."""
        return await self._run(TRANSLATE_PATH, texts, src, tgt, {}, glossary=True)

    async def transliterate(self, texts: Sequence[str], src: str, tgt: str) -> List[str]:
        """Spelling in another script (e.g. en -> kn for Romanized text, kn -> en for a place name). Same order."""
        return await self._run(TRANSLITERATE_PATH, texts, src, tgt, {}, glossary=False)

    async def transliterate_translate(self, texts: Sequence[str], src: str, tgt: str = "en") -> List[str]:
        """Romanized text of language `src` (Latin letters) -> `tgt` in one call. One output per input, same order."""
        if not self.supports_transliterate_translate:
            raise ValueError("transliterate_translate needs the translation and the transliteration task on the same provider")
        return await self._run(TRANSLITERATE_TRANSLATE_PATH, texts, src, tgt,
                               {"transliteration_model": self._transliteration[1]}, glossary=True)

    async def _run(self, path: str, texts: Sequence[str], src: str, tgt: str, extra: Mapping[str, Any],
                   *, glossary: bool) -> List[str]:
        for name, value in (("src", src), ("tgt", tgt)):
            if not isinstance(value, str) or value.strip() == "":
                raise ValueError(f"{name} language code must be a non-empty string")
        for text in texts:
            if not isinstance(text, str):
                raise ValueError("texts must be strings")
        provider, model = self._transliteration if path == TRANSLITERATE_PATH else self._translation
        outputs: List[str] = []
        for start in range(0, len(texts), self._max_batch_size):
            body: Dict[str, Any] = {
                "provider": provider, "model": model, "source_language": src, "target_language": tgt,
                "items": [{"id": str(i), "text": t} for i, t in enumerate(texts[start:start + self._max_batch_size])],
            }
            body.update(extra)
            if glossary and self._glossary != "off" and tgt == "en":     # TaaS applies the glossary to English output only
                body["options"] = {"glossary": self._glossary}
            if self._trace_id is not None:
                body["trace"] = {"caller_trace_id": self._trace_id}
            outputs.extend(await self._request(path, body))
        return outputs

    async def _request(self, path: str, body: Dict[str, Any]) -> List[str]:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")      # UTF-8 as is: escaping would send 6 bytes per Indic letter
        headers = {"Authorization": f"Bearer {self._token}", "X-Tenant-Id": self._tenant_id,
                   "Content-Type": "application/json", "Accept": "application/json"}
        attempts = self._max_retries + 1
        for attempt in range(attempts):
            try:
                try:
                    # The httpx timeout is per phase (connect, each read): a server that answers one byte at a time would
                    # never trip it. This is the deadline of the WHOLE attempt.
                    return await asyncio.wait_for(self._attempt(path, payload, headers, len(body["items"])),
                                                  timeout=self._timeout_seconds)
                except asyncio.TimeoutError:
                    raise _Retryable("timeout") from None
            except _Retryable as exc:
                reason = str(exc)
                if attempt + 1 >= attempts:
                    raise TranslationServiceError(f"{reason} (gave up after {attempts} attempt(s))") from None
                logger.warning("taas %s: %s, retry %d of %d", path, reason, attempt + 1, self._max_retries)
                await asyncio.sleep(self._backoff_seconds * (2 ** attempt))
        raise TranslationServiceError("no attempt was made")     # unreachable: attempts >= 1

    async def _attempt(self, path: str, payload: bytes, headers: Mapping[str, str], expected: int) -> List[str]:
        try:
            async with self._http.stream("POST", self._base_url + path, content=payload, headers=headers) as response:
                status = response.status_code
                request_id = response.headers.get("x-request-id", "")
                chunks: List[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise TranslationServiceError(f"response body larger than {MAX_RESPONSE_BYTES} bytes", ERROR_SERVICE)
                    chunks.append(chunk)
        except TranslationServiceError:
            raise
        except httpx.TimeoutException:
            raise _Retryable("timeout") from None
        except httpx.TransportError as exc:
            raise _Retryable(f"network error ({type(exc).__name__})") from None
        except Exception as exc:                    # a client bug: only the class is reported, the cause is dropped
            raise TranslationServiceError(f"unexpected client error ({type(exc).__name__})") from None
        data = b"".join(chunks)
        if status >= 400 and _REQUEST_ID.fullmatch(request_id) is not None:
            logger.warning("taas %s: HTTP %d, TaaS request id %s", path, status, request_id)
        if 200 <= status < 300:
            return self._outputs(data, expected)
        if status in AUTH_STATUSES:
            raise TranslationServiceError(f"HTTP {status}", ERROR_AUTH)
        if status == 502 and _PROVIDER_AUTH_REASON.search(self._detail(data)) is not None:
            raise TranslationServiceError(f"HTTP {status} (the provider rejected TaaS's credentials)", ERROR_AUTH)
        if status >= 500 or status in RETRIED_STATUSES:
            raise _Retryable(f"HTTP {status}")
        if status in WRONG_URL_STATUSES:
            raise TranslationServiceError(f"HTTP {status} (is TAAS_URL right?)", ERROR_SERVICE)
        if 400 <= status < 500:
            raise TranslationServiceError(f"HTTP {status}", ERROR_BAD_REQUEST)
        raise TranslationServiceError(f"HTTP {status} (redirects are not followed)", ERROR_SERVICE)

    @staticmethod
    def _detail(data: bytes) -> str:
        """The `detail` text of a TaaS error body ("" when there is none); only ever matched against, never logged or raised."""
        try:
            detail = json.loads(data.decode("utf-8")).get("detail")
        except (ValueError, UnicodeDecodeError, AttributeError):
            return ""
        return detail if isinstance(detail, str) else ""

    @staticmethod
    def _outputs(data: bytes, expected: int) -> List[str]:    # ConvertedText items (a str that knows what the glossary did)
        try:
            body = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):    # JSONDecodeError is a ValueError
            raise _Retryable("malformed JSON response") from None
        results = body.get("results") if isinstance(body, dict) else None
        if not isinstance(results, list) or len(results) != expected:
            raise TranslationServiceError("unexpected response shape")
        by_id: Dict[str, Mapping[str, Any]] = {}
        for item in results:
            item_id = item.get("id") if isinstance(item, dict) else None
            if not isinstance(item_id, str) or item_id in by_id:
                raise TranslationServiceError("unexpected response shape")
            by_id[item_id] = item
        ordered = [by_id.get(str(i)) for i in range(expected)]
        if any(item is None for item in ordered):
            raise TranslationServiceError("unexpected response shape")

        failed_kinds: List[str] = []
        texts: List[str] = []
        for item in ordered:
            status = item.get("status")
            if status == "failed":
                error = item.get("error")
                kind = error.get("kind") if isinstance(error, dict) else None
                failed_kinds.append(kind if kind in _ITEM_ERROR_KINDS else "service")     # a word of TaaS, never an arbitrary string
                texts.append("")
                continue
            text = item.get("text")
            if status not in ("ok", "needs_review") or not isinstance(text, str):
                raise TranslationServiceError("unexpected response shape")
            if status == "needs_review":
                marker = GLOSSARY_FLAGGED
            elif item.get("corrected") is True:
                marker = GLOSSARY_CORRECTED
            else:
                marker = None
            texts.append(ConvertedText(text, marker))
        if len(failed_kinds) > 0:
            raise TranslationServiceError(
                f"{len(failed_kinds)} of {expected} item(s) failed ({', '.join(sorted(set(failed_kinds)))})",
                TaaSClient._batch_kind(failed_kinds))
        return texts

    @staticmethod
    def _batch_kind(failed_kinds: Sequence[str]) -> str:
        """auth wins (a setup problem), then anything a later try may fix; only when every failed item was refused for its
        own text is the batch bad_request (the engine then isolates the failing text)."""
        if "auth" in failed_kinds:
            return ERROR_AUTH
        if all(kind == "bad_request" for kind in failed_kinds):
            return ERROR_BAD_REQUEST
        return ERROR_SERVICE
