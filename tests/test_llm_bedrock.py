"""
app/services/llm_bedrock.py: the Amazon Bedrock backend of llm_chat_completion (Converse API). The AWS side is FAKED:
a real boto3 `bedrock-runtime` client with botocore's Stubber (it checks the request and the answer against the service
model), or a small fake client for the answers the Stubber refuses to build (malformed shapes, timeouts). No network, no
real LLM call, no AWS credentials. SYNTHETIC data only.
"""
import logging
import traceback

import boto3
import pytest
from botocore.exceptions import (
    ClientError,
    InvalidRegionError,
    NoCredentialsError,
    ParamValidationError,
    PartialCredentialsError,
    ReadTimeoutError,
)
from botocore.stub import Stubber

import app.services.llm as llm
import app.services.llm_bedrock as llm_bedrock
from app.config import settings

SECRET = "zzq-child-words-9876543210"


@pytest.fixture(autouse=True)
def _settings_and_clean_cache(monkeypatch):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "bedrock")
    monkeypatch.setattr(settings, "LLM_MODEL", "global.test.model")
    monkeypatch.setattr(settings, "LLM_TEMPERATURE", 0.0)
    monkeypatch.setattr(settings, "LLM_MAX_TOKENS", 2048)
    monkeypatch.setattr(settings, "LLM_TIMEOUT_SECONDS", 60)
    monkeypatch.setattr(settings, "LLM_LOG_PAYLOADS", False)
    monkeypatch.setattr(settings, "BEDROCK_REGION", "us-east-1")
    monkeypatch.setattr(settings, "BEDROCK_ACCESS_KEY_ID", "test-id")
    monkeypatch.setattr(settings, "BEDROCK_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setattr(settings, "BEDROCK_SESSION_TOKEN", "")
    llm_bedrock._clients.clear()
    llm_bedrock._no_temperature_models.clear()
    yield
    llm_bedrock._clients.clear()
    llm_bedrock._no_temperature_models.clear()


# ------------------------------------------------------------------------------------------------ helpers

def _real_client():
    # never sends anything: the Stubber answers every call
    return boto3.client(
        "bedrock-runtime", region_name="us-east-1", aws_access_key_id="test-id", aws_secret_access_key="test-secret",
    )


def _answer(content, stop="end_turn", usage=None):
    return {
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": stop,
        "usage": usage if usage is not None else {"inputTokens": 11, "outputTokens": 22, "totalTokens": 33},
        "metrics": {"latencyMs": 5},
    }


class _Stubbed:
    def __init__(self, monkeypatch):
        self.client = _real_client()
        self.stubber = Stubber(self.client)
        self.timeouts = []
        monkeypatch.setattr(llm_bedrock, "_client", self._client)

    def _client(self, timeout):
        self.timeouts.append(timeout)
        return self.client

    def __enter__(self):
        self.stubber.activate()
        return self

    def __exit__(self, *exc):
        self.stubber.deactivate()
        return False


@pytest.fixture
def stub(monkeypatch):
    return _Stubbed(monkeypatch)


class _FakeClient:
    """Answers (or raises) whatever it is given, for the cases the Stubber's validation refuses to build."""

    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.response


def _use_fake(monkeypatch, fake):
    monkeypatch.setattr(llm_bedrock, "_client", lambda timeout: fake)
    return fake


def _expected(prompt="the prompt", model="global.test.model", max_tokens=2048, temperature=0.0):
    return {
        "modelId": model,
        "messages": [{"role": "user", "content": [{"text": prompt}]}],
        "inferenceConfig": {"maxTokens": max_tokens, "temperature": temperature},
    }


# ------------------------------------------------------------------------------------------------ the answer

def test_one_text_block_is_the_answer(stub):
    stub.stubber.add_response("converse", _answer([{"text": "hello"}]), _expected())
    with stub:
        text, usage = llm_bedrock.bedrock_chat_completion("the prompt")
    assert text == "hello"
    stub.stubber.assert_no_pending_responses()


def test_the_answer_is_stripped(stub):
    stub.stubber.add_response("converse", _answer([{"text": "  hello \n"}]), _expected())
    with stub:
        text, _ = llm_bedrock.bedrock_chat_completion("the prompt")
    assert text == "hello"


def test_several_text_blocks_are_joined_with_a_newline(stub):
    stub.stubber.add_response("converse", _answer([{"text": "one"}, {"text": "two"}, {"text": "three"}]), _expected())
    with stub:
        text, _ = llm_bedrock.bedrock_chat_completion("the prompt")
    assert text == "one\ntwo\nthree"


def test_a_reasoning_block_is_not_part_of_the_answer(stub):
    content = [
        {"reasoningContent": {"reasoningText": {"text": "private thinking " + SECRET}}},
        {"text": "the visible answer"},
    ]
    stub.stubber.add_response("converse", _answer(content), _expected())
    with stub:
        text, usage = llm_bedrock.bedrock_chat_completion("the prompt")
    assert text == "the visible answer"
    assert SECRET not in text and SECRET not in str(usage)


def test_the_model_defaults_to_the_default_model_when_none_is_given(stub, monkeypatch):
    monkeypatch.setattr(settings, "LLM_MODEL", "global.configured.model")
    stub.stubber.add_response("converse", _answer([{"text": "ok"}]), _expected(model="global.configured.model"))
    with stub:
        llm_bedrock.bedrock_chat_completion("the prompt")
    stub.stubber.assert_no_pending_responses()


def test_a_blank_model_argument_falls_back_to_the_default_model(stub, monkeypatch):
    monkeypatch.setattr(settings, "LLM_MODEL", "global.configured.model")
    stub.stubber.add_response("converse", _answer([{"text": "ok"}]), _expected(model="global.configured.model"))
    with stub:
        llm_bedrock.bedrock_chat_completion("the prompt", model="")


# ------------------------------------------------------------------------------------------------ the request

def test_the_request_is_one_user_message_with_the_model_and_the_inference_config(stub, monkeypatch):
    monkeypatch.setattr(settings, "LLM_TEMPERATURE", 0.3)
    stub.stubber.add_response(
        "converse", _answer([{"text": "ok"}]),
        _expected(prompt="line1\nline2", model="us.openai.gpt-6-luna", max_tokens=77, temperature=0.3),
    )
    with stub:
        llm_bedrock.bedrock_chat_completion("line1\nline2", model="us.openai.gpt-6-luna", max_tokens=77, timeout=9)
    stub.stubber.assert_no_pending_responses()


def test_max_tokens_and_timeout_default_to_the_settings(stub, monkeypatch):
    monkeypatch.setattr(settings, "LLM_MAX_TOKENS", 1234)
    monkeypatch.setattr(settings, "LLM_TIMEOUT_SECONDS", 41)
    stub.stubber.add_response("converse", _answer([{"text": "ok"}]), _expected(max_tokens=1234))
    with stub:
        llm_bedrock.bedrock_chat_completion("the prompt")
    assert stub.timeouts == [41]


def test_the_timeout_argument_picks_the_client(stub):
    stub.stubber.add_response("converse", _answer([{"text": "ok"}]), _expected())
    with stub:
        llm_bedrock.bedrock_chat_completion("the prompt", timeout=17)
    assert stub.timeouts == [17]


def test_the_timeout_is_a_whole_number_of_seconds(monkeypatch):
    seen = []
    fake = _FakeClient(_answer([{"text": "ok"}]))
    monkeypatch.setattr(llm_bedrock, "_client", lambda timeout: (seen.append(timeout), fake)[1])
    llm_bedrock.bedrock_chat_completion("p", timeout=12.0)
    assert seen == [12] and isinstance(seen[0], int)


# ------------------------------------------------------------------------------------------------ usage

def test_usage_uses_the_pipeline_keys_and_keeps_the_extras(stub):
    usage = {
        "inputTokens": 100, "outputTokens": 40, "totalTokens": 140,
        "cacheReadInputTokens": 60, "cacheWriteInputTokens": 5,
    }
    stub.stubber.add_response("converse", _answer([{"text": "ok"}], stop="end_turn", usage=usage), _expected())
    with stub:
        _, result = llm_bedrock.bedrock_chat_completion("the prompt")
    # the whole prompt: the part that was not cached plus what was read from and written to the cache
    assert result == {
        "prompt_tokens": 165, "completion_tokens": 40, "total_tokens": 140, "input_tokens_uncached": 100,
        "cache_read_input_tokens": 60, "cache_write_input_tokens": 5, "stop_reason": "end_turn",
        "raw_usage": usage, "latency_ms": 5,
    }


def test_usage_without_the_optional_fields_has_only_the_core_keys(stub):
    stub.stubber.add_response(
        "converse", _answer([{"text": "ok"}], stop="stop_sequence",
                            usage={"inputTokens": 3, "outputTokens": 4, "totalTokens": 7}), _expected())
    with stub:
        _, result = llm_bedrock.bedrock_chat_completion("the prompt")
    assert result == {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7, "input_tokens_uncached": 3,
                      "stop_reason": "stop_sequence", "raw_usage": {"inputTokens": 3, "outputTokens": 4, "totalTokens": 7},
                      "latency_ms": 5}


def test_usage_feeds_split_llm_usage_into_the_llm_log_columns(stub):
    usage = {"inputTokens": 9, "outputTokens": 8, "totalTokens": 17, "cacheReadInputTokens": 2}
    stub.stubber.add_response("converse", _answer([{"text": "ok"}], usage=usage), _expected())
    with stub:
        _, result = llm_bedrock.bedrock_chat_completion("the prompt")
    prompt_tokens, completion_tokens, meta = llm.split_llm_usage(result)
    assert (prompt_tokens, completion_tokens) == (11, 8)
    assert meta == {"input_tokens_uncached": 9, "cache_read_input_tokens": 2, "stop_reason": "end_turn",
                    "raw_usage": usage, "latency_ms": 5}


# The complete usage, Bedrock's own latency and the request id are kept next to the normalised keys.

# the response of a real call (Dec 2026): extra usage fields the pipeline does not map are part of it
REAL_USAGE = {"cacheReadInputTokenCount": 0, "cacheReadInputTokens": 0, "cacheWriteInputTokenCount": 0,
              "cacheWriteInputTokens": 0, "inputTokens": 18, "outputTokens": 29, "serverToolUsage": {}, "totalTokens": 47}


def _plain_response(**over):
    response = {"output": {"message": {"content": [{"text": "ok"}]}}, "stopReason": "end_turn", "usage": dict(REAL_USAGE),
                "metrics": {"latencyMs": 803}, "ResponseMetadata": {"RequestId": "11111111-2222-3333-4444-555555555555"}}
    response.update(over)
    return response


def test_the_complete_usage_latency_and_request_id_are_kept(monkeypatch):
    _use_fake(monkeypatch, _FakeClient(_plain_response()))
    _, usage = llm_bedrock.bedrock_chat_completion("p")
    assert usage["raw_usage"] == REAL_USAGE                       # every field, also the ones we do not map
    assert usage["latency_ms"] == 803
    assert usage["request_id"] == "11111111-2222-3333-4444-555555555555"
    assert (usage["prompt_tokens"], usage["completion_tokens"]) == (18, 29)


def test_all_of_it_reaches_llm_logs_meta_data_and_is_json_serialisable(monkeypatch):
    import json
    _use_fake(monkeypatch, _FakeClient(_plain_response()))
    _, usage = llm_bedrock.bedrock_chat_completion("p")
    prompt_tokens, completion_tokens, meta = llm.split_llm_usage(usage)
    assert (prompt_tokens, completion_tokens) == (18, 29)
    assert meta["raw_usage"] == REAL_USAGE and meta["latency_ms"] == 803 and meta["request_id"].startswith("11111111")
    assert "prompt_tokens" not in meta and "total_tokens" not in meta
    assert json.loads(json.dumps(meta)) == meta                    # insert_llm_log stores it with json.dumps


def test_raw_usage_is_a_copy_and_keeps_a_field_aws_adds_later(monkeypatch):
    response = _plain_response(usage={**REAL_USAGE, "someFutureField": {"a": 1}})
    _use_fake(monkeypatch, _FakeClient(response))
    _, usage = llm_bedrock.bedrock_chat_completion("p")
    assert usage["raw_usage"]["someFutureField"] == {"a": 1}
    usage["raw_usage"]["inputTokens"] = -1
    assert response["usage"]["inputTokens"] == 18                  # the response object itself is not shared


@pytest.mark.parametrize("response_over,absent", [
    ({"metrics": {}}, "latency_ms"),
    ({"metrics": None}, "latency_ms"),
    ({"metrics": {"latencyMs": "803"}}, "latency_ms"),             # not a number
    ({"metrics": {"latencyMs": True}}, "latency_ms"),              # a bool is not a latency
    ({"ResponseMetadata": {}}, "request_id"),
    ({"ResponseMetadata": {"RequestId": ""}}, "request_id"),
    ({"ResponseMetadata": {"RequestId": 12345}}, "request_id"),
    ({"ResponseMetadata": {"RequestId": "<>!? "}}, "request_id"),  # nothing safe left
    ({"usage": {}}, "raw_usage"),
])
def test_a_field_that_is_missing_or_unusable_is_left_out(monkeypatch, response_over, absent):
    _use_fake(monkeypatch, _FakeClient(_plain_response(**response_over)))
    _, usage = llm_bedrock.bedrock_chat_completion("p")
    assert absent not in usage
    assert usage["prompt_tokens"] >= 0                             # and the call still works


def test_the_request_id_keeps_only_safe_characters_and_is_cut(monkeypatch):
    unsafe = "ab-12_3.4 <script>alert(1)</script>" + "x" * 300
    _use_fake(monkeypatch, _FakeClient(_plain_response(ResponseMetadata={"RequestId": unsafe})))
    _, usage = llm_bedrock.bedrock_chat_completion("p")
    assert len(usage["request_id"]) == 128
    assert usage["request_id"].startswith("ab-12_3.4scriptalert1script")
    assert all(c.isalnum() or c in "_.-" for c in usage["request_id"])


@pytest.mark.parametrize("usage,prompt_tokens", [
    # the shapes Bedrock really returned for the extraction prompts (Dec 2026, global.openai.gpt-6-luna): a long prompt is
    # cached by the model itself and `inputTokens` is only the uncached remainder
    ({"inputTokens": 2, "outputTokens": 405, "totalTokens": 3281, "cacheReadInputTokens": 0, "cacheWriteInputTokens": 2874}, 2876),
    ({"inputTokens": 2, "outputTokens": 297, "totalTokens": 3099, "cacheReadInputTokens": 2800, "cacheWriteInputTokens": 0}, 2802),
    ({"inputTokens": 573, "outputTokens": 53, "totalTokens": 626, "cacheReadInputTokens": 0, "cacheWriteInputTokens": 0}, 573),
])
def test_prompt_tokens_count_the_whole_prompt_when_the_model_caches_it(stub, usage, prompt_tokens):
    stub.stubber.add_response("converse", _answer([{"text": "ok"}], usage=usage), _expected())
    with stub:
        _, result = llm_bedrock.bedrock_chat_completion("the prompt")
    assert result["prompt_tokens"] == prompt_tokens
    # the DB's generated total_tokens (prompt + completion) then equals Bedrock's own total
    assert result["prompt_tokens"] + result["completion_tokens"] == usage["totalTokens"]


def test_a_missing_usage_block_gives_zero_tokens(monkeypatch):
    _use_fake(monkeypatch, _FakeClient({"output": {"message": {"content": [{"text": "ok"}]}}, "stopReason": "end_turn"}))
    _, usage = llm_bedrock.bedrock_chat_completion("p")
    assert usage["prompt_tokens"] == 0 and usage["completion_tokens"] == 0


# ------------------------------------------------------------------------------------------------ no usable answer

def test_an_answer_with_no_content_blocks_raises_and_names_the_stop_reason(stub):
    stub.stubber.add_response("converse", _answer([], stop="max_tokens"), _expected())
    with stub, pytest.raises(llm.LlmProviderError, match=r"did not include content \(stop reason: max_tokens\)") as caught:
        llm_bedrock.bedrock_chat_completion("the prompt")
    assert caught.value.status is None


def test_a_reasoning_model_that_used_the_whole_budget_thinking_raises(stub):
    content = [{"reasoningContent": {"reasoningText": {"text": "thinking " + SECRET}}}]
    stub.stubber.add_response("converse", _answer(content, stop="max_tokens"), _expected())
    with stub, pytest.raises(llm.LlmProviderError, match="stop reason: max_tokens") as caught:
        llm_bedrock.bedrock_chat_completion("the prompt")
    assert SECRET not in str(caught.value)


def test_an_answer_without_text_still_carries_the_usage_it_was_billed_for(stub):
    content = [{"reasoningContent": {"reasoningText": {"text": "thinking " + SECRET}}}]
    usage = {"inputTokens": 40, "outputTokens": 2048, "totalTokens": 2088}
    stub.stubber.add_response("converse", _answer(content, stop="max_tokens", usage=usage), _expected())
    with stub, pytest.raises(llm.LlmProviderError) as caught:
        llm_bedrock.bedrock_chat_completion("the prompt")
    carried = caught.value.usage
    assert (carried["prompt_tokens"], carried["completion_tokens"]) == (40, 2048)
    assert carried["stop_reason"] == "max_tokens" and carried["raw_usage"] == usage
    assert SECRET not in str(caught.value) and SECRET not in repr(carried)      # token counts and extras only
    assert llm.split_llm_usage(carried)[:2] == (40, 2048)


def test_a_failure_that_carries_no_usage_has_none(monkeypatch):
    from botocore.exceptions import ClientError
    refusal = ClientError({"Error": {"Code": "ThrottlingException"}, "ResponseMetadata": {"HTTPStatusCode": 429}}, "Converse")
    _use_fake(monkeypatch, _FakeClient(error=refusal))
    with pytest.raises(llm.LlmProviderError) as caught:
        llm_bedrock.bedrock_chat_completion("p")
    assert caught.value.usage is None


def test_a_whitespace_only_answer_raises(stub):
    stub.stubber.add_response("converse", _answer([{"text": "  \n "}]), _expected())
    with stub, pytest.raises(llm.LlmProviderError, match="did not include content"):
        llm_bedrock.bedrock_chat_completion("the prompt")


def test_an_empty_answer_raises_even_when_the_stop_reason_is_missing(monkeypatch):
    _use_fake(monkeypatch, _FakeClient({"output": {"message": {"content": []}}, "usage": {}}))
    with pytest.raises(llm.LlmProviderError, match=r"did not include content \(stop reason: None\)"):
        llm_bedrock.bedrock_chat_completion("p")


@pytest.mark.parametrize("response", [
    {"data": SECRET},
    {"output": {"message": SECRET}},
    {"output": SECRET},
])
def test_a_malformed_answer_raises_without_echoing_its_content(monkeypatch, response):
    _use_fake(monkeypatch, _FakeClient(response))
    with pytest.raises(llm.LlmProviderError, match="Unexpected Bedrock response shape") as caught:
        llm_bedrock.bedrock_chat_completion("p")
    assert SECRET not in str(caught.value)
    assert caught.value.status is None


def test_content_that_is_a_plain_string_has_no_text_block_and_is_not_echoed(monkeypatch):
    _use_fake(monkeypatch, _FakeClient({"output": {"message": {"content": SECRET}}}))
    with pytest.raises(llm.LlmProviderError, match="did not include content") as caught:
        llm_bedrock.bedrock_chat_completion("p")
    assert SECRET not in str(caught.value)


def test_the_shape_error_names_only_the_top_level_keys(monkeypatch):
    _use_fake(monkeypatch, _FakeClient({"data": SECRET}))
    with pytest.raises(llm.LlmProviderError) as caught:
        llm_bedrock.bedrock_chat_completion("p")
    assert "data" in str(caught.value) and SECRET not in str(caught.value)


# ------------------------------------------------------------------------------------------------ errors

@pytest.mark.parametrize("code,status", [
    ("ThrottlingException", 429),
    ("ModelTimeoutException", 408),
    ("ServiceUnavailableException", 503),
    ("ValidationException", 400),
    ("AccessDeniedException", 403),
])
def test_a_bedrock_error_becomes_a_provider_error_with_its_http_status(stub, code, status):
    stub.stubber.add_client_error(
        "converse", service_error_code=code, service_message=f"echo of {SECRET}", http_status_code=status,
    )
    with stub, pytest.raises(llm.LlmProviderError) as caught:
        llm_bedrock.bedrock_chat_completion("the prompt")
    assert caught.value.status == status
    assert str(caught.value) == f"Bedrock request failed with HTTP {status} ({code})"
    assert isinstance(caught.value, RuntimeError)


def test_the_error_message_keeps_the_prefix_that_the_status_regex_reads(stub):
    stub.stubber.add_client_error("converse", service_error_code="ThrottlingException", http_status_code=429)
    with stub, pytest.raises(llm.LlmProviderError) as caught:
        llm_bedrock.bedrock_chat_completion("the prompt")
    assert ops_regex_status(str(caught.value)) == 429


def ops_regex_status(message):
    import app.database.feedback_extraction_operations as ops
    match = ops._HTTP_STATUS_RE.match(message)
    return int(match.group(1)) if match else None


def test_an_error_code_is_cleaned_before_it_goes_into_the_message(stub):
    stub.stubber.add_client_error(
        "converse", service_error_code="Weird Code/<b>" + "x" * 200, http_status_code=400,
    )
    with stub, pytest.raises(llm.LlmProviderError) as caught:
        llm_bedrock.bedrock_chat_completion("the prompt")
    message = str(caught.value)
    assert message.startswith("Bedrock request failed with HTTP 400 (WeirdCodeb")
    assert " " not in message.split("(")[1] and "/" not in message and "<" not in message
    assert len(message) < 120


def test_a_client_error_without_a_response_status_has_no_status(monkeypatch):
    error = ClientError({"Error": {"Code": "SomethingOdd", "Message": SECRET}}, "Converse")
    _use_fake(monkeypatch, _FakeClient(error=error))
    with pytest.raises(llm.LlmProviderError) as caught:
        llm_bedrock.bedrock_chat_completion("p")
    assert caught.value.status is None
    assert str(caught.value) == "Bedrock request failed (SomethingOdd)"


def test_a_client_error_without_a_code_has_no_parenthesis(monkeypatch):
    error = ClientError({"Error": {}, "ResponseMetadata": {"HTTPStatusCode": 500}}, "Converse")
    _use_fake(monkeypatch, _FakeClient(error=error))
    with pytest.raises(llm.LlmProviderError) as caught:
        llm_bedrock.bedrock_chat_completion("p")
    assert str(caught.value) == "Bedrock request failed with HTTP 500" and caught.value.status == 500


def test_a_read_timeout_has_no_status_and_names_only_its_class(monkeypatch):
    error = ReadTimeoutError(endpoint_url="https://bedrock-runtime.example.invalid/model/" + SECRET)
    _use_fake(monkeypatch, _FakeClient(error=error))
    with pytest.raises(llm.LlmProviderError) as caught:
        llm_bedrock.bedrock_chat_completion("p")
    assert caught.value.status is None
    assert str(caught.value) == "Failed to connect to Bedrock: ReadTimeoutError"
    assert SECRET not in str(caught.value)


def test_missing_credentials_are_a_deterministic_401_not_a_connection_failure(monkeypatch):
    _use_fake(monkeypatch, _FakeClient(error=NoCredentialsError()))
    with pytest.raises(llm.LlmProviderError) as caught:
        llm_bedrock.bedrock_chat_completion("p")
    assert caught.value.status == 401
    assert str(caught.value) == "Bedrock request not sent (NoCredentialsError)"


def test_an_unexpected_exception_is_wrapped_without_its_text(monkeypatch):
    _use_fake(monkeypatch, _FakeClient(error=ValueError(f"bad value {SECRET}")))
    with pytest.raises(llm.LlmProviderError) as caught:
        llm_bedrock.bedrock_chat_completion("p")
    assert str(caught.value) == "Failed to connect to Bedrock: ValueError"


# ------------------------------------------------------------------------------------------------ nothing of the text leaks

def _chain_text(exc):
    return "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))


def test_the_providers_error_message_and_the_prompt_are_never_logged_or_raised(stub, caplog):
    stub.stubber.add_client_error(
        "converse", service_error_code="ValidationException", service_message=f"input was: {SECRET}",
        http_status_code=400,
    )
    with caplog.at_level(logging.DEBUG):
        with stub, pytest.raises(llm.LlmProviderError) as caught:
            llm_bedrock.bedrock_chat_completion(f"prompt with {SECRET}", model="m1", max_tokens=5, timeout=3)
    error = caught.value
    assert SECRET not in str(error)
    assert SECRET not in caplog.text
    assert error.__cause__ is None and error.__suppress_context__ is True
    assert SECRET not in _chain_text(error)
    # what is logged: the model, the size and the status
    assert "model=m1" in caplog.text and "status=400" in caplog.text


def test_a_successful_call_does_not_log_the_prompt_or_the_answer(stub, caplog):
    stub.stubber.add_response("converse", _answer([{"text": "answer " + SECRET}]), _expected(prompt="prompt " + SECRET))
    with caplog.at_level(logging.DEBUG):
        with stub:
            text, _ = llm_bedrock.bedrock_chat_completion("prompt " + SECRET)
    assert SECRET in text
    assert SECRET not in caplog.text
    assert "prompt_chars=" in caplog.text


def test_a_connection_failure_does_not_log_the_text(monkeypatch, caplog):
    error = ReadTimeoutError(endpoint_url="https://bedrock-runtime.example.invalid/" + SECRET)
    _use_fake(monkeypatch, _FakeClient(error=error))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(llm.LlmProviderError):
            llm_bedrock.bedrock_chat_completion(f"prompt {SECRET}", model="m2")
    assert SECRET not in caplog.text
    assert "ReadTimeoutError" in caplog.text and "model=m2" in caplog.text


def test_with_payload_logging_on_the_prompt_and_the_error_message_reach_the_log_but_not_the_exception(
        stub, monkeypatch, caplog):
    monkeypatch.setattr(settings, "LLM_LOG_PAYLOADS", True)
    stub.stubber.add_client_error(
        "converse", service_error_code="ValidationException", service_message=f"input was: {SECRET}",
        http_status_code=400,
    )
    with caplog.at_level(logging.DEBUG):
        with stub, pytest.raises(llm.LlmProviderError) as caught:
            llm_bedrock.bedrock_chat_completion(f"prompt with {SECRET}", model="m1")
    assert SECRET in caplog.text
    assert SECRET not in str(caught.value)
    assert SECRET not in _chain_text(caught.value)


def test_with_payload_logging_on_a_successful_call_logs_the_prompt(stub, monkeypatch, caplog):
    monkeypatch.setattr(settings, "LLM_LOG_PAYLOADS", True)
    stub.stubber.add_response("converse", _answer([{"text": "ok"}]), _expected(prompt=f"prompt {SECRET}"))
    with caplog.at_level(logging.DEBUG):
        with stub:
            llm_bedrock.bedrock_chat_completion(f"prompt {SECRET}")
    assert SECRET in caplog.text


# ------------------------------------------------------------------------------------------------ through the dispatcher

def test_the_dispatcher_reaches_the_real_backend_when_the_provider_is_bedrock(stub):
    stub.stubber.add_response(
        "converse", _answer([{"text": "via dispatcher"}]), _expected(model="us.openai.gpt-6-luna", max_tokens=9),
    )
    with stub:
        text, usage = llm.llm_chat_completion("the prompt", model="us.openai.gpt-6-luna", max_tokens=9, timeout=4)
    assert text == "via dispatcher" and usage["prompt_tokens"] == 11
    assert stub.timeouts == [4]


# ------------------------------------------------------------------------------------------------ the client

class _FakeSession:
    created = 0
    clients = []

    def __init__(self):
        type(self).created += 1

    def client(self, service, **kwargs):
        client = object()
        type(self).clients.append({"service": service, "kwargs": kwargs, "client": client})
        return client


@pytest.fixture
def fake_session(monkeypatch):
    _FakeSession.created = 0
    _FakeSession.clients = []
    monkeypatch.setattr(llm_bedrock.boto3.session, "Session", _FakeSession)
    return _FakeSession


def test_one_client_is_made_per_timeout_value(fake_session):
    first = llm_bedrock._client(30)
    again = llm_bedrock._client(30)
    other = llm_bedrock._client(60)
    assert first is again
    assert other is not first
    assert len(fake_session.clients) == 2
    assert [c["kwargs"]["config"].read_timeout for c in fake_session.clients] == [30, 60]


@pytest.mark.parametrize("timeout,bucket", [(60, 60), (59, 55), (57, 55), (30, 30), (29, 25), (5, 5), (4, 4), (1, 1)])
def test_the_timeout_is_rounded_down_to_a_five_second_bucket_never_up(fake_session, timeout, bucket):
    """The call must still end inside the activity budget, so a bucket is never longer than the timeout asked for."""
    llm_bedrock._client(timeout)
    assert fake_session.clients[0]["kwargs"]["config"].read_timeout == bucket
    assert bucket <= timeout


def test_timeouts_in_one_bucket_share_a_client(fake_session):
    clients = [llm_bedrock._client(timeout) for timeout in range(25, 30)]
    assert all(client is clients[0] for client in clients)
    assert len(fake_session.clients) == 1


def test_the_client_is_a_bedrock_runtime_client_in_the_configured_region(fake_session, monkeypatch):
    monkeypatch.setattr(settings, "BEDROCK_REGION", "  eu-west-1 ")
    llm_bedrock._client(30)
    made = fake_session.clients[0]
    assert made["service"] == "bedrock-runtime"
    assert made["kwargs"]["region_name"] == "eu-west-1"


@pytest.mark.parametrize("key_id,secret", [("", ""), ("test-id", ""), ("", "test-secret"), ("  ", "  ")])
def test_without_the_bedrock_key_pair_the_call_is_refused_before_any_client_exists(monkeypatch, key_id, secret):
    """No fallback to boto3's default credential chain, which would read the S3 AWS_* variables of the environment."""
    monkeypatch.setattr(settings, "BEDROCK_ACCESS_KEY_ID", key_id)
    monkeypatch.setattr(settings, "BEDROCK_SECRET_ACCESS_KEY", secret)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "s3-key-id-from-the-environment")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "s3-secret-from-the-environment")

    def no_client(timeout):
        raise AssertionError("a client must not be created without the Bedrock key pair")

    monkeypatch.setattr(llm_bedrock, "_client", no_client)
    with pytest.raises(llm.LlmProviderError) as caught:
        llm_bedrock.bedrock_chat_completion("p")
    assert caught.value.status == 401
    assert str(caught.value) == (
        "Bedrock request not sent (BEDROCK_ACCESS_KEY_ID / BEDROCK_SECRET_ACCESS_KEY not set)")


