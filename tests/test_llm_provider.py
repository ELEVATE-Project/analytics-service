"""
The LLM provider seam (app/services/llm.py): default_model(), the llm_chat_completion dispatcher that sends every call
to the provider chosen at startup by LLM_PROVIDER, the startup validation of the LLM / Bedrock settings
(app/config.py), and how a provider error (LlmProviderError) flows into the extraction error sanitiser and the
Temporal retry classification. No network, no real LLM call: the backends are replaced by recorders. SYNTHETIC data only.
"""
import pytest

import app.database.feedback_extraction_operations as ops
import app.services.llm as llm
import app.services.llm_bedrock as llm_bedrock
from app.config import Settings, settings
from app.temporal.feedback_extraction_activity import classify_failure


def _kwargs(**overrides):
    # The process configs are pinned: Settings() also reads the developer's .env, whose steps name OpenRouter models.
    base = dict(AUTH_TOKEN="test-token", PROCESS_CONFIG_STORY="[]", PROCESS_CONFIG_DISCUSSION="[]")
    base.update(overrides)
    return base


# ------------------------------------------------------------------------------------------------ default_model()

def test_default_model_prefers_llm_model(monkeypatch):
    monkeypatch.setattr(settings, "LLM_MODEL", "global.some.model")
    monkeypatch.setattr(settings, "OPENROUTER_MODEL", "vendor/or-model")
    assert llm.default_model() == "global.some.model"


def test_default_model_falls_back_to_openrouter_model_when_llm_model_is_empty(monkeypatch):
    monkeypatch.setattr(settings, "LLM_MODEL", "")
    monkeypatch.setattr(settings, "OPENROUTER_MODEL", "vendor/or-model")
    assert llm.default_model() == "vendor/or-model"


@pytest.mark.parametrize("blank", [" ", "   ", "\t", " \n "])
def test_default_model_treats_a_whitespace_only_llm_model_as_empty(monkeypatch, blank):
    monkeypatch.setattr(settings, "LLM_MODEL", blank)
    monkeypatch.setattr(settings, "OPENROUTER_MODEL", "vendor/or-model")
    assert llm.default_model() == "vendor/or-model"


def test_default_model_strips_the_configured_value(monkeypatch):
    monkeypatch.setattr(settings, "LLM_MODEL", "  global.some.model  ")
    assert llm.default_model() == "global.some.model"


def test_default_model_is_read_at_call_time(monkeypatch):
    monkeypatch.setattr(settings, "LLM_MODEL", "")
    monkeypatch.setattr(settings, "OPENROUTER_MODEL", "first")
    assert llm.default_model() == "first"
    monkeypatch.setattr(settings, "OPENROUTER_MODEL", "second")
    assert llm.default_model() == "second"


# ------------------------------------------------------------------------------------------------ the dispatcher

class _Recorder:
    """Same call shape as the backends: (prompt, model=, max_tokens=, timeout=) -> (text, usage)."""

    def __init__(self, text="answer", usage=None):
        self.calls = []
        self.text = text
        self.usage = usage if usage is not None else {"prompt_tokens": 1, "completion_tokens": 2}

    def __call__(self, prompt, model=None, max_tokens=None, timeout=None):
        self.calls.append({"prompt": prompt, "model": model, "max_tokens": max_tokens, "timeout": timeout})
        return self.text, self.usage


def test_dispatcher_routes_to_openrouter_and_passes_the_arguments_unchanged(monkeypatch):
    openrouter, bedrock = _Recorder("from openrouter"), _Recorder("from bedrock")
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openrouter")
    monkeypatch.setattr(llm, "openrouter_chat_completion", openrouter)
    monkeypatch.setattr(llm_bedrock, "bedrock_chat_completion", bedrock)

    result = llm.llm_chat_completion("the prompt", model="vendor/m", max_tokens=123, timeout=45)

    assert result == ("from openrouter", {"prompt_tokens": 1, "completion_tokens": 2})
    assert openrouter.calls == [{"prompt": "the prompt", "model": "vendor/m", "max_tokens": 123, "timeout": 45}]
    assert bedrock.calls == []


