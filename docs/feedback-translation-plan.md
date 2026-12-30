# Google Forms translation and transliteration: plan

Status: written 2026-12-01 as a plan; the step is built since. Note (2026-12-29): the in-process Bhashini client (`"service": "bhashini"`, the `*_model` keys, the `BHASHINI_*` settings) was REMOVED; the step calls only the TaaS service (`"service": "taas"`, see `docs/translation-service-plan.md`), and Bhashini is now just a provider behind TaaS. Where this text describes the in-process client it is history; section 5 describes the current config. Audience: engineers on the analytics service.
Related: `tools/translate_gforms_csv.py` (offline tool that already produced English copies (not yet reviewed by native speakers) of the V1 and V2
sheets), `docs/feedback-upload-plan.md`, `docs/feedback-metadata-extraction-plan.md`.

## 1. Goal

A Google Forms CSV can be uploaded as it is (any language, native or bilingual headers). Every answer that is not English gets an
English text in `feedbacks.translated_message`, produced by the translation service (TaaS, with Bhashini as one provider behind it), BEFORE PII masking and metadata extraction run. The original text
is never changed. Mitra uploads are not affected.

## 2. Decisions

| # | Question | Decision |
|---|---|---|
| 1 | Batch or per submission? | A per-submission step. Submissions are already processed as one child workflow each, fanned out in chunks of `BATCH_SIZE` (100) by `BatchProcessingWorkflow`, so the step is per submission and the chunking is the batch. Inside the step the TaaS calls are batched (one call per language and method). Most responses are English only (about 4% of the V2 rows are not), so for those the step ends without any network call. |
| 2 | `message` / `translated_message` for a form | Same meaning as Mitra, with "bot" read as "the form". Question rows hold the config's English question text; for a header with any non-Latin letters (native-only, bilingual or mixed) the CSV header is `message` and the config English is `translated_message` (set at ingestion, never sent to the translation service). See section 4. No schema change. |
| 3 | Stable ids | `submissionId` = `sessionId` is a uuid made only for a response whose natural key `source_ref` is not stored yet; a stored response is skipped (delta upload). CHANGE (decision 2026-12-03): `source_ref` is built from the respondent's answers ONLY, no timestamp. See section 3. Rule for this work: ids are made first, translation and extraction run after, and translation never feeds `source_ref`. |
| 3b | Translation cache table | Dropped. The stored `translated_message` of an immutable response is the durable record, and a finished step is skipped. Repeated option labels are handled by an option dictionary in the config (no API call) plus per-submission de-duplication. |
| 4 | Log table | Dropped. Per-answer facts go into `feedback_submissions.meta_data.translation`, like `meta_data.extraction`. The audit CSV is not part of the service: a reviewer's CSV is a SELECT over `feedbacks` (original and English side by side). |
| 5 | Process before translation? | No. Extraction waits for translation (same workflow, translation first). A failed translation fails the submission; the retry sweep re-runs the step. Cells that cannot be converted for a known reason are a finished state, not a failure (section 6). |
| 6 | "[English]" columns in the CSV | Not needed in v1. A Kannada-only CSV is matched through header aliases in the config (the question's English text comes from the config, the answer's English from Bhashini). An optional "[English]" column is a later extension for human-corrected translations. |

## 3. Ids: the natural key is the answers only

Why the timestamp goes: it is not reliable across the sheets (measured on the V1 and V2 files, 21 sheets, 3,498 responses).
- All four V2 sheets carry a DATE ONLY ("11/19/2026", no time): Educator 959, General Population 190, Youth 1,205 rows, and Parent
  199 date-only plus 167 empty.
- One V1 sheet (Youth 16-21 Broad) has no Timestamp column at all.
- The current config demands `%m/%d/%Y %H:%M:%S` and skips a response with a blank or non-matching timestamp, so every V2 row would be
  skipped today.

New rule:
- `source_ref` = SHA-256 over the sorted non-blank (`question_key`, normalised ORIGINAL answer) pairs of the response, nothing else
  (no timestamp, no form key, no language, no translation). The `question_key`s are part of the hash, so two personas cannot collide.
  Normalisation stays as `_normalise_answer` (whitespace collapsed and stripped).
- Same answers, same ids, on every upload and in every sheet; a different answer or a different set of answered questions is a new
  response. An English column or a translated sheet must never enter the hash, so the offline `... - translated.csv` sheets are NOT
  uploaded; the original sheets are, and the service translates.
- The timestamp, when present, only sets `submission_date` / `messageAt`. It becomes optional (section 7).
- Known effect: two respondents who give the same answers to every question are ONE response, and so are a double submit and a
  later re-send of the same answers. Measured on the existing sheets: 8 of 3,498 rows (Educator 4, Youth 3 + 1 in the English-launch
  sheet), all with 6 to 21 identical answers, same-day duplicates. The upload report already counts them (`collapsed_duplicates`
  inside one file, `already_stored` against the database).
