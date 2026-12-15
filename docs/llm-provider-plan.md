# LLM provider switch (OpenRouter or Amazon Bedrock): plan

Status: **in implementation on branch `feature/llm-provider-switch` (2026-12-10).** Written from a discussion; the decisions below were agreed (items 7 to 12 were added after the first draft), what is still open is listed at the end. Line numbers refer to `release-1.4.0` at `8e8276a` and will drift: the function names are the stable reference.

## Context

Every LLM call of the pipeline goes through one function, `openrouter_chat_completion` in `app/services/llm.py`. The provider is wired into the pipeline in four places, which is why adding a second provider by copy-paste would leave us with two hard-wired providers instead of one:

| Where it leaks | Today |
|---|---|
| Name and calls | `openrouter_chat_completion` is called from 6 pipeline places (five Temporal activities and the feedback extraction engine) and by the offline `thematic_analysis` tool; `settings.OPENROUTER_MODEL` is read in 8 places. |
| Model identifiers | Per-step models in `PROCESS_CONFIG_STORY` / `PROCESS_CONFIG_DISCUSSION` are OpenRouter slugs (`google/gemini-2.5-flash-lite`, ...). |
| Usage shape | `split_llm_usage` and `llm_logs` assume OpenRouter's `usage` object. |
| Error shape | `sanitize_llm_error` (`feedback_extraction_operations.py`) reads `HTTP <code>` out of an OpenRouter-style message; `classify_failure` (`feedback_extraction_activity.py`) decides retry or not from it. |

Why Bedrock: OpenRouter is prepaid credits; the team's AWS account already has Bedrock, billed at the end of each month.

Which models run where: local `.env` uses several models (Gemini, KAT-Coder, Grok, ...); QA and production use one model, `openai/gpt-6-luna`. The team states that this model is available on Bedrock; **that has not been verified by us** and its Bedrock model id is not the OpenRouter slug (the candidate ids are in Decision 8). The stored extraction configs (`seed_config.sql`, `llm` blocks) name no model, only `max_tokens`, so feedback extraction uses the env default model.

## Decisions

1. **One provider per running service, chosen at startup by an env setting, `LLM_PROVIDER` (`openrouter` default, `bedrock`).** No per-step provider mixing, no model-name prefix, no logical aliases, no automatic failover between providers. A model name in env or config is written for the provider that deployment runs.
2. **The setting lives in env, not in the database** (for now). Reasons: the credentials have to be env anyway; the provider is fixed for the life of a process, so a table would only add a startup read; workflow code cannot read the database and the activity budgets are already sized from env. Revisit only if we need a per-tenant provider, a change without a restart, or mixed providers.
3. **The processing side does not change.** Prompts, parsing, output schemas, validation, retries and `llm_logs` stay as they are. Only how the LLM is called, and what comes back from that call, is normalised.
4. **Quality is checked outside the code.** When the model differs between providers, the team checks outputs by hand with test cases, once, before a switch. No comparison or quality-gate logic goes into the application.
5. **Bedrock credentials are their own settings**, separate from the S3 `AWS_*` settings already in `app/config.py` (storage) and never the DOTS keys. The IAM identity gets only the Bedrock invoke permission for the chosen model.
6. **AI-Service is not used for now** (global guardrails would redact PERSON/LOCATION and break PII detection and geography extraction; it prints request and response bodies). The seam below makes it one more file later.

Decided after the first draft (2026-12-10):