def test_dispatcher_routes_to_bedrock_and_passes_the_arguments_unchanged(monkeypatch):
    openrouter, bedrock = _Recorder("from openrouter"), _Recorder("from bedrock")
    monkeypatch.setattr(settings, "LLM_PROVIDER", "bedrock")
    monkeypatch.setattr(llm, "openrouter_chat_completion", openrouter)
    monkeypatch.setattr(llm_bedrock, "bedrock_chat_completion", bedrock)

    result = llm.llm_chat_completion("the prompt", model="global.some.model", max_tokens=321, timeout=54)

    assert result[0] == "from bedrock"
    assert bedrock.calls == [{"prompt": "the prompt", "model": "global.some.model", "max_tokens": 321, "timeout": 54}]
    assert openrouter.calls == []


def test_dispatcher_passes_none_through_so_the_backend_applies_its_own_defaults(monkeypatch):
    openrouter = _Recorder()
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openrouter")
    monkeypatch.setattr(llm, "openrouter_chat_completion", openrouter)
    llm.llm_chat_completion("p")
    assert openrouter.calls == [{"prompt": "p", "model": None, "max_tokens": None, "timeout": None}]


def test_dispatcher_accepts_the_prompt_as_a_keyword(monkeypatch):
    # thematic_activity calls it as llm_chat_completion(prompt=..., model=..., ...)
    openrouter = _Recorder()
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openrouter")
    monkeypatch.setattr(llm, "openrouter_chat_completion", openrouter)
    llm.llm_chat_completion(prompt="kw prompt", model="m", max_tokens=1, timeout=2)
    assert openrouter.calls[0]["prompt"] == "kw prompt"


def test_dispatcher_looks_the_backend_up_at_call_time(monkeypatch):
    # tests (and the activities' tests) patch app.services.llm.openrouter_chat_completion AFTER the module is imported
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openrouter")
    first, second = _Recorder("one"), _Recorder("two")
    monkeypatch.setattr(llm, "openrouter_chat_completion", first)
    assert llm.llm_chat_completion("p")[0] == "one"
    monkeypatch.setattr(llm, "openrouter_chat_completion", second)
    assert llm.llm_chat_completion("p")[0] == "two"


def test_dispatcher_returns_what_the_backend_returns_untouched(monkeypatch):
    usage = {"prompt_tokens": 7, "completion_tokens": 8, "cost": 0.5, "extra": {"a": 1}}
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openrouter")
    monkeypatch.setattr(llm, "openrouter_chat_completion", _Recorder("text", usage))
    text, returned_usage = llm.llm_chat_completion("p")
    assert text == "text" and returned_usage is usage


def test_dispatcher_rejects_an_unknown_provider(monkeypatch):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "carrier-pigeon")
    with pytest.raises(ValueError, match="Unknown LLM_PROVIDER 'carrier-pigeon'"):
        llm.llm_chat_completion("p")


def test_a_backend_error_reaches_the_caller_unchanged(monkeypatch):
    def boom(prompt, model=None, max_tokens=None, timeout=None):
        raise llm.LlmProviderError("Bedrock request failed with HTTP 429 (ThrottlingException)", 429)

    monkeypatch.setattr(settings, "LLM_PROVIDER", "bedrock")
    monkeypatch.setattr(llm_bedrock, "bedrock_chat_completion", boom)
    with pytest.raises(llm.LlmProviderError) as caught:
        llm.llm_chat_completion("p")
    assert caught.value.status == 429 and isinstance(caught.value, RuntimeError)


def test_the_provider_error_is_a_runtime_error_with_an_optional_status():
    with_status = llm.LlmProviderError("x", 500)
    without = llm.LlmProviderError("y")
    assert isinstance(with_status, RuntimeError) and with_status.status == 500
    assert without.status is None and str(without) == "y"


# ------------------------------------------------------------------------------------------------ settings validation

def test_defaults_load_without_any_bedrock_variable():
    s = Settings(**_kwargs())
    assert s.LLM_PROVIDER == "openrouter"
    assert s.LLM_MODEL == ""