- Dev has Google Forms rows keyed the old way (`<timestamp>:<hash>`): they would be loaded a second time after this change, so clear
  the dev Google Forms submissions before the first upload with the new key. Prod holds no Google Forms data yet (only Mitra).
- A re-upload of the same sheet skips stored responses; their translation is already stored and the step is not run again.

## 4. Message rows for a form

| Row | `parent_id` | `message` | `translated_message` |
|---|---|---|---|
| Question (the form speaks) | NULL | the config's English question text; when the CSV header holds any letter of another script (native-only, bilingual or mixed), that whole header instead (the original wording) | NULL; when `message` is the native header, the config's English question text (set at ingestion, not a translation result) |
| Answer (the respondent) | the question row | the answer exactly as typed or selected (native, Romanized or English) | English text when the answer is not English, else NULL |

- The extraction conversation already treats `parent_id IS NULL` as the Bot line and shows `message (English translation: ...)` for an
  answer, so prompts and extraction code need no change. Update the comment in `schema.sql` ("Mitra: ..." / bot) to say form or bot.
- `translated_message` stays NULL when no translation was needed (earlier decision: no copying of `message`).
- `feedbacks.language` stays one value per submission. Per-answer language is recorded in the meta_data below.

## 5. Config

Upload config (`feedback_upload`, source `google_forms`), new block, plus the step in `process_steps` before extraction:

```json
"translation": {
  "service": "taas",                                                                         // REQUIRED, no default; "taas" is the only value
  "translation":     {"provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4"},    // REQUIRED
  "transliteration": {"provider": "bhashini", "model": "ai4bharat/indicxlit--cpu-fsv2"},     // REQUIRED
  "glossary": "off",                                                                         // optional: "off" (default), "flag" or "replace"
  "location": {"state": "translate", "district": "transliterate"},   // keyed by question_key; comments are only for this document
  "option_dictionary": {"kn": {"ಇಲ್ಲ": "No"}, "hi": {"नहीं": "No"}},
  "romanized_weak": "convert_checked",
  "max_attempts": 3                                                   // 1 to 4 (the manual / sweep retry stops at retry_attempt < 5)
},
"language": {"default": "en", "column": "Language", "names": {"Hindi": "hi", "Kannada": "kn"}},   // adapter key, not part of "translation"
"process_steps": [{"name": "feedback_translation"}, {"name": "feedback_metadata_extraction"}]
```

- `service`, `translation` and `transliteration` are REQUIRED keys of the block: there is no service, provider or model id in the code and
  no default, so an empty block `{}`, a block without `service`, or one with `"service": "bhashini"` (the removed in-process client) is
  refused when the config is saved or loaded. The old `translation_model` / `transliteration_model` keys are not accepted any more.
  Each task is `{provider, model}`: letters, digits and `. _ / : + -` only (provider up to 50 characters, model up to 200); the format
  is checked, whether TaaS has such a model is only seen on a real run (the cells fail with a bad-request error). The step sends them
  to TaaS and records them in `meta_data.translation`, so a config change shows which model produced which translation. All other
  keys of the block are optional (their defaults apply).
- `question["headers"]` already accepts several headers per question: native headers are added there (taken from the audit of the
  offline run: 102 header matches, 6 to add by hand).
- `location` is keyed by the question's `question_key` (state, district), not by header text.
- `option_dictionary` is built from the reviewed audit pairs (gender, yes/no, income bands, school type...). A dictionary hit needs no API
  call and never changes. Everything else goes to TaaS.
- The credentials are environment settings, never in the config or database: `TAAS_URL`, `TAAS_TOKEN` (secret) and `TAAS_TENANT_ID`.
  The step fails fast, naming the missing ones, when a persona runs without them. Validation: `feedback_translation` must be listed
  before `feedback_metadata_extraction`.
- The submission id is sent to TaaS as `caller_trace_id`, so a submission can be followed into TaaS's request log.

  Where each setting lives: the service, the provider and model per task, and the glossary mode are in the persona's config (the
  `config` / `config_version` tables, so each change is a new version and a submission records what it ran with); only the address and the
  credentials of TaaS are environment settings.

  Romanized answers take ONE call (`/v1/transliterate-translate`, instead of a transliteration call and a translation call in a row) when
  the translation and the transliteration task run on the same provider; with two different providers the engine falls back to the two calls.

  `glossary` is the TaaS glossary mode. The corrections themselves (a native word, its right English term, the wrong words the model
  gives) are kept in TaaS per tenant, not in this config. `"flag"` stores the text as the model wrote it and finishes the answer as
  `needs_review`; `"replace"` swaps the wrong word for the recorded term. Both write a `glossary` marker (`flagged` / `corrected`,
  never the words) in the cell of that answer, and the run records the mode in `meta_data.translation.glossary`. For Romanized answers
  the entries are matched against the native-script spelling TaaS made.

