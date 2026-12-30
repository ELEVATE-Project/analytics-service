"""
Unit tests of TaaSClient (app/services/translation/taas.py): the request it sends, the way every TaaS answer is mapped to
the TranslatorClient contract (texts, or a TranslationServiceError with a kind), retries, and the safety rules. The transport
is httpx.MockTransport: no network, no real token. Synthetic data only. The engine is run on top of the client at the end.
"""
import asyncio
import json
import logging

import httpx
import pytest

from app.services.translation import TaaSClient, translate_answers
from app.services.translation.types import (
    ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_SERVICE, GLOSSARY_CORRECTED, GLOSSARY_FLAGGED, STATUS_FAILED, STATUS_NEEDS_REVIEW, STATUS_OK, AnswerIn, TranslationConfig,
    TranslationServiceError)

URL = "https://taas.example.org"
TOKEN = "svc_synthetic-token-1234567890"
TENANT = "mitra"
REQUEST_ID = "req_01MA7MX3JBB5RH363DT8T9C2WA"


def _run(coro):
    return asyncio.run(coro)


def _client(handler, **kwargs):
    options = dict(translation_provider="bhashini", translation_model="t/model", transliteration_provider="bhashini",
                   transliteration_model="x/model", backoff_seconds=0.0)
    options.update(kwargs)
    return TaaSClient(URL, TOKEN, TENANT, transport=httpx.MockTransport(handler), **options)


def _ok(items, **extra):
    return {"request_id": REQUEST_ID, "provider": "bhashini", "model": "t/model", "source_language": "hi",
            "target_language": "en", "results": items, "usage": {"items": len(items), "chars": 0, "failed": 0}, **extra}


def _echo(request):
    """A TaaS that translates every text to 'EN(<text>)'."""
    body = json.loads(request.content)
    return httpx.Response(200, json=_ok([{"id": i["id"], "status": "ok", "text": f"EN({i['text']})"} for i in body["items"]]))


def _call(client, texts=("एक", "दो"), src="hi", tgt="en"):
    async def go():
        try:
            return await client.translate(list(texts), src, tgt)
        finally:
            await client.aclose()
    return _run(go())


def _error(client, **kwargs):
    with pytest.raises(TranslationServiceError) as caught:
        _call(client, **kwargs)
    return caught.value


# ------------------------------------------------------------------------------------------------ the request

def test_translate_sends_the_documented_request_and_returns_the_texts_in_order():
    seen = []

    def handler(request):
        seen.append(request)
        return _echo(request)
    assert _call(_client(handler), ["एक", "दो"]) == ["EN(एक)", "EN(दो)"]
    request = seen[0]
    assert request.method == "POST" and str(request.url) == f"{URL}/v1/translate"
    assert request.headers["authorization"] == f"Bearer {TOKEN}" and request.headers["x-tenant-id"] == TENANT
    assert request.headers["content-type"] == "application/json"
    raw = request.content.decode("utf-8")
    assert "एक" in raw and "\\u" not in raw                     # UTF-8 as is, not 6 bytes per letter
    assert json.loads(raw) == {"provider": "bhashini", "model": "t/model", "source_language": "hi", "target_language": "en",
                               "items": [{"id": "0", "text": "एक"}, {"id": "1", "text": "दो"}]}


def test_transliterate_uses_its_own_endpoint_provider_and_model():
    seen = []

    def handler(request):
        seen.append(request)
        return _echo(request)
    client = _client(handler, transliteration_provider="other", transliteration_model="x/translit-7")

    async def go():
        try:
            return await client.transliterate(["namaste"], "en", "hi")
        finally:
            await client.aclose()
    assert _run(go()) == ["EN(namaste)"]
    assert str(seen[0].url) == f"{URL}/v1/transliterate"
    assert json.loads(seen[0].content) == {"provider": "other", "model": "x/translit-7", "source_language": "en",
                                           "target_language": "hi", "items": [{"id": "0", "text": "namaste"}]}