def test_the_provider_value_is_normalised():
    assert Settings(**_kwargs(LLM_PROVIDER="  OpenRouter ")).LLM_PROVIDER == "openrouter"


KEYS = {"BEDROCK_ACCESS_KEY_ID": "id", "BEDROCK_SECRET_ACCESS_KEY": "secret"}


def test_a_valid_bedrock_configuration_loads():
    s = Settings(**_kwargs(
        LLM_PROVIDER=" Bedrock ", BEDROCK_REGION="us-east-1", LLM_MODEL="global.openai.gpt-6-luna", **KEYS))
    assert s.LLM_PROVIDER == "bedrock"


def test_bedrock_without_the_key_pair_is_rejected_and_the_s3_keys_are_no_fallback():
    with pytest.raises(ValueError, match="BEDROCK_ACCESS_KEY_ID and BEDROCK_SECRET_ACCESS_KEY are required"):
        Settings(**_kwargs(
            LLM_PROVIDER="bedrock", BEDROCK_REGION="us-east-1", LLM_MODEL="m",
            AWS_ACCESS_KEY_ID="s3-id", AWS_SECRET_ACCESS_KEY="s3-secret"))


@pytest.mark.parametrize("model", [
    "global.openai.gpt-6-luna", "us.openai.gpt-6-luna", "openai.gpt-6-luna",
    "anthropic.claude-3-5-haiku-20241022-v1:0",
    "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/abc123",
])
def test_bedrock_model_and_inference_profile_ids_are_accepted(model):
    assert Settings(**_kwargs(LLM_PROVIDER="bedrock", BEDROCK_REGION="us-east-1", LLM_MODEL=model, **KEYS)).LLM_MODEL == model


@pytest.mark.parametrize("model", ["openai/gpt-6-luna", "google/gemini-2.5-flash-lite", "x-ai/grok-4.5", "nvidia/nemotron:free"])
def test_bedrock_with_an_openrouter_style_default_model_is_rejected(model):
    with pytest.raises(ValueError, match="looks like an OpenRouter name"):
        Settings(**_kwargs(LLM_PROVIDER="bedrock", BEDROCK_REGION="us-east-1", LLM_MODEL=model, **KEYS))


def test_bedrock_with_an_openrouter_name_in_a_process_step_is_rejected_naming_the_step():
    steps = '[{"name":"image_blur"},{"name":"statement_category","llm_model":"google/gemini-2.5-flash-lite"}]'
    with pytest.raises(ValueError, match=r"PROCESS_CONFIG_DISCUSSION\[1\]\.llm_model"):
        Settings(**_kwargs(
            LLM_PROVIDER="bedrock", BEDROCK_REGION="us-east-1", LLM_MODEL="global.test.model",
            PROCESS_CONFIG_DISCUSSION=steps, **KEYS))


def test_bedrock_with_bedrock_ids_in_the_process_steps_loads():
    steps = '[{"name":"statement_category","llm_model":"global.openai.gpt-6-luna","max_tokens":2048},{"name":"image_blur"}]'
    s = Settings(**_kwargs(
        LLM_PROVIDER="bedrock", BEDROCK_REGION="us-east-1", LLM_MODEL="global.test.model",
        PROCESS_CONFIG_STORY=steps, PROCESS_CONFIG_DISCUSSION=steps, **KEYS))
    assert s.LLM_PROVIDER == "bedrock"


def test_openrouter_names_with_a_slash_stay_valid_under_the_openrouter_provider():
    steps = '[{"name":"statement_category","llm_model":"google/gemini-2.5-flash-lite"}]'
    s = Settings(**_kwargs(LLM_PROVIDER="openrouter", LLM_MODEL="x-ai/grok-4.5", PROCESS_CONFIG_STORY=steps))
    assert s.LLM_MODEL == "x-ai/grok-4.5"


def test_a_valid_bedrock_configuration_with_a_key_pair_and_a_session_token_loads():
    s = Settings(**_kwargs(
        LLM_PROVIDER="bedrock", BEDROCK_REGION="us-east-1", LLM_MODEL="m", **KEYS, BEDROCK_SESSION_TOKEN="token",
    ))
    assert s.BEDROCK_SESSION_TOKEN == "token"


