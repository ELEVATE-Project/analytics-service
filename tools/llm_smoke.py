"""
Make ONE real LLM call through the application's own entry point (app.services.llm.llm_chat_completion) and print how
it went: provider, model, latency, tokens, the stop reason and the answer. Use it to check that the credentials, the
region and the model id of a provider work, before a deployment is switched to it.

    python tools/llm_smoke.py [--provider openrouter|bedrock] [--model MODEL_ID] [--max-tokens N] [--timeout SECONDS]

It reads the same settings as the application (.env: LLM_PROVIDER, LLM_MODEL, BEDROCK_*, OPENROUTER_*). --provider and
--model override them for this run only; they do not change the .env file.

One call per run, a fixed prompt that holds no data, no loop. A failure prints the provider, the HTTP status and the
error class (the same safe text the pipeline logs), never a provider error body.
"""
import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PROMPT = "Reply with exactly one word: ok"


def main() -> int:
    parser = argparse.ArgumentParser(description="One real LLM call through the application's provider setting.")
    parser.add_argument("--provider", choices=["openrouter", "bedrock"], help="override LLM_PROVIDER for this run")
    parser.add_argument("--model", help="override the default model (LLM_MODEL, else OPENROUTER_MODEL) for this run")
    parser.add_argument("--max-tokens", type=int, help="override LLM_MAX_TOKENS for this run")
    parser.add_argument("--timeout", type=int, help="override LLM_TIMEOUT_SECONDS for this run")
    args = parser.parse_args()

    # The overrides go into the environment BEFORE the settings load, so the application's own startup rules apply to
    # them exactly as they do to the .env (an environment variable beats the .env file).
    if args.provider is not None:
        os.environ["LLM_PROVIDER"] = args.provider
    # This tool runs no pipeline step, so the per-step model names of PROCESS_CONFIG_* (which the startup check wants
    # to be Bedrock ids under Bedrock) are irrelevant here: a .env written for OpenRouter must not block a smoke test.
    os.environ["PROCESS_CONFIG_STORY"] = "[]"
    os.environ["PROCESS_CONFIG_DISCUSSION"] = "[]"
    if args.model is not None:
        os.environ["LLM_MODEL"] = args.model
    try:
        from app.config import settings
        from app.services.llm import LlmProviderError, default_model, llm_chat_completion, split_llm_usage
    except ValueError as exc:  # pydantic's ValidationError is a ValueError: the message names the setting
        print(f"The settings are not valid for this provider: {exc}", file=sys.stderr)
        return 2

    model = default_model()
    print(f"provider={settings.LLM_PROVIDER} model={model}")
    started = time.monotonic()
    try:
        text, usage = llm_chat_completion(PROMPT, model=model, max_tokens=args.max_tokens, timeout=args.timeout)
    except LlmProviderError as exc:
        print(f"FAILED after {time.monotonic() - started:.2f}s: {exc} (status={exc.status})")
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"FAILED after {time.monotonic() - started:.2f}s: {type(exc).__name__}: {exc}")
        return 1
    elapsed = time.monotonic() - started
    prompt_tokens, completion_tokens, extras = split_llm_usage(usage)
    print(f"OK in {elapsed:.2f}s: prompt_tokens={prompt_tokens} completion_tokens={completion_tokens} extras={extras}")
    print(f"answer ({len(text)} characters): {text}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