def test_the_bedrock_keys_win_over_the_aws_variables_of_the_process_environment(monkeypatch):
    """A real boto3 client (nothing is sent): the credentials it signs with are the BEDROCK_* ones."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "s3-key-id-from-the-environment")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "s3-secret-from-the-environment")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "s3-token-from-the-environment")
    client = llm_bedrock._client(30)
    credentials = client._request_signer._credentials
    assert credentials.access_key == "test-id"
    assert credentials.secret_key == "test-secret"
    assert credentials.token is None


def test_an_explicit_key_pair_is_passed_and_trimmed(fake_session, monkeypatch):
    monkeypatch.setattr(settings, "BEDROCK_ACCESS_KEY_ID", " the-id ")
    monkeypatch.setattr(settings, "BEDROCK_SECRET_ACCESS_KEY", " the-secret ")
    llm_bedrock._client(30)
    kwargs = fake_session.clients[0]["kwargs"]
    assert kwargs["aws_access_key_id"] == "the-id"
    assert kwargs["aws_secret_access_key"] == "the-secret"
    assert "aws_session_token" not in kwargs


def test_a_session_token_is_passed_only_when_set(fake_session, monkeypatch):
    monkeypatch.setattr(settings, "BEDROCK_ACCESS_KEY_ID", "the-id")
    monkeypatch.setattr(settings, "BEDROCK_SECRET_ACCESS_KEY", "the-secret")
    monkeypatch.setattr(settings, "BEDROCK_SESSION_TOKEN", " the-token ")
    llm_bedrock._client(30)
    assert fake_session.clients[0]["kwargs"]["aws_session_token"] == "the-token"


def test_the_s3_storage_credentials_are_never_used_for_bedrock(fake_session, monkeypatch):
    monkeypatch.setattr(settings, "AWS_ACCESS_KEY_ID", "s3-key-id")
    monkeypatch.setattr(settings, "AWS_SECRET_ACCESS_KEY", "s3-secret")
    monkeypatch.setattr(settings, "AWS_SESSION_TOKEN", "s3-token")
    monkeypatch.setattr(settings, "AWS_DEFAULT_REGION", "ap-south-1")
    llm_bedrock._client(30)
    kwargs = fake_session.clients[0]["kwargs"]
    assert kwargs["aws_access_key_id"] == "test-id" and kwargs["aws_secret_access_key"] == "test-secret"
    assert "aws_session_token" not in kwargs
    assert kwargs["region_name"] == "us-east-1"


def test_botocore_retries_are_off(fake_session):
    llm_bedrock._client(30)
    config = fake_session.clients[0]["kwargs"]["config"]
    assert config.retries["max_attempts"] == 0


@pytest.mark.parametrize("timeout,connect", [(60, 10), (10, 10), (5, 5), (1, 1), (300, 10)])
def test_the_connect_timeout_is_capped_at_ten_seconds(fake_session, timeout, connect):
    llm_bedrock._client(timeout)
    config = fake_session.clients[0]["kwargs"]["config"]
    assert config.read_timeout == timeout
    assert config.connect_timeout == connect


def test_a_session_is_created_for_each_new_client_not_the_shared_default_one(fake_session):
    llm_bedrock._client(30)
    llm_bedrock._client(60)
    assert fake_session.created == 2


@pytest.mark.parametrize("error,status", [
    (NoCredentialsError(), 401),
    (PartialCredentialsError(provider="explicit", cred_var="aws_secret_access_key"), 401),
    (ParamValidationError(report=f"Invalid value for maxTokens {SECRET}"), 400),
    (InvalidRegionError(region_name="not a region " + SECRET), 400),
])
def test_an_error_raised_before_any_request_is_sent_gets_a_deterministic_status(monkeypatch, caplog, error, status):
    """botocore refuses on this side (bad parameter, bad region, no or half a credential): retrying can never help."""
    _use_fake(monkeypatch, _FakeClient(error=error))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(llm.LlmProviderError) as caught:
            llm_bedrock.bedrock_chat_completion("p")
    assert caught.value.status == status
    assert str(caught.value) == f"Bedrock request not sent ({type(error).__name__})"
    assert SECRET not in str(caught.value) and SECRET not in caplog.text


def test_a_request_not_sent_is_not_retried_by_the_extraction_classifier(monkeypatch):
    """End to end through the pipeline's own rule: 4xx other than 408/409/425/429 is non-retryable."""
    from app.database.feedback_extraction_operations import sanitize_llm_error
    from app.temporal.feedback_extraction_activity import classify_failure

    _use_fake(monkeypatch, _FakeClient(error=NoCredentialsError()))
    with pytest.raises(llm.LlmProviderError) as caught:
        llm_bedrock.bedrock_chat_completion("p")
    failure = sanitize_llm_error(caught.value)
    assert str(failure) == "LLM call failed (RuntimeError, HTTP 401)"
    assert classify_failure(failure, attempt=1) is not None