def test_an_unknown_provider_is_rejected_naming_the_variable():
    with pytest.raises(ValueError, match="LLM_PROVIDER must be one of"):
        Settings(**_kwargs(LLM_PROVIDER="carrier-pigeon"))


def test_an_empty_provider_is_rejected():
    with pytest.raises(ValueError, match="LLM_PROVIDER must be one of"):
        Settings(**_kwargs(LLM_PROVIDER=""))


def test_bedrock_without_a_region_is_rejected():
    with pytest.raises(ValueError, match="BEDROCK_REGION is required when LLM_PROVIDER=bedrock"):
        Settings(**_kwargs(LLM_PROVIDER="bedrock", LLM_MODEL="m", **KEYS))


def test_bedrock_with_a_blank_region_is_rejected():
    with pytest.raises(ValueError, match="BEDROCK_REGION is required"):
        Settings(**_kwargs(LLM_PROVIDER="bedrock", LLM_MODEL="m", BEDROCK_REGION="   ", **KEYS))


def test_bedrock_without_llm_model_is_rejected_and_openrouter_model_is_no_fallback():
    with pytest.raises(ValueError, match="LLM_MODEL is required when LLM_PROVIDER=bedrock"):
        Settings(**_kwargs(LLM_PROVIDER="bedrock", BEDROCK_REGION="us-east-1", OPENROUTER_MODEL="vendor/or-model", **KEYS))


def test_bedrock_with_a_blank_llm_model_is_rejected():
    with pytest.raises(ValueError, match="LLM_MODEL is required"):
        Settings(**_kwargs(LLM_PROVIDER="bedrock", BEDROCK_REGION="us-east-1", LLM_MODEL="  ", **KEYS))


def test_openrouter_needs_no_bedrock_setting_and_no_llm_model():
    s = Settings(**_kwargs(LLM_PROVIDER="openrouter"))
    assert s.BEDROCK_REGION == "" and s.LLM_MODEL == ""


def test_a_key_id_without_a_secret_is_rejected():
    with pytest.raises(ValueError, match="BEDROCK_ACCESS_KEY_ID and BEDROCK_SECRET_ACCESS_KEY must be set together"):
        Settings(**_kwargs(BEDROCK_ACCESS_KEY_ID="id"))


def test_a_secret_without_a_key_id_is_rejected():
    with pytest.raises(ValueError, match="must be set together or not at all"):
        Settings(**_kwargs(BEDROCK_SECRET_ACCESS_KEY="secret"))


def test_a_blank_key_pair_counts_as_not_given():
    s = Settings(**_kwargs(BEDROCK_ACCESS_KEY_ID="  ", BEDROCK_SECRET_ACCESS_KEY=""))
    assert s.LLM_PROVIDER == "openrouter"


def test_a_session_token_without_a_key_pair_is_rejected():
    with pytest.raises(ValueError, match="BEDROCK_SESSION_TOKEN needs BEDROCK_ACCESS_KEY_ID"):
        Settings(**_kwargs(BEDROCK_SESSION_TOKEN="token"))


def test_the_session_token_is_checked_even_when_the_provider_is_openrouter():
    with pytest.raises(ValueError, match="BEDROCK_SESSION_TOKEN needs"):
        Settings(**_kwargs(LLM_PROVIDER="openrouter", BEDROCK_SESSION_TOKEN="token"))


def test_the_test_environment_pins_the_provider_to_openrouter():
    # tests/conftest.py TEST_ENVIRONMENT: a developer's .env can never switch the suite to Bedrock
    assert settings.LLM_PROVIDER == "openrouter"
    assert settings.LLM_MODEL == ""


# ------------------------------------------------------------------------------------------------ errors and retries

def test_the_sanitiser_prefers_the_status_attribute_of_a_provider_error():
    failure = ops.sanitize_llm_error(llm.LlmProviderError("no status in this text", 429))
    assert failure.status == 429
    assert str(failure) == "LLM call failed (RuntimeError, HTTP 429)"