def test_the_trace_id_is_sent_only_when_given_and_a_trailing_slash_of_the_url_is_dropped():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return _echo(request)
    _call(_client(handler, trace_id="sub-123"), ["एक"])
    _call(_client(handler), ["एक"])
    assert seen[0]["trace"] == {"caller_trace_id": "sub-123"} and "trace" not in seen[1]
    urls = []
    client = TaaSClient(URL + "/", TOKEN, TENANT, translation_provider="p", translation_model="m", transliteration_provider="p",
                        transliteration_model="m", transport=httpx.MockTransport(lambda r: urls.append(str(r.url)) or _echo(r)))
    _call(client, ["एक"])
    assert urls == [f"{URL}/v1/translate"]


def test_a_large_call_is_split_into_requests_of_the_batch_size_and_the_order_is_kept():
    sizes = []

    def handler(request):
        sizes.append(len(json.loads(request.content)["items"]))
        return _echo(request)
    texts = [f"t{i}" for i in range(7)]
    assert _call(_client(handler, max_batch_size=3), texts) == [f"EN(t{i})" for i in range(7)]
    assert sizes == [3, 3, 1]


def test_no_texts_make_no_request():
    assert _call(_client(lambda r: pytest.fail("no request expected")), []) == []


def test_results_are_matched_by_id_not_by_position():
    def handler(request):
        items = json.loads(request.content)["items"]
        return httpx.Response(200, json=_ok([{"id": i["id"], "status": "ok", "text": f"EN({i['text']})"} for i in reversed(items)]))
    assert _call(_client(handler), ["a", "b", "c"]) == ["EN(a)", "EN(b)", "EN(c)"]


def test_a_needs_review_item_still_carries_its_text():
    def handler(request):
        return httpx.Response(200, json=_ok([{"id": "0", "status": "needs_review", "text": "Farming"}]))
    assert _call(_client(handler), ["x"]) == ["Farming"]


# ------------------------------------------------------------------------------------------------ item failures

def _failed(*kinds):
    def handler(request):
        items = json.loads(request.content)["items"]
        results = []
        for i, item in enumerate(items):
            kind = kinds[i] if i < len(kinds) else None
            results.append({"id": item["id"], "status": "failed", "error": {"kind": kind, "message": "X"}} if kind is not None
                           else {"id": item["id"], "status": "ok", "text": "fine"})
        return httpx.Response(200, json=_ok(results))
    return handler


@pytest.mark.parametrize("kinds,expected", [
    (("bad_request",), ERROR_BAD_REQUEST),
    (("bad_request", "bad_request"), ERROR_BAD_REQUEST),
    (("service",), ERROR_SERVICE),
    (("quota",), ERROR_SERVICE),
    (("bad_request", "service"), ERROR_SERVICE),
    (("auth",), ERROR_AUTH),
    (("bad_request", "service", "auth"), ERROR_AUTH),
    (("something-new",), ERROR_SERVICE),
])
def test_failed_items_raise_with_the_kind_of_the_batch(kinds, expected):
    error = _error(_client(_failed(*kinds)), texts=["a", "b", "c"])
    assert error.kind == expected and "failed" in str(error)


def test_the_message_of_an_item_failure_is_not_repeated():
    def handler(request):
        return httpx.Response(200, json=_ok([{"id": "0", "status": "failed", "error": {"kind": "service", "message": "echoed क text"}}]))
    error = _error(_client(handler), texts=["क"])
    assert "echoed" not in str(error) and "क" not in str(error)


def test_an_unknown_failure_kind_of_an_item_never_enters_the_message_and_counts_as_a_service_failure():
    def handler(request):
        return httpx.Response(200, json=_ok([{"id": "0", "status": "failed",
                                              "error": {"kind": "क leaked-name-9876", "message": "x"}}]))
    error = _error(_client(handler), texts=["क"])
    assert "leaked" not in str(error) and "क" not in str(error) and "9876" not in str(error)
    assert error.kind == "service" and "service" in str(error)


# ------------------------------------------------------------------------------------------------ HTTP errors