7. **Bedrock requires `LLM_MODEL`.** With `LLM_PROVIDER=bedrock` there is no fallback to `OPENROUTER_MODEL` (its value is an OpenRouter name); the setting is checked at startup and the service refuses to start without it. With `openrouter`, an empty `LLM_MODEL` still falls back to `OPENROUTER_MODEL`.
8. **Bedrock models to test**, through the Converse API of `bedrock-runtime`: `global.openai.gpt-6-luna` and `us.openai.gpt-6-luna` (cross-region inference profiles). The third candidate, `openai.gpt-6-luna` on `bedrock-mantle` in us-east-1, is tried only if the first two fail: it appears to be a different endpoint from `bedrock-runtime`, so the Converse backend would not reach it (unverified).
9. **Credentials:** region, access key id and secret access key; no session token. `BEDROCK_SESSION_TOKEN` stays an optional setting for other setups.
10. **The QA and production switch includes updating the models in `PROCESS_CONFIG_*`**: today they name OpenRouter models, which Bedrock cannot serve.
11. **The Phase 4 live trial is approved by the user:** about 10 synthetic cases per step type, at most about 30 Bedrock calls in total, no real respondent data.
12. **The stored error message is identical across providers.** `sanitize_llm_error` reports a provider error under its base class, so `llm_logs.error_message` and the Temporal failure still read `LLM call failed (RuntimeError, HTTP <code>)` for OpenRouter and Bedrock alike (about 30 existing tests and the extraction doc pin that text).
13. **Bedrock needs its own key pair; there is no default credential chain.** An independent review found that boto3's default chain reads `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` from the process environment, where the S3 keys end up under docker compose (`env_file: .env`) and where the offline thematic tool's `load_dotenv()` puts them: without `BEDROCK_*` keys, Bedrock would silently sign with the S3 keys. So `LLM_PROVIDER=bedrock` requires `BEDROCK_REGION`, `BEDROCK_ACCESS_KEY_ID` and `BEDROCK_SECRET_ACCESS_KEY` at startup, and the backend refuses to build a client without them (401, nothing sent). An IAM role on the host can be added later as an explicit opt-in setting.
14. **Per-step model names are checked at startup for Bedrock.** With `LLM_PROVIDER=bedrock`, a model name containing a `/` (an OpenRouter name is `<vendor>/<model>`; a Bedrock model or inference-profile id never is, an ARN excepted) is refused in `LLM_MODEL` and in every `llm_model` of `PROCESS_CONFIG_STORY` / `PROCESS_CONFIG_DISCUSSION`, naming the step. A model name stored in a database config is not covered; the stored extraction configs name none today.
15. **Bedrock clients are cached per 5-second timeout bucket, rounded down.** The extraction engine shortens the timeout of every call to what is left of the activity budget, so it differs almost each time; one client per exact value would grow a pool per second of timeout. Rounding down never lets a call outlive the budget.
16. **A model that refuses `temperature` gets the request again without it.** Found by the first live call: `global.openai.gpt-6-luna` answers a `ValidationException` ("This model doesn't support the temperature field"). OpenRouter silently drops a parameter the model does not take; Bedrock refuses the request, so every call would have failed. The backend resends once without the field and remembers the model for the rest of the process. The refused request never reached the model, so nothing is billed. It is the only repeat inside the backend (the message of the refusal is read to recognise it and goes nowhere else). If AWS rewords that message, the call fails as a plain 400 (loud, not silent).
17. **Live check, 2026-12-10, dev:** `global.openai.gpt-6-luna` works through the Converse API (fixed one-word prompt; answer `ok`, 13 prompt and 5 completion tokens, stop reason `end_turn`, about 1.8 s including the first refused attempt). `us.openai.gpt-6-luna` is refused with "The provided model identifier is invalid" for this account and region. `openai.gpt-6-luna` on `bedrock-mantle` was not tried, because the first id works. Five smoke calls in all, one of them answered by the model; none used respondent data.
18. **Quality check, 2026-12-10, outside the application code** (a throwaway script, not in the repository): the real step code (activities, `extract_submission`, the seeded prompts and configs) ran against a scratch database seeded from the repo's own seed files, with `LLM_PROVIDER=bedrock` and `global.openai.gpt-6-luna`, on synthetic inputs only. 27 Bedrock calls, none failed, no OpenRouter call (the 2026-11-13 cost rule). Each case has the answer it was written to have, so the result is a correctness check, not a side-by-side with OpenRouter. Results: statement category 6/6; PII and abusive language 4/4 (names, phones and abuse masked, district kept, list lengths kept, clean text untouched); environment detection 3/3; story rating valid, rich story 0.64 against thin 0.10; theme classification 6/7, and the seventh "miss" was a wrong expectation of mine: the seeded prompt says a vague statement goes to the "Unknown/Unclear" theme, which is what the model did; feedback extraction 3 of 3 sessions once the Parent test used a real V2 bot id (a first Parent run was stored as V1, so the V2-only fields were correctly N/A: that was a test set-up error, not the model). Median call 1 to 3 s.
19. **Prompt tokens count the cached part.** The quality check showed `llm_logs.prompt_tokens = 2` for a ~2,900-token extraction prompt: this model caches long prompts by itself and Bedrock reports `inputTokens` as the uncached remainder, with the rest in `cacheWriteInputTokens` / `cacheReadInputTokens`. The backend now reports `prompt_tokens = inputTokens + cacheRead + cacheWrite` (the same meaning as OpenRouter's), so the generated `total_tokens` equals Bedrock's own total; the raw uncached count is kept as `input_tokens_uncached`.
20. **The statement category fallback is logged.** `statement_category_activity` classifies with the local SetFit model and calls the LLM only for a statement below its confidence threshold; until now those calls returned their usage and the activity dropped it, so they had no `llm_logs` row (on any provider). Each fallback call now writes one row (`analysis_type` `statement_category`, the model, the prompt version, tokens and the provider's extras in `meta_data`), in the same transaction as the classifications. A call that raised, or whose answer was not valid JSON, is a `failed` row (the error text is the provider's status message, or only the exception class; never the statement). A statement SetFit resolves on its own makes no call and no row. Found by the 2026-12-14 comparison; tests in `tests/test_statement_category_logging_pg.py`.
21. **The complete usage, Bedrock's latency and a request id are kept in `llm_logs.meta_data`.** The Bedrock backend adds `raw_usage` (the `usage` object exactly as Converse returned it, including fields we do not map), `latency_ms` (`metrics.latencyMs`, Bedrock's own measure of the model call) and `request_id` (`ResponseMetadata.RequestId`, from the `x-amzn-requestid` header; characters limited to `A-Za-z0-9_.-`, at most 128). The normalised keys stay as they were. The OpenRouter backend adds its response `id` as `request_id`, the same key, only when it is a non-empty string. A field that is missing or the wrong type is left out. The reasoning block of a Bedrock answer is not stored: it is an opaque encrypted blob of several KB per call. Cost is still not available from Bedrock (billed monthly in AWS).
22. **Review fixes (PR #53).** (a) botocore logs the request body (the prompt) and the response body (the answer) on its own loggers at DEBUG, outside the `LLM_LOG_PAYLOADS` guard: `configure_logging` now keeps `botocore` at WARNING unless `LLM_LOG_PAYLOADS=true`. (b) The temperature adaptation is decided per call (did THIS call send the field), not from the shared set, so concurrent first calls of a model both get their resend; the refusal must also say the model does not *support* temperature (an out-of-range message is a plain 400 and is not remembered). (c) An answer that was billed but unusable (no text) carries its usage on `LlmProviderError.usage`, so the failed `llm_logs` row of `statement_category` keeps the real tokens (`sanitize_llm_error` is unchanged); the other activities are a follow-up. (d) `Settings` sets `hide_input_in_errors`, so a startup or smoke-tool validation error no longer prints a cut copy of the settings input. (e) The stored justification of a failed `statement_category` call uses the same safe text as the log row (the provider's status message, or only the exception class). (f) The OpenRouter `request_id` is added only to a non-empty `usage` (the activities read `if usage:`). (g) `boto3>=1.37.24` in both requirements files: botocore before 1.37.24 drops `cacheReadInputTokens` and `cacheWriteInputTokens` while parsing a Converse answer, so the logged prompt tokens would be only the uncached part (checked on the PyPI wheels: 1.37.23 lacks the fields, 1.37.24 has them, and boto3 1.37.24 requires that botocore). (h) Both backends store the request id through one filter, `safe_request_id` in `app/services/llm.py` (letters, digits, `_`, `.`, `-`, filtered before the 128-character cut; no id when nothing safe is left). Tests that need the SetFit fallback pin `SETFIT_CONFIDENCE_THRESHOLD` themselves: the code default is 0.0 and only a developer's `.env` made them pass before.

## The contract every provider meets

`llm_chat_completion(prompt, model=None, max_tokens=None, timeout=None) -> (text, usage)`, same keyword names as today.

- **Return:** `text` is the model's answer, stripped, never empty (an empty answer raises, as today). `usage` is a dict with integer `prompt_tokens` and `completion_tokens`; every other key is provider-native detail and ends up in `llm_logs.meta_data` through the existing `split_llm_usage`, which is not changed.
- **Errors:** a new `LlmProviderError(RuntimeError)` with a `status` attribute (HTTP status when there was a response, `None` for a timeout or connection failure). The message keeps the form `<Provider> request failed with HTTP <code>`, so the existing regex keeps working. `sanitize_llm_error` is changed to prefer `exc.status` and fall back to the regex (so a test double or an old-style error still works), and to report a provider error as `RuntimeError` (Decision 12).
- **No hidden retries inside a provider.** Temporal already retries; retries inside would multiply attempts.
- **Nothing of the prompt or the provider's error body in logs, exceptions or messages.** Model, prompt size and status only; the `LLM_LOG_PAYLOADS` opt-in keeps its meaning and applies to both providers (the full prompt at DEBUG, the provider's error text at ERROR).