def test_the_status_attribute_wins_over_the_message_prefix():
    failure = ops.sanitize_llm_error(llm.LlmProviderError("OpenRouter request failed with HTTP 500", 429))
    assert failure.status == 429
    assert str(failure) == "LLM call failed (RuntimeError, HTTP 429)"


def test_a_provider_error_is_reported_under_its_base_class_whichever_provider_raised_it():
    openrouter_style = ops.sanitize_llm_error(llm.LlmProviderError("OpenRouter request failed with HTTP 503", 503))
    bedrock_style = ops.sanitize_llm_error(llm.LlmProviderError("Bedrock request failed with HTTP 503 (X)", 503))
    assert str(openrouter_style) == str(bedrock_style) == "LLM call failed (RuntimeError, HTTP 503)"
    assert "LlmProviderError" not in str(bedrock_style)


@pytest.mark.parametrize("bad_status", [99, 600, 0, -1, True, "429", 4.29])
def test_an_unusable_status_attribute_falls_back_to_the_message_prefix(bad_status):
    error = llm.LlmProviderError("Bedrock request failed with HTTP 408 (ModelTimeoutException)")
    error.status = bad_status
    failure = ops.sanitize_llm_error(error)
    assert failure.status == 408
    assert str(failure) == "LLM call failed (RuntimeError, HTTP 408)"


def test_a_provider_error_without_a_status_and_without_a_prefix_has_no_status():
    failure = ops.sanitize_llm_error(llm.LlmProviderError("Failed to connect to Bedrock: ReadTimeoutError"))
    assert failure.status is None
    assert str(failure) == "LLM call failed (RuntimeError)"


def test_an_old_style_runtime_error_with_a_status_prefix_still_works():
    failure = ops.sanitize_llm_error(RuntimeError("OpenRouter request failed with HTTP 503: upstream text"))
    assert failure.status == 503
    assert str(failure) == "LLM call failed (RuntimeError, HTTP 503)"


def test_other_exceptions_keep_their_own_class_name():
    assert str(ops.sanitize_llm_error(TimeoutError("timed out"))) == "LLM call failed (TimeoutError)"
    assert str(ops.sanitize_llm_error(KeyError("k"))) == "LLM call failed (KeyError)"


@pytest.mark.parametrize("status", [429, 408, 425, 409, 500, 502, 503, 504])
def test_these_provider_statuses_are_retried(status):
    failure = ops.sanitize_llm_error(llm.LlmProviderError(f"Bedrock request failed with HTTP {status} (X)", status))
    assert classify_failure(failure, 1) is None


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422, 424])
def test_these_provider_statuses_are_not_retried(status):
    failure = ops.sanitize_llm_error(llm.LlmProviderError(f"Bedrock request failed with HTTP {status} (X)", status))
    result = classify_failure(failure, 1)
    assert result is not None and result.non_retryable is True


def test_a_timeout_or_connection_failure_without_a_status_is_retried():
    failure = ops.sanitize_llm_error(llm.LlmProviderError("Failed to connect to Bedrock: ReadTimeoutError"))
    assert classify_failure(failure, 1) is None


def test_an_old_style_error_is_classified_the_same_way():
    assert classify_failure(ops.sanitize_llm_error(RuntimeError("OpenRouter request failed with HTTP 429")), 1) is None
    refused = classify_failure(ops.sanitize_llm_error(RuntimeError("OpenRouter request failed with HTTP 400")), 1)
    assert refused is not None and refused.non_retryable is True


# ------------------------------------------------------------------------------------------------ OpenRouter request id

def _openrouter_answer(monkeypatch, body):
    import json as _json
    from conftest import _FakeHTTPResponse
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(llm.urllib.request, "urlopen",
                        lambda request, timeout=None: _FakeHTTPResponse(_json.dumps(body).encode("utf-8")))