@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_token_or_tenant_is_an_auth_error_and_is_not_retried(status):
    calls = []
    error = _error(_client(lambda r: calls.append(1) or httpx.Response(status, json={"detail": "Invalid bearer token."})))
    assert error.kind == ERROR_AUTH and str(error) == f"HTTP {status}" and len(calls) == 1


def test_a_provider_credential_failure_inside_taas_is_an_auth_error_and_is_not_retried():
    calls = []
    body = {"detail": "provider 'bhashini' is unavailable: HTTP 401"}
    error = _error(_client(lambda r: calls.append(1) or httpx.Response(502, json=body)))
    assert error.kind == ERROR_AUTH and len(calls) == 1 and "401" not in str(error).replace("HTTP 502", "")


def test_a_502_for_another_reason_is_retried_and_then_a_service_error():
    calls = []
    body = {"detail": "provider 'bhashini' is unavailable: HTTP 503 (gave up after 4 attempt(s))"}
    error = _error(_client(lambda r: calls.append(1) or httpx.Response(502, json=body), max_retries=2))
    assert error.kind == ERROR_SERVICE and len(calls) == 3 and "gave up after 3 attempt(s)" in str(error)


@pytest.mark.parametrize("status", [408, 429, 500, 503])
def test_a_retryable_status_that_clears_up_gives_the_texts(status):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(status, json={"detail": "x"}) if len(calls) < 3 else _echo(request)
    assert _call(_client(handler, max_retries=2), ["एक"]) == ["EN(एक)"] and len(calls) == 3


def test_max_retries_zero_means_one_attempt():
    calls = []
    error = _error(_client(lambda r: calls.append(1) or httpx.Response(503, json={}), max_retries=0))
    assert len(calls) == 1 and error.kind == ERROR_SERVICE


@pytest.mark.parametrize("status", [404, 405])
def test_a_wrong_url_is_a_service_error_at_once_not_bad_request(status):
    calls = []
    error = _error(_client(lambda r: calls.append(1) or httpx.Response(status, json={"detail": "Not Found"})))
    assert error.kind == ERROR_SERVICE and len(calls) == 1 and "TAAS_URL" in str(error)


@pytest.mark.parametrize("status", [400, 413, 422])
def test_other_client_errors_are_bad_request_and_not_retried(status):
    calls = []
    error = _error(_client(lambda r: calls.append(1) or httpx.Response(status, json={"detail": "echo of क"})))
    assert error.kind == ERROR_BAD_REQUEST and len(calls) == 1 and str(error) == f"HTTP {status}"


def test_a_redirect_is_not_followed_and_the_token_goes_nowhere_else():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://evil.example/steal"})
    error = _error(_client(handler))
    assert error.kind == ERROR_SERVICE and "redirects are not followed" in str(error) and seen == [f"{URL}/v1/translate"]


def test_a_network_error_and_a_timeout_are_retried_then_a_service_error():
    for exc in (httpx.ConnectError("boom with क"), httpx.ReadTimeout("slow")):
        calls = []

        def handler(request, exc=exc):
            calls.append(1)
            raise exc
        error = _error(_client(handler, max_retries=1))
        assert error.kind == ERROR_SERVICE and len(calls) == 2
        assert "क" not in str(error) and "boom" not in str(error)


def test_an_unexpected_client_error_is_reported_by_class_only():
    def handler(request):
        raise RuntimeError("secret क detail")
    error = _error(_client(handler))
    assert str(error) == "unexpected client error (RuntimeError)" and error.kind == ERROR_SERVICE


def test_a_response_that_is_too_large_is_refused(monkeypatch):
    import app.services.translation.taas as module
    monkeypatch.setattr(module, "MAX_RESPONSE_BYTES", 50)
    error = _error(_client(_echo))
    assert error.kind == ERROR_SERVICE and "larger than 50 bytes" in str(error)


# ------------------------------------------------------------------------------------------------ answers it cannot trust