## Design

```
call sites (6)  ->  llm_chat_completion()  ->  settings.LLM_PROVIDER
                                                 openrouter -> openrouter_chat_completion   (today's code, unchanged)
                                                 bedrock    -> bedrock_chat_completion      (new: app/services/llm_bedrock.py)
```

- The dispatcher looks the backend function up **by name at call time** (not from a dict built at import). Six test files patch `app.services.llm.openrouter_chat_completion` (or the name inside an activity module); a stored reference would bypass those patches.
- A future provider (AI-Service, in-house) is one new `app/services/llm_<name>.py`, one registry line, its settings and its tests. No call site changes.

### Settings (`app/config.py`, `.env.example`)

| Setting | Meaning |
|---|---|
| `LLM_PROVIDER` | `openrouter` (default) or `bedrock`. |
| `LLM_MODEL` | New. The global default model. Empty means fall back to `OPENROUTER_MODEL` (kept so no existing env breaks) with `openrouter`; required, with no fallback, with `bedrock` (Decision 7). One helper, `default_model()`, replaces the 8 reads of `settings.OPENROUTER_MODEL` (it reads the setting at call time, so `test_feedback_extraction_wiring.py`, which patches `ops.settings.OPENROUTER_MODEL`, keeps working); emptiness is tested with an explicit length check on the stripped string, not `or`. |
| `BEDROCK_REGION` | Required when the provider is `bedrock`. |
| `BEDROCK_ACCESS_KEY_ID`, `BEDROCK_SECRET_ACCESS_KEY`, `BEDROCK_SESSION_TOKEN` | Required together with `bedrock` (a session token is optional and needs both). **No fallback to boto3's default credential chain** (Decision 13). Passed explicitly to the client, never exported into `os.environ`. |
| `LLM_TEMPERATURE`, `LLM_MAX_TOKENS`, `LLM_TIMEOUT_SECONDS`, per-step `llm_model` / `max_tokens` / `llm_timeout_seconds` | Unchanged and provider-independent. |