# ------------------------------------------------------------------------------------------------ models without temperature

class _SeqClient:
    """Answers each call with the next outcome of the list: an exception is raised, anything else is returned."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _temperature_refusal(message="This model doesn't support the temperature field. Remove temperature and try again."):
    return ClientError(
        {"Error": {"Code": "ValidationException", "Message": message}, "ResponseMetadata": {"HTTPStatusCode": 400}},
        "Converse",
    )


def test_a_model_that_refuses_temperature_gets_the_request_again_without_it(monkeypatch):
    fake = _use_fake(monkeypatch, _SeqClient(_temperature_refusal(), _answer([{"text": "ok"}])))
    text, usage = llm_bedrock.bedrock_chat_completion("p", model="global.no.temperature")
    assert text == "ok" and usage["prompt_tokens"] > 0
    assert "temperature" in fake.calls[0]["inferenceConfig"]
    assert fake.calls[1]["inferenceConfig"] == {"maxTokens": 2048}
    assert llm_bedrock._no_temperature_models == {"global.no.temperature"}


def test_once_a_model_refused_temperature_later_calls_leave_it_out_from_the_start(monkeypatch):
    fake = _use_fake(monkeypatch, _SeqClient(_temperature_refusal(), _answer([{"text": "a"}]), _answer([{"text": "b"}])))
    llm_bedrock.bedrock_chat_completion("p", model="m1")
    assert llm_bedrock.bedrock_chat_completion("p", model="m1")[0] == "b"
    assert len(fake.calls) == 3
    assert "temperature" not in fake.calls[2]["inferenceConfig"]


def test_another_model_still_gets_its_temperature(monkeypatch):
    fake = _use_fake(monkeypatch, _SeqClient(_temperature_refusal(), _answer([{"text": "a"}]), _answer([{"text": "b"}])))
    llm_bedrock.bedrock_chat_completion("p", model="m1")
    llm_bedrock.bedrock_chat_completion("p", model="m2")
    assert fake.calls[2]["modelId"] == "m2" and fake.calls[2]["inferenceConfig"]["temperature"] == 0.0


@pytest.mark.parametrize("error", [
    ClientError({"Error": {"Code": "ValidationException", "Message": "The model id is not valid"},
                 "ResponseMetadata": {"HTTPStatusCode": 400}}, "Converse"),
    ClientError({"Error": {"Code": "ThrottlingException", "Message": "temperature is a word in this message too"},
                 "ResponseMetadata": {"HTTPStatusCode": 429}}, "Converse"),
])
def test_other_refusals_are_not_adapted_and_fail_as_before(monkeypatch, error):
    fake = _use_fake(monkeypatch, _SeqClient(error))
    with pytest.raises(llm.LlmProviderError):
        llm_bedrock.bedrock_chat_completion("p", model="m1")
    assert len(fake.calls) == 1 and llm_bedrock._no_temperature_models == set()


def test_a_failure_of_the_second_request_is_reported_normally_and_without_the_providers_text(monkeypatch, caplog):
    second = ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": SECRET}, "ResponseMetadata": {"HTTPStatusCode": 429}},
        "Converse")
    fake = _use_fake(monkeypatch, _SeqClient(_temperature_refusal(), second))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(llm.LlmProviderError) as caught:
            llm_bedrock.bedrock_chat_completion("p", model="m1")
    assert caught.value.status == 429 and str(caught.value) == "Bedrock request failed with HTTP 429 (ThrottlingException)"
    assert SECRET not in str(caught.value) and SECRET not in caplog.text
    assert len(fake.calls) == 2


def test_a_second_temperature_refusal_is_a_plain_400(monkeypatch):
    """The adaptation happens once: a model that still complains after the field is gone fails like any 400."""
    fake = _use_fake(monkeypatch, _SeqClient(_temperature_refusal(), _temperature_refusal()))
    with pytest.raises(llm.LlmProviderError) as caught:
        llm_bedrock.bedrock_chat_completion("p", model="m1")
    assert caught.value.status == 400 and len(fake.calls) == 2


def test_the_refusal_message_is_never_logged_or_raised(monkeypatch, caplog):
    message = "This model doesn't support the temperature field. " + SECRET
    _use_fake(monkeypatch, _SeqClient(_temperature_refusal(message), _answer([{"text": "ok"}])))
    with caplog.at_level(logging.DEBUG):
        llm_bedrock.bedrock_chat_completion("p", model="m1")
    assert SECRET not in caplog.text



def test_concurrent_first_calls_that_both_sent_temperature_both_retry_without_it(monkeypatch):
    """
    The extraction activity runs several calls at once. Two first calls of a model both send `temperature` before either
    refusal arrives; the first refusal adds the model to the shared set, and the second call must still retry (it did
    send the field) instead of judging its own refusal by the set that has changed since.
    """
    import threading

    both_sent = threading.Barrier(2)
    state = {"refused": 0}
    state_lock = threading.Lock()
    set_updated = threading.Event()

    class _Racing:
        def __init__(self):
            self.calls = []

        def converse(self, **kwargs):
            self.calls.append(kwargs)
            if "temperature" not in kwargs["inferenceConfig"]:
                return _answer([{"text": "ok"}])
            both_sent.wait(timeout=10)
            with state_lock:
                state["refused"] += 1
                second = state["refused"] == 2
            if second:
                # the second refusal arrives after the first call has already updated the shared set
                set_updated.wait(timeout=10)
            raise _temperature_refusal()

    fake = _use_fake(monkeypatch, _Racing())
    results = [None, None]

    def run(index):
        try:
            results[index] = llm_bedrock.bedrock_chat_completion("p", model="global.no.temperature")[0]
        except Exception as error:  # noqa: BLE001
            results[index] = error

    class _SignallingSet(set):
        def add(self, value):
            super().add(value)
            set_updated.set()

    monkeypatch.setattr(llm_bedrock, "_no_temperature_models", _SignallingSet())
    threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert results == ["ok", "ok"]
    sent = ["temperature" in call["inferenceConfig"] for call in fake.calls]
    assert sent.count(True) == 2 and sent.count(False) == 2


# ------------------------------------------------------------------------------------------------ botocore wire logging

@pytest.fixture
def _restore_botocore_logger():
    botocore_logger = logging.getLogger("botocore")
    before = botocore_logger.level
    yield
    botocore_logger.setLevel(before)


def _wire_client(answer_text):
    """A real boto3 client whose HTTP send is replaced by a canned 200 answer: botocore runs its whole pipeline (and
    logs as it does in production), but nothing leaves the process."""
    import io
    import json

    from botocore.awsrequest import AWSResponse

    body = json.dumps(_answer([{"text": answer_text}])).encode()

    class _Raw:
        def __init__(self):
            self._buffer = io.BytesIO(body)

        def stream(self, *args, **kwargs):
            yield body

        def read(self, *args):
            return self._buffer.read(*args)

    client = _real_client()
    client.meta.events.register(
        "before-send.bedrock-runtime.Converse",
        lambda request, **kwargs: AWSResponse(request.url, 200, {"content-type": "application/json"}, _Raw()),
    )
    return client


def test_at_debug_botocore_logs_the_prompt_and_the_answer_unless_quieted(monkeypatch, caplog, _restore_botocore_logger):
    """Reproduction of the leak: with the root logger at DEBUG botocore's own loggers carry the request and the response."""
    from app.logging_config import quiet_wire_loggers

    client = _wire_client("the-answer-" + SECRET)
    monkeypatch.setattr(llm_bedrock, "_client", lambda timeout: client)
    logging.getLogger("botocore").setLevel(logging.NOTSET)  # as configure_logging leaves it before this change
    with caplog.at_level(logging.DEBUG):
        llm_bedrock.bedrock_chat_completion("the-prompt-" + SECRET)
    assert caplog.text.count(SECRET) >= 2  # request body (botocore.endpoint) and response body (botocore.parsers)
    caplog.clear()

    quiet_wire_loggers(False)
    with caplog.at_level(logging.DEBUG):
        text, _ = llm_bedrock.bedrock_chat_completion("the-prompt-" + SECRET)
    assert text.endswith(SECRET)  # the call itself is unaffected
    assert SECRET not in caplog.text
    assert "prompt_chars=" in caplog.text  # the application's own DEBUG records stay