def test_malformed_json_is_retried_and_other_wrong_shapes_fail_at_once():
    calls = []
    error = _error(_client(lambda r: calls.append(1) or httpx.Response(200, content=b"<html>"), max_retries=1))
    assert len(calls) == 2 and "malformed JSON" in str(error)
    wrong = [
        {"results": "nope"},
        [],
        {"results": []},                                                                              # one text, no result
        {"results": [{"id": "0", "status": "ok", "text": "a"}, {"id": "0", "status": "ok", "text": "b"}]},   # duplicate id
        {"results": [{"id": "7", "status": "ok", "text": "a"}]},                                       # an id we never sent
        {"results": [{"id": "0", "status": "ok"}]},                                                    # ok without a text
        {"results": [{"id": "0", "status": "ok", "text": 5}]},
        {"results": [{"id": "0", "status": "weird", "text": "a"}]},
        {"results": ["x"]},
    ]
    for body in wrong:
        calls.clear()
        error = _error(_client(lambda r, body=body: calls.append(1) or httpx.Response(200, json=body)), texts=["x"])
        assert str(error) == "unexpected response shape" and len(calls) == 1, body


# ------------------------------------------------------------------------------------------------ safety

def test_the_token_is_in_no_repr_message_or_log_line(caplog):
    caplog.set_level(logging.DEBUG)
    client = _client(lambda r: httpx.Response(503, headers={"x-request-id": REQUEST_ID}, json={"detail": "x"}), max_retries=1)
    error = _error(client, texts=["क"])
    assert TOKEN not in repr(client) and TOKEN not in str(error) and TOKEN not in caplog.text
    assert "क" not in caplog.text and "क" not in str(error)
    assert REQUEST_ID in caplog.text                    # TaaS's own request id is what lets an operator find the call


def test_only_a_request_id_of_the_exact_shape_is_logged(caplog):
    caplog.set_level(logging.WARNING)
    _error(_client(lambda r: httpx.Response(422, headers={"x-request-id": "req_<script>क"}, json={})))
    assert "<script>" not in caplog.text and "req_" not in caplog.text


@pytest.mark.parametrize("kwargs,match", [
    (dict(url=""), "url"), (dict(url="ftp://x"), "http"), (dict(url="https://"), "http"), (dict(token=" "), "token"),
    (dict(tenant_id=""), "tenant_id"), (dict(translation_provider=""), "translation_provider"),
    (dict(translation_model=" "), "translation_model"), (dict(transliteration_provider=None), "transliteration_provider"),
    (dict(transliteration_model=""), "transliteration_model"), (dict(timeout_seconds=0), "timeout_seconds"),
    (dict(timeout_seconds=float("nan")), "timeout_seconds"), (dict(max_retries=-1), "max_retries"),
    (dict(backoff_seconds=-1), "backoff_seconds"), (dict(max_batch_size=0), "max_batch_size"), (dict(trace_id=""), "trace_id"),
    (dict(trace_id="x" * 201), "trace_id"),
    (dict(max_batch_size=201), "max_batch_size"), (dict(max_retries=6), "max_retries"), (dict(timeout_seconds=601), "timeout_seconds"),
])
def test_the_constructor_refuses_a_bad_setting(kwargs, match):
    options = dict(url=URL, token=TOKEN, tenant_id=TENANT, translation_provider="p", translation_model="m",
                   transliteration_provider="p", transliteration_model="m")
    options.update(kwargs)
    with pytest.raises(ValueError, match=match):
        TaaSClient(**options)


def test_the_client_refuses_plaintext_http_to_another_host_unless_it_is_allowed():
    options = dict(token=TOKEN, tenant_id=TENANT, translation_provider="p", translation_model="m",
                   transliteration_provider="p", transliteration_model="m")
    with pytest.raises(ValueError, match="plaintext"):
        TaaSClient(url="http://taas:8000", **options)
    assert TaaSClient(url="http://taas:8000", allow_insecure_http=True, **options) is not None
    assert TaaSClient(url="http://localhost:8001", **options) is not None
    assert TaaSClient(url="https://taas.example.org", **options) is not None