## 6. The step, `feedback_translation`

Per submission, in this order:

1. Load the answer rows with no entry in `meta_data.translation.cells` or with status `failed`.
2. Classify each answer locally (rules ported from the tool; no API):
   - English Latin text: nothing to do, no cell entry beyond `english`.
   - KNOWN bilingual option "English/ native": the English part, no API (`bilingual_option`). Known: the native part is a label of
     the persona's `option_dictionary` (for that language) or one of the code's OPTION_OVERRIDES, and its English is the English part.
     A bilingual text that is not a known option is translated whole (nothing of the native part is dropped); to skip the call for
     an option of the form, add its native label to `option_dictionary`. A state / district answer keeps its English part by the
     shape alone.
   - Option found in the dictionary: use it (`dictionary`).
   - Native script or mixed: translate (source from the script; Hindi vs Marathi and Bengali vs Assamese from the `Language` column).
   - State / district in native script: translate / transliterate, then tidy-case.
   - Romanized Indic: Latin to native transliteration, then translation. Language from marker words, else the row's language. Weak
     signal: convert, and keep the original (no translation) when the result is nearly identical to it (it was English).
   - Romanized text whose language cannot be told: finished state `skipped_unknown_language`, listed for review.
3. Call TaaS with the config's `translation` / `transliteration` provider and model in batches (one call per language and method, texts de-duplicated inside the submission), with retries and backoff.
4. Write `translated_message` (`UPDATE ... WHERE translated_message IS NULL`, so a rerun cannot overwrite), then write
   `feedback_submissions.meta_data.translation`:

```json
{"service": "taas", "translation_provider": "bhashini", "translation_model": "bhashini/bodhan/Indic-trans-v4",
 "transliteration_provider": "bhashini", "transliteration_model": "ai4bharat/indicxlit--cpu-fsv2", "glossary": "off",
 "run_at": "...", "attempts": 1, "status": "success",
 "cells": {"4": {"kind": "native", "method": "translate", "src": "kn", "status": "ok"},
           "6": {"kind": "romanized_weak", "method": "romanized", "src": "te", "status": "needs_review"}}}
```

   Keys are answer sequences; no original text is repeated (it is in `feedbacks.message`).

Question rows are not touched by the step (they hold the config's English text, or the non-Latin-script header with the config's English beside it, from ingestion).

Failure and idempotency:
- Failed = TaaS (or its provider) unreachable, an error response, or an empty or malformed output after retries. The step fails, the workflow stops
  before PII masking and extraction, the submission is marked failed, and the existing retry sweep re-runs only the failed cells.
- After `max_attempts` runs the status is `translation_failed` and it needs a manual retry (no endless loop, and no extraction on
  untranslated text).
- `feedback_metadata_extraction` refuses a submission whose config lists the translation step and whose `meta_data.translation.status`
  is not `success` (guards a single-step retry).
- A translated cell is never translated again unless an operator forces it.

## 7. Upload-side changes (before the step)

1. `normalise_header` empties a header that is entirely native script (it cuts at the first foreign letter), so native aliases would
   collide on the key "". Keep the whole normalised text when the header has no Latin letter.
2. `source_ref` from the answers only (section 3): change `prepare_gforms_responses` (and its tests, which pin the
   `<timestamp>:<hash>` format).
3. Timestamp optional: `timestamp_column` becomes optional in the config; accepted formats gain the date-only `%m/%d/%Y`; a blank or
   missing timestamp no longer skips the response. Verified in `app/database/operations.py`: a feedback event without `submissionDate` is stored with
   `submission_date` = the time of processing (not NULL), so a blank timestamp would silently show the load time. Decision needed:
   keep that fallback and record `submission_date_source` ("sheet" / "date_only" / "load_time") in `meta_data`, or reject nothing but
   store NULL. A date-only value is read as that date at 00:00 in the config's fallback timezone.
   Which time the DOTS export shows for such a response (`created_at` is the load time) is a later question; exports are out of scope.
4. Read the language per response from a `Language` column when the config names one (V2), else script detection as today.
5. New forms: V2 forms for Youth, Parent, General Public and Educator (no Educator Google Forms config exists), `questionnaire_version`
   V2, and the native header aliases for the V1 forms.
6. Unmapped-header errors stay as they are. Later (optional): suggest the nearest form question for each unmapped native header
   (translate, align, list the match and its similarity); never accept it automatically.

## 8. Files to touch

- `app/services/translation/` (new): `taas.py` (async TaaS client; it replaced the in-process `bhashini.py` removed on 2026-12-29), `config.py` (the block's validation and parsing), `engine.py`, `classify.py` (script, bilingual,
  Romanized rules), `plan.py` (cells to calls, result to cell entries).