**Validated at startup**, in `Settings` (`app/config.py`: a field validator for `LLM_PROVIDER`, a model validator for the rest): unknown `LLM_PROVIDER`, half a key pair, a session token without the pair, and with `bedrock` a missing `BEDROCK_REGION` or an empty `LLM_MODEL`: each fails the load with a message naming the variable. Nothing new is required for `openrouter`, so tests and existing deployments are unaffected.

### Bedrock backend

- **API:** the Converse API of `bedrock-runtime` (one request shape across Bedrock model families). boto3 is already in `requirements.txt` (S3 storage uses it).
- **Request:** one user message holding the prompt; `inferenceConfig` with `maxTokens` and `temperature` (`LLM_TEMPERATURE`).
- **Response:** join the `text` blocks of the answer; ignore reasoning blocks. No text means an error, including when the model stopped at `max_tokens` (a reasoning model can spend the whole budget on thinking and return nothing; the message reads "did not include content" and names the stop reason, a fixed word, as the OpenRouter provider's message does).
- **Usage:** `inputTokens` -> `prompt_tokens`, `outputTokens` -> `completion_tokens`; `totalTokens`, cache read/write counts and `stopReason` go in as extras.
- **Timeouts and retries:** `timeout` becomes the botocore read timeout (connect timeout capped at 10 s) and botocore's own retries are off. Clients are cached per timeout value (boto3 clients are thread-safe; the activities call this from worker threads).
- **Errors:** the HTTP status of the Bedrock response is used as it is, with only the error code name added to the message (`Bedrock request failed with HTTP <code> (<ErrorCode>)`, never the provider's message text, which can echo the input): 429 (throttling) and 408 (model timeout) are retryable by the existing rule, 5xx are retryable, 400 and 403 are deterministic and stop retrying. A read or connect timeout (`Failed to connect to Bedrock: <ExceptionClass>`) has no status and is retryable. 424 (model error) is deterministic under the existing rule; revisit once seen in practice.
- **Data residency:** a cross-region inference profile id (for example one starting `us.`) can send requests to other regions than `BEDROCK_REGION`. Choose deliberately.

## Files that change

| File | Change |
|---|---|
| `app/services/llm.py` | `llm_chat_completion`, `LlmProviderError`, `default_model()`; `openrouter_chat_completion` kept, now raising `LlmProviderError` with the same messages. |
| `app/services/llm_bedrock.py` | New. |
| `app/config.py`, `.env.example` | The settings above; startup validation. |
| `app/database/feedback_extraction_operations.py` | `resolve_llm_settings` uses `default_model()`; the default `llm_function`; `sanitize_llm_error` prefers `.status` and reports a provider error as `RuntimeError`. |
| `app/temporal/pii_and_abusive_activity.py`, `story_rating_activity.py`, `environment_activity.py`, `thematic_activity.py`, `statement_category_activity.py` | Call `llm_chat_completion`; use `default_model()`. |
| `tools/run_feedback_extraction.py` | Only its docstring and the `--model` help text (it already goes through the engine's default function). |
| `thematic_analysis/thematic_analysis.py` | Existing bug fixed in passing: line ~244 treats the `(text, usage)` tuple as text. |
| Docs | `README.md`, `app/temporal/README.md`, `docs/feedback-extraction-and-dots-queries.md` (mentions `openrouter_chat_completion` and `OPENROUTER_*`). |
| Tests | New tests below; the few that patch a call-site name (for example `test_hf_thematic.py`) get the new name. `tests/conftest.py` pins `LLM_PROVIDER=openrouter` and an empty `LLM_MODEL` in its `TEST_ENVIRONMENT` table, so a developer's `.env` that selects Bedrock cannot change the suite. Register the cases in `tests/TEST_CASES.csv` (module "LLM provider"). |

No database change, no schema change, no new tables.

## Phasing

1. **Baseline.** Before touching code, run the suite on a clean `release-1.4.0` and record the passing and failing sets. Measured 2026-12-10 on a clean `release-1.4.0` with Python 3.12 and a real Postgres (`FEEDBACK_TEST_DATABASE_URL`): **2967 passed, 0 failed, 0 skipped**, command as in the README (`--ignore=tests/unit_testing.py --ignore=tests/test_hf_thematic.py`). The suite needs Python 3.10 or newer: the repo's pinned 3.9 environment cannot import `app.services.storage` (`str | None`). `requirements-prod.txt` pins `numpy<2`, so `pyarrow<18` is needed with it (a newer pyarrow refuses numpy 1.x at import).
2. **Seam, no behaviour change.** Dispatcher, error type, `default_model()`, call sites, `sanitize_llm_error`. Exit check: the same tests pass and fail as in the baseline; every existing model name is unchanged, so behaviour is identical.
3. **Bedrock backend and settings.** Backend, settings, startup validation, `.env.example`, docs. Unit-tested with botocore's `Stubber`; no network.
4. **Live verification on dev, outside the code.** (a) One real Bedrock call with a fixed, non-sensitive prompt through the dispatcher: latency, tokens, answer length. (b) One real OpenRouter call, to confirm nothing regressed. (c) If the Bedrock model differs from the one used before, a small fixed set of synthetic cases per step type, run from a scratch script that is not committed, outputs compared by eye. Size: about 10 synthetic cases per step type, at most about 30 Bedrock calls in total, no real respondent data (approved, Decision 11). Candidate model ids: Decision 8.
5. **Rollout.** Dev, then QA, then production, each by env only: `LLM_PROVIDER=bedrock`, `LLM_MODEL=<Bedrock model id>`, the `BEDROCK_*` settings, and any `llm_model` in `PROCESS_CONFIG_*` set to a Bedrock id or removed. **Before each switch, check the stored extraction configs and the process steps for a model override**: an OpenRouter slug that survives there is sent to Bedrock and fails with a 400. Rollback is the reverse env change and a restart.

## Tests (phases 2 and 3)

- `default_model()`: `LLM_MODEL` wins, empty falls back to `OPENROUTER_MODEL`.
- Dispatcher: routes by `LLM_PROVIDER`; honours a patched `openrouter_chat_completion`; the model and the three keyword values arrive unchanged.
- Settings: unknown provider, missing region, half a key pair, empty model: each rejected with the variable named; defaults load without any Bedrock variable.
- Settings: Bedrock without the key pair is refused (the S3 `AWS_*` values are no fallback); OpenRouter-style names are refused in `LLM_MODEL` and in a step (naming the step), while Bedrock ids and ARNs load.
- Bedrock backend, credentials: without the key pair no client is created and the call is refused (401); a real boto3 client signs with the `BEDROCK_*` keys even when `AWS_*` variables are set in the process environment.
- Bedrock backend (Stubber): one text block; several joined; reasoning block ignored; empty or `max_tokens` with no text raises; usage mapping; 429, 408, 503, 400, 403 map to the right status; a timeout has none; no prompt text and no provider message in any exception or log.
- `sanitize_llm_error` and `classify_failure` with `LlmProviderError`: 429/408/5xx retryable, 400/403 not; an old-style `HTTP nnn` message still works.
- The existing LLM logging tests keep passing for the OpenRouter provider.

## Out of scope

- Selecting the provider in the database, per tenant, per step or at runtime (Decision 2).
- Failover between providers, model aliases, a model-name prefix.
- Any quality comparison or gating logic in the application (Decision 4).
- Streaming, tool calling, JSON mode: the pipeline uses none of them.
- Bedrock cost tracking: billing is monthly in AWS; tokens are already in `llm_logs`, so a cost report can be built from them later.
- Renaming `OPENROUTER_API_KEY`, `OPENROUTER_BASE_URL`; they stay OpenRouter-only settings.
- An AI-Service or in-house provider (Decision 6).

## Risks

- **The Bedrock model id and Converse support are unverified.** The candidates are in Decision 8. If the model does not support Converse (or only the `bedrock-mantle` id works), the backend would need the model's native invoke format or another client; found at Phase 4 (a) with one call.
- **A reasoning model and `max_tokens`.** Thinking tokens count against the limit (2048 by default); the backend treats "no text" as an error rather than returning an empty answer.
- **Throttling.** New Bedrock accounts often start with low quotas; a 429 makes Temporal back off, but sustained volume may need a quota increase.
- **A different model changes results.** Checked by hand in Phase 4 (c); results are traceable afterwards because `llm_logs.model_name` stores the model of every call.
- **A stale model name after a switch** (Phase 5): the check before each switch above.

## Open items

Resolved with the user on 2026-12-10 (now Decisions 7 to 11): the candidate Bedrock model ids, that QA and production name OpenRouter models in `PROCESS_CONFIG_*` and must be updated on the switch, the credential form (region, access key, secret, no session token) and the size of the Phase 4 trial.

Still open:

1. A side-by-side with the OpenRouter answers of the same model was not done (it needs real OpenRouter calls; the standing cost rule says at most 1 or 2 and to ask first). The check above judged Bedrock against known answers instead.
2. The values of `BEDROCK_REGION` and the credentials live only in the user's own `.env`; they are not recorded anywhere in the repository.