def test_a_bad_language_code_or_a_non_string_text_is_a_programming_error():
    client = _client(_echo)
    with pytest.raises(ValueError, match="src"):
        _run(client.translate(["x"], " ", "en"))
    with pytest.raises(ValueError, match="strings"):
        _run(client.translate([5], "hi", "en"))
    _run(client.aclose())


# ------------------------------------------------------------------------------------------------ with the engine

CONFIG = TranslationConfig(service="taas", translation_model="t/model", transliteration_model="x/model",
                           translation_provider="bhashini", transliteration_provider="bhashini")


def _answers(*texts, language="kn"):
    return [AnswerIn(sequence=i * 2, question_key=f"Q{i}", text=t, language_hint=language) for i, t in enumerate(texts, start=1)]


def test_the_engine_runs_on_the_taas_client_for_native_and_romanized_answers():
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append((request.url.path, body["source_language"], body["target_language"]))
        if request.url.path.endswith("/transliterate-translate"):
            results = [{"id": i["id"], "status": "ok", "text": "I want to be a teacher", "transliterated_text": "ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು"}
                       for i in body["items"]]
        else:
            results = [{"id": i["id"], "status": "ok", "text": f"EN({i['text']})"} for i in body["items"]]
        return httpx.Response(200, json=_ok(results))
    answers = _answers("ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು", "nanage shikshaka aagabeku", "Yes")

    async def go():
        client = _client(handler)
        try:
            return await translate_answers(answers, CONFIG, client)
        finally:
            await client.aclose()
    results = _run(go())
    assert results[0].status == STATUS_OK and results[0].translated == "EN(ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು)"
    assert results[1].status in (STATUS_OK, STATUS_NEEDS_REVIEW) and results[1].translated == "I want to be a teacher"
    assert results[2].translated is None                                           # English: no call
    # the Romanized answer takes ONE call (transliterate-translate), not a transliterate and a translate
    assert calls == [("/v1/translate", "kn", "en"), ("/v1/transliterate-translate", "kn", "en")]


def test_one_bad_text_among_several_fails_alone_through_the_engines_isolation():
    def handler(request):
        items = json.loads(request.content)["items"]
        if len(items) > 1:      # the batch is refused because one text is
            return httpx.Response(200, json=_ok([{"id": i["id"], "status": "failed", "error": {"kind": "bad_request", "message": "x"}}
                                                 if "BAD" in i["text"] else {"id": i["id"], "status": "ok", "text": "fine"}
                                                 for i in items]))
        item = items[0]
        if "BAD" in item["text"]:
            return httpx.Response(200, json=_ok([{"id": item["id"], "status": "failed", "error": {"kind": "bad_request", "message": "x"}}]))
        return httpx.Response(200, json=_ok([{"id": item["id"], "status": "ok", "text": "fine"}]))
    answers = _answers("ಒಂದು", "ಎರಡು BAD", "ಮೂರು")

    async def go():
        client = _client(handler)
        try:
            return await translate_answers(answers, CONFIG, client)
        finally:
            await client.aclose()
    results = _run(go())
    assert [r.status for r in results] == [STATUS_OK, STATUS_FAILED, STATUS_OK]
    assert results[1].error_kind == ERROR_BAD_REQUEST


def test_a_rejected_token_fails_every_answer_with_the_auth_kind_so_the_step_uses_no_attempt():
    answers = _answers("ಒಂದು", "ಎರಡು")

    async def go():
        client = _client(lambda r: httpx.Response(401, json={"detail": "Invalid bearer token."}))
        try:
            return await translate_answers(answers, CONFIG, client)
        finally:
            await client.aclose()
    results = _run(go())
    assert [r.status for r in results] == [STATUS_FAILED, STATUS_FAILED] and {r.error_kind for r in results} == {ERROR_AUTH}


# ------------------------------------------------------------------------------------------------ transliterate-translate