def test_openrouter_usage_gets_the_generation_id_as_request_id(monkeypatch):
    _openrouter_answer(monkeypatch, {"id": "gen-123-abc", "choices": [{"message": {"content": "ok"}}],
                                     "usage": {"prompt_tokens": 4, "completion_tokens": 2, "cost": 0.5}})
    text, usage = llm.openrouter_chat_completion("p")
    assert text == "ok"
    assert usage == {"prompt_tokens": 4, "completion_tokens": 2, "cost": 0.5, "request_id": "gen-123-abc"}
    # and it lands in llm_logs.meta_data next to the cost
    assert llm.split_llm_usage(usage) == (4, 2, {"cost": 0.5, "request_id": "gen-123-abc"})


def test_openrouter_usage_is_unchanged_without_an_id(monkeypatch):
    _openrouter_answer(monkeypatch, {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 4}})
    assert llm.openrouter_chat_completion("p")[1] == {"prompt_tokens": 4}


@pytest.mark.parametrize("bad_id", ["", None, 123, ["gen-1"]])
def test_openrouter_ignores_an_id_that_is_not_a_non_empty_string(monkeypatch, bad_id):
    _openrouter_answer(monkeypatch, {"id": bad_id, "choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 4}})
    assert llm.openrouter_chat_completion("p")[1] == {"prompt_tokens": 4}


def test_openrouter_request_id_is_cut_to_128_characters(monkeypatch):
    _openrouter_answer(monkeypatch, {"id": "g" * 300, "choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 1}})
    assert llm.openrouter_chat_completion("p")[1] == {"prompt_tokens": 1, "request_id": "g" * 128}


@pytest.mark.parametrize("empty_usage", [{}, None])
def test_an_empty_or_missing_usage_stays_empty_even_with_an_id(monkeypatch, empty_usage):
    """The activities read `if usage:` as "the provider reported tokens": a lone request_id must not flip that."""
    body = {"id": "gen-1", "choices": [{"message": {"content": "ok"}}]}
    if empty_usage is not None:
        body["usage"] = empty_usage
    _openrouter_answer(monkeypatch, body)
    assert llm.openrouter_chat_completion("p")[1] == {}


# ------------------------------------------------------------------------------------------------ usage of an unusable answer

@pytest.mark.parametrize("content", ["", None, []])
def test_openrouter_answer_without_content_carries_the_usage_it_was_billed_for(monkeypatch, content):
    _openrouter_answer(monkeypatch, {"id": "gen-9", "choices": [{"message": {"content": content}, "finish_reason": "length"}],
                                     "usage": {"prompt_tokens": 40, "completion_tokens": 2048, "cost": 0.01}})
    with pytest.raises(llm.LlmProviderError, match="did not include content") as caught:
        llm.openrouter_chat_completion("p")
    assert caught.value.status is None
    assert caught.value.usage == {"prompt_tokens": 40, "completion_tokens": 2048, "cost": 0.01, "request_id": "gen-9"}


def test_openrouter_answer_without_content_and_without_usage_carries_an_empty_usage(monkeypatch):
    _openrouter_answer(monkeypatch, {"choices": [{"message": {"content": ""}}]})
    with pytest.raises(llm.LlmProviderError) as caught:
        llm.openrouter_chat_completion("p")
    assert caught.value.usage == {}


def test_a_provider_error_has_no_usage_unless_one_is_given():
    assert llm.LlmProviderError("OpenRouter request failed with HTTP 429", 429).usage is None
    assert llm.LlmProviderError("x", usage={"prompt_tokens": 1}).usage == {"prompt_tokens": 1}


def test_the_sanitiser_text_is_the_same_for_an_error_that_carries_usage():
    plain = ops.sanitize_llm_error(llm.LlmProviderError("Bedrock response did not include content (stop reason: max_tokens)."))
    with_usage = ops.sanitize_llm_error(llm.LlmProviderError(
        "Bedrock response did not include content (stop reason: max_tokens).", usage={"prompt_tokens": 1}))
    assert str(plain) == str(with_usage) == "LLM call failed (RuntimeError)"


# ------------------------------------------------------------------------------------------------ settings errors keep the input out

def test_a_settings_error_does_not_print_the_input_values():
    # The default error repeats a cut copy of the input: the head of the first setting and the tail of the last one.
    with pytest.raises(ValueError) as caught:
        Settings(**_kwargs(AUTH_TOKEN="FAKEHEADxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", BEDROCK_ACCESS_KEY_ID="id",
                           AZURE_CLIENT_SECRET="xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxFAKETAIL"))
    text = str(caught.value)
    assert "BEDROCK_ACCESS_KEY_ID and BEDROCK_SECRET_ACCESS_KEY must be set together" in text   # the message stays
    assert "FAKEHEAD" not in text and "FAKETAIL" not in text and "input_value" not in text


def test_the_smoke_tool_reports_an_invalid_configuration_without_the_input_and_exits_2(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    env = {"PATH": os.environ.get("PATH", ""), "AUTH_TOKEN": "FAKEHEADxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
           "LLM_PROVIDER": "bedrock", "BEDROCK_ACCESS_KEY_ID": "FAKEKEYID", "BEDROCK_REGION": "us-east-1",
           "LLM_MODEL": "global.test.model", "AZURE_CLIENT_SECRET": "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxFAKETAIL"}
    # cwd is an empty directory: the settings read ".env" from the working directory, and a developer's real
    # BEDROCK_SECRET_ACCESS_KEY there would complete the half key pair and make the tool call AWS (the tool imports the
    # app through its own path, so it needs no particular cwd)
    done = subprocess.run([sys.executable, str(root / "tools" / "llm_smoke.py")], cwd=str(tmp_path), env=env,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 2
    assert "must be set together" in done.stderr
    assert "FAKEHEAD" not in done.stderr and "FAKETAIL" not in done.stderr and "FAKEKEYID" not in done.stderr


@pytest.mark.parametrize("raw,expected", [
    ("gen-1797263449-FLnPmkNEawqKd2PCyLnZX", "gen-1797263449-FLnPmkNEawqKd2PCyLnZX"),   # a real shape is unchanged
    ("11111111-2222-3333-4444-555555555555", "11111111-2222-3333-4444-555555555555"),
    ("gen-1\n<bad>", "gen-1bad"),                                                       # newline and brackets are dropped
    ("a b\tc;d'e\"f", "abcdef"),
    ("<>!? \n", None),                                                                  # nothing safe left: no id
    ("", None), (None, None), (123, None), (["gen-1"], None),
])
def test_safe_request_id(raw, expected):
    assert llm.safe_request_id(raw) == expected


def test_safe_request_id_filters_before_it_cuts():
    # 200 unsafe characters in front must not use up the 128-character limit
    assert llm.safe_request_id("<" * 200 + "x" * 300) == "x" * 128


def test_openrouter_stores_only_safe_characters_of_the_generation_id(monkeypatch):
    _openrouter_answer(monkeypatch, {"id": "gen-1\n<bad>", "choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 4}})
    assert llm.openrouter_chat_completion("p")[1] == {"prompt_tokens": 4, "request_id": "gen-1bad"}


def test_openrouter_leaves_the_id_out_when_nothing_safe_remains(monkeypatch):
    _openrouter_answer(monkeypatch, {"id": "<>\n", "choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 4}})
    assert llm.openrouter_chat_completion("p")[1] == {"prompt_tokens": 4}


# ------------------------------------------------------------------------------------------------ the boto3 floor

def test_both_requirement_files_pin_a_boto3_that_knows_the_cache_token_fields():
    """botocore before 1.37.24 drops cacheReadInputTokens / cacheWriteInputTokens while parsing a Converse answer, so the
    logged prompt tokens would be only the uncached part. boto3 1.37.24 requires botocore>=1.37.24 (checked on PyPI)."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    floors = {}
    for name in ("requirements.txt", "requirements-prod.txt"):
        match = re.search(r"^boto3\s*>=\s*([0-9.]+)\s*$", (root / name).read_text(encoding="utf-8"), re.M)
        assert match is not None, f"{name} has no boto3 floor"
        floors[name] = tuple(int(part) for part in match.group(1).split("."))
    assert floors["requirements.txt"] == floors["requirements-prod.txt"]
    assert all(floor >= (1, 37, 24) for floor in floors.values())