def test_botocore_wire_records_stay_visible_when_payload_logging_is_opted_in(monkeypatch, caplog, _restore_botocore_logger):
    from app.logging_config import quiet_wire_loggers

    client = _wire_client("the-answer-" + SECRET)
    monkeypatch.setattr(llm_bedrock, "_client", lambda timeout: client)
    quiet_wire_loggers(True)
    with caplog.at_level(logging.DEBUG):
        llm_bedrock.bedrock_chat_completion("the-prompt-" + SECRET)
    assert SECRET in caplog.text


@pytest.mark.parametrize("payloads, expected", [(False, logging.WARNING), (True, logging.DEBUG)])
def test_configure_logging_applies_the_botocore_rule(monkeypatch, tmp_path, _restore_botocore_logger, payloads, expected):
    from app import logging_config

    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    monkeypatch.setattr(settings, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "LOG_LEVEL", "DEBUG")
    monkeypatch.setattr(settings, "LLM_LOG_PAYLOADS", payloads)
    try:
        logging_config.configure_logging("test")
        assert logging.getLogger("botocore.endpoint").getEffectiveLevel() == expected
        assert logging.getLogger("botocore.parsers").getEffectiveLevel() == expected
        assert logging.getLogger("analytics_service.services.llm_bedrock").getEffectiveLevel() == logging.DEBUG
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
        for handler in saved_handlers:
            root.addHandler(handler)
        root.setLevel(saved_level)