- `app/temporal/feedback_translation_activity.py` (new), registered in `app/temporal/worker.py`; a branch in
  `ConfigDrivenProcessingWorkflow` (`app/temporal/workflows.py`); the step name in `FEEDBACK_PROCESS_STEP_NAMES` and the
  ordering check, both in `app/services/feedback_config_validation.py`.
- `app/database/feedback_extraction_operations.py` or a new `feedback_translation_operations.py`: load rows, guarded update, meta_data merge.
- `app/api/services/feedback_gforms.py`: items in section 7.
- `app/config.py`: `TAAS_URL`, `TAAS_TOKEN`, `TAAS_TENANT_ID`, timeout, retries, batch size (the first plan had `BHASHINI_*` settings; removed). `docker-compose.yaml` is yours to edit.
- `seed_config.sql`: translation blocks, V2 and Educator forms, aliases (dev phase: keep the latest content as v1).

## 9. Tests (no test reads a `.md` file)

- classify: native, mixed, bilingual, dictionary hit, state vs district, Romanized strong / weak / unknown, emails never Romanized.
- TaaS client against a fake HTTP server: batching, retry, malformed output, 4xx not retried.
- step: English-only response makes no call; rerun does not change a stored translation; one failed cell leaves the rest done and the
  step failed; `translated_message` untouched when already set.
- ingestion: `source_ref` is identical for the same response with and without native headers; re-upload skips it.
- workflow: extraction is not called when translation fails; guard in the extraction activity.
- a golden file built from the reviewed audit pairs (option labels), so a model change shows up as a diff.

## 10. Rollout

| Phase | Work | Check |
|---|---|---|
| 0 | Reviewers go through the offline audit files (Kannada, Hindi; Telugu / Odia / Gujarati are few cells) | corrections feed the option dictionary |
| 1 | Section 7 upload changes (answers-only key, optional / date-only timestamp), V2 and Educator forms, aliases; clear the dev Google Forms rows | an original V1 Kannada sheet and a V2 sheet load in dev with all headers mapped, no response skipped for its timestamp, identical ids and zero new rows on re-upload |
| 2 | Client, classifier, step, workflow wiring, tests | unit and workflow tests green |
| 3 | Dev run on one small sheet (Parents Hindi or Youth Kannada) with the translation step only (no LLM extraction), compare with the offline output | same English as the offline tool for the same cells |
| 4 | QA, then the full V1 and V2 sheets with extraction (about 2 LLM calls per response, with your approval of the volume) | counts and failures reconcile as for Mitra |
| 5 | Prod | same |

DOTS export is not part of this work.

## 11. Risks and open points

- TaaS and provider (Bhashini) rate limits, latency and uptime are unknown. Control: `WORKER_MAX_CONCURRENT_ACTIVITIES`, a small per-call batch, retry
  with backoff, the daily retry sweep. Measure in phase 3.
- Odia, Telugu, Gujarati, Assamese and Tamil were tested on a handful of cells; Hindi and Kannada carry most of the data.
- Romanized text is heuristic (about 0.5% of cells are Romanized text of unknown language). A small LLM classification for only those
  cells is possible later; it needs approval and a cost limit.
- Bhashini output is lower case for transliteration and can read oddly for one-word answers; the dictionary and a short-label tidy
  step cover the known cases.
- Respondent text goes to TaaS and its provider (Bhashini, Google) before PII masking (approved by the product owner on 2026-11-30).
- Answers-only identity merges respondents with identical answers (about 0.2% of the current rows). If that ever matters, an
  occurrence counter inside one file could keep them apart, but it is order dependent and cannot work across partial re-uploads; it is
  deliberately not planned.
- V2 sheets give only a date; "time of response" is unknown for them and for 167 Parent rows.
- The answers-only key changes when the sheet owner edits a cell (a typo fix) or when a `question_key` / alias mapping changes: the
  response then loads again as a new one. Treat question keys and aliases as frozen once data is loaded, and tell the sheet owners.
- Outage recovery is slow: the retry sweep is a daily schedule (plus `POST /v1/retry-step/all` by hand), so a TaaS or provider outage delays the
  affected submissions by up to a day. A translation that reached `max_attempts` must be excluded from the sweep until retried by hand.
  Neither behaviour is verified yet.
- Not yet examined: how the V2 questionnaires map onto the extraction fields (V2 Youth has conditional questions, e.g. "Please specify";
  the V1 forms in `seed_config.sql` are the only form definitions that exist). This is the largest unknown in section 7 item 5.
- The English output of the offline run is spot-checked by me only; no Kannada, Hindi, Telugu or Odia reviewer has read it, and the
  Romanized detector was tuned on a few dozen samples with no labelled test set.