def _combined(client, texts=("nanage shikshaka aagabeku",), src="kn", tgt="en"):
    async def go():
        try:
            return await client.transliterate_translate(list(texts), src, tgt)
        finally:
            await client.aclose()
    return _run(go())


def test_transliterate_translate_sends_one_call_with_both_models_and_returns_the_english_texts():
    seen = []

    def handler(request):
        seen.append(request)
        return _echo(request)
    client = _client(handler, translation_model="t/translate-9", transliteration_model="x/translit-7")
    assert client.supports_transliterate_translate is True
    assert _combined(client, ["a b", "c d"]) == ["EN(a b)", "EN(c d)"]
    assert len(seen) == 1 and str(seen[0].url) == f"{URL}/v1/transliterate-translate"
    assert json.loads(seen[0].content) == {
        "provider": "bhashini", "model": "t/translate-9", "transliteration_model": "x/translit-7", "source_language": "kn",
        "target_language": "en", "items": [{"id": "0", "text": "a b"}, {"id": "1", "text": "c d"}]}


def test_transliterate_translate_needs_the_same_provider_for_both_tasks():
    client = _client(_echo, translation_provider="google", translation_model="t/m", transliteration_provider="bhashini")
    assert client.supports_transliterate_translate is False
    with pytest.raises(ValueError, match="same provider"):
        _run(client.transliterate_translate(["x"], "kn", "en"))
    _run(client.aclose())


def test_without_the_one_call_the_engine_makes_the_two_calls_itself():
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(request.url.path)
        text = "ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು" if request.url.path.endswith("/transliterate") else "I want to be a teacher"
        return httpx.Response(200, json=_ok([{"id": i["id"], "status": "ok", "text": text} for i in body["items"]]))
    config = TranslationConfig(service="taas", translation_model="t/model", transliteration_model="x/model",
                               translation_provider="google", transliteration_provider="bhashini")

    async def go():
        client = _client(handler, translation_provider="google")
        try:
            return await translate_answers(_answers("nanage shikshaka aagabeku"), config, client)
        finally:
            await client.aclose()
    results = _run(go())
    assert calls == ["/v1/transliterate", "/v1/translate"]
    assert results[0].translated == "I want to be a teacher"


def test_a_failed_item_of_the_one_call_is_mapped_like_any_other_and_the_engine_isolates_the_bad_text():
    calls = []

    def handler(request):
        items = json.loads(request.content)["items"]
        calls.append(len(items))
        return httpx.Response(200, json=_ok([
            {"id": i["id"], "status": "failed", "error": {"kind": "bad_request", "message": "x"}} if "bad" in i["text"]
            else {"id": i["id"], "status": "ok", "text": "fine"} for i in items]))
    answers = _answers("nanage shikshaka aagabeku", "bad nanage shikshaka aagabeku", "naanu shaale ge hogtini")

    async def go():
        client = _client(handler)
        try:
            return await translate_answers(answers, CONFIG, client)
        finally:
            await client.aclose()
    results = _run(go())
    assert results[1].status == STATUS_FAILED and results[0].status != STATUS_FAILED and results[2].status != STATUS_FAILED
    assert results[1].error_kind == ERROR_BAD_REQUEST
    assert calls[0] == 3 and sorted(calls[1:]) == [1, 1, 1]          # the batch, then text by text


# ------------------------------------------------------------------------------------------------ glossary

@pytest.mark.parametrize("mode", ["flag", "replace"])
def test_the_glossary_mode_is_sent_on_the_translating_calls_into_english_only(mode):
    bodies = []

    def handler(request):
        bodies.append((request.url.path, json.loads(request.content)))
        return _echo(request)
    client = _client(handler, glossary=mode)

    async def go():
        try:
            await client.translate(["x"], "kn", "en")
            await client.transliterate_translate(["y"], "kn", "en")
            await client.transliterate(["z"], "kn", "en")
            await client.translate(["x"], "en", "kn")
        finally:
            await client.aclose()
    _run(go())
    assert [(p, b.get("options")) for p, b in bodies] == [
        ("/v1/translate", {"glossary": mode}), ("/v1/transliterate-translate", {"glossary": mode}),
        ("/v1/transliterate", None), ("/v1/translate", None)]