# ------------------------------------------------------------------------------------------------ what counts as the refusal

@pytest.mark.parametrize("message", [
    "temperature must be between 0.0 and 1.0",                  # an out-of-range value, not a model without the field
    "Invalid value for temperature: 1.7",
])
def test_a_message_that_only_mentions_temperature_is_not_the_refusal(monkeypatch, message):
    fake = _use_fake(monkeypatch, _SeqClient(_temperature_refusal(message), _answer([{"text": "ok"}])))
    with pytest.raises(llm.LlmProviderError, match="HTTP 400"):
        llm_bedrock.bedrock_chat_completion("p", model="global.some.model")
    assert len(fake.calls) == 1                                  # no resend
    assert "global.some.model" not in llm_bedrock._no_temperature_models   # and the model is not remembered


@pytest.mark.parametrize("message", [
    "This model doesn't support the temperature field. Remove temperature and try again.",
    "The model does not support temperature",
    "temperature is not supported for this model",
])
def test_the_wordings_of_the_real_refusal_are_all_recognised(monkeypatch, message):
    fake = _use_fake(monkeypatch, _SeqClient(_temperature_refusal(message), _answer([{"text": "ok"}])))
    assert llm_bedrock.bedrock_chat_completion("p", model="global.no.temperature")[0] == "ok"
    assert len(fake.calls) == 2


def test_the_request_id_goes_through_the_shared_filter(monkeypatch):
    _use_fake(monkeypatch, _FakeClient(_plain_response(ResponseMetadata={"RequestId": "req-1\n<bad>"})))
    assert llm_bedrock.bedrock_chat_completion("p")[1]["request_id"] == "req-1bad"