def test_without_a_glossary_mode_no_options_are_sent():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return _echo(request)
    for client in (_client(handler), _client(handler, glossary="off")):
        _call(client)
    assert len(bodies) == 2 and all("options" not in body for body in bodies)


def test_a_bad_glossary_mode_is_refused_and_the_mode_is_in_the_repr():
    with pytest.raises(ValueError, match="glossary"):
        _client(_echo, glossary="on")
    client = _client(_echo, glossary="flag")
    assert "glossary='flag'" in repr(client)
    _run(client.aclose())


def test_the_outputs_say_what_the_glossary_did_to_each_text():
    def handler(request):
        return httpx.Response(200, json=_ok([
            {"id": "0", "status": "ok", "text": "plain", "corrected": False, "glossary": []},
            {"id": "1", "status": "ok", "text": "farming", "corrected": True, "glossary": [{"native": "x"}]},
            {"id": "2", "status": "needs_review", "text": "business", "corrected": False, "glossary": [{"native": "x"}]}]))
    out = _call(_client(handler, glossary="replace"), ["a", "b", "c"])
    assert out == ["plain", "farming", "business"]                       # still plain strings for everything else
    assert [getattr(o, "glossary", "missing") for o in out] == [None, GLOSSARY_CORRECTED, GLOSSARY_FLAGGED]


def _glossary_answer_run(items, texts):
    def handler(request):
        return httpx.Response(200, json=_ok(items(json.loads(request.content)["items"])))

    async def go():
        client = _client(handler, glossary="flag")
        try:
            return await translate_answers(_answers(*texts), CONFIG, client)
        finally:
            await client.aclose()
    return _run(go())


def test_a_flagged_answer_is_stored_as_needs_review_and_a_corrected_one_as_ok_both_with_the_marker():
    def items(sent):
        return [{"id": sent[0]["id"], "status": "needs_review", "text": "business", "corrected": False},
                {"id": sent[1]["id"], "status": "ok", "text": "farming", "corrected": True},
                {"id": sent[2]["id"], "status": "ok", "text": "school", "corrected": False}]
    results = _glossary_answer_run(items, ["ಒಂದು", "ಎರಡು", "ಮೂರು"])
    assert [(r.status, r.translated, r.glossary) for r in results] == [
        (STATUS_NEEDS_REVIEW, "business", GLOSSARY_FLAGGED), (STATUS_OK, "farming", GLOSSARY_CORRECTED), (STATUS_OK, "school", None)]


def test_a_flagged_romanized_answer_comes_back_through_the_one_call_with_its_marker():
    def items(sent):
        return [{"id": sent[0]["id"], "status": "needs_review", "text": "business plan", "corrected": False}]
    results = _glossary_answer_run(items, ["nanage vyavasaya beku"])
    assert results[0].status == STATUS_NEEDS_REVIEW and results[0].glossary == GLOSSARY_FLAGGED
    assert results[0].translated == "business plan" and results[0].method == "romanized"


# ------------------------------------------------------------------------------------------------ the deadline of a whole attempt

def test_an_attempt_that_never_finishes_is_cut_at_the_timeout_and_retried_then_given_up():
    attempts = []

    async def never_answers(request):
        attempts.append(1)
        await asyncio.sleep(30)                       # the mock transport enforces no httpx timeout, like a server that drips bytes
        return _echo(request)
    client = _client(never_answers, timeout_seconds=0.05, max_retries=2)
    error = _error(client)
    assert len(attempts) == 3                        # 1 + 2 retries, each cut at the deadline
    assert str(error) == "timeout (gave up after 3 attempt(s))"


def test_a_slow_but_answering_attempt_inside_the_deadline_succeeds():
    async def slow(request):
        await asyncio.sleep(0.02)
        return _echo(request)
    assert _call(_client(slow, timeout_seconds=5), ["एक"]) == ["EN(एक)"]
