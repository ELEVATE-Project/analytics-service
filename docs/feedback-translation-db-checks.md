# Google Forms upload and translation: what to check in the database

Database: `analytics_db_02` (from `.env`, local, development). Loaded on 2026-12-04 with three samples, through the real upload service
(file check, delta, event build, schema validation), then the consumer's database function, then the `feedback_translation` step with real
Bhashini (through the in-process client, which was removed on 2026-12-29; its meta_data shape is described in the check on `meta_data.translation`). Not exercised: the Kafka consumer (its validation still rejects Google Forms events until the one-line fix is approved),
Temporal, and the metadata extraction (no LLM was called, so `llm_logs`, `feedback_extracted_data`, `pii_detected` and
`submissions.state/district` are empty on purpose).

Samples (copies are in the scratchpad, `upload_run/samples/`):

| csv_uploads id | File | Rows | Expected result |
|---|---|---|---|
| 1 | V1 Youth (Kannada), native headers | 14 | 14 new |
| 2 | V2 Parent, whole sheet | 366 | 366 new |
| 3 | V2 Educator sample (30 English + 20 non-English rows) | 50 | 49 new, 1 collapsed duplicate |
| 4 | V2 Parent again, BEFORE ingestion (my probe) | 366 | 366 pushed but never ingested: ignore or delete this row |
| 5 | V2 Parent again, AFTER ingestion | 366 | 0 new, 366 already stored, 0 pushed |

Expected totals: 429 submissions, 429 feedback_submissions, 11,788 feedbacks (5,894 question rows + 5,894 answer rows).

Every query below is read-only. Replace nothing; paste as is.

## 1. Uploads and delta

```sql
select id, file_name, status, meta_data->>'rows_read' rows_read, meta_data->>'responses_new' new,
       meta_data->>'responses_already_stored' already_stored, meta_data->>'collapsed_duplicates' collapsed,
       meta_data->>'rows_pushed' pushed, meta_data->>'sessions_skipped' skipped
from csv_uploads order by id;
```
Check: the table above. Row 5 proves a re-upload creates nothing.

## 2. Counts and identity

```sql
select session_type, questionnaire_version, count(*) n,
       min(length(source_ref)) min_ref, max(length(source_ref)) max_ref,
       count(*) filter (where source_ref ~ ':') refs_with_colon,
       count(*) filter (where source_ref !~ '^[0-9a-f]{64}$') refs_not_hex64
from feedback_submissions group by 1, 2 order by 1;
```
Check: Educator_Voice V2 = 49, Parent_Voice V2 = 366, Youth_Voice V1 = 14; `source_ref` is a 64-character hex hash, never with a colon (no timestamp inside).

```sql
select count(*) filter (where submission_id <> session_id) ids_differ, count(*) total from submissions;
```
Check: `ids_differ` = 0 (a Google Forms response has one id for submission and session).

## 3. Message rows (the part you asked about: message vs translated_message)

```sql
select count(*) filter (where parent_id is null) question_rows,
       count(*) filter (where parent_id is not null) answer_rows,
       count(*) filter (where parent_id is null and translated_message is not null) question_rows_with_translation,
       count(*) filter (where parent_id is not null and translated_message is not null) answer_rows_translated,
       count(*) filter (where btrim(message) = '') empty_messages
from feedbacks;
```
Check: 5,894 / 5,894 / **at most 14 x 18 = 252** (one per non-blank answer) for the Kannada-header V1 Youth sample, 0 for the English-header sheets / 536 / 0 (an earlier load,
before native headers were kept, showed 0). A question row has `translated_message` only when its CSV header holds a letter of another script (native, bilingual or mixed): `message` is then that header and `translated_message` the config's English question text (set at ingestion, never sent to the translation service).
Among answers, only those that were not English have `translated_message`.

```sql
select q.question_key, q.message as question_text, count(*)
from feedbacks q join feedback_submissions fs using (submission_id, tenant_code)
where q.parent_id is null and fs.session_type = 'Youth_Voice'
group by 1, 2 order by 1;
```
Check: the 18 questions of the V1 Youth form; `question_text` shows the Kannada header and add `q.translated_message` to see the config English beside it.

## 4. The translations themselves (read these with your own eyes)

Original beside English, per language (change `'kn'` to `'hi'`, `'mr'`, `'te'`, `'or'`):

```sql
select fs.session_type, fs.language, a.question_key, a.message as original, a.translated_message as english
from feedbacks a join feedback_submissions fs using (submission_id, tenant_code)
where a.parent_id is not null and a.translated_message is not null and fs.language = 'kn'
order by random() limit 40;
```
Check: the English is a faithful translation; a meaning-changing error is a defect to report (language, question_key, original).

Option labels (gender, yes/no, income band, school type...): each native label must always map to the same English.

```sql
select a.message as original, a.translated_message as english, count(*) n
from feedbacks a
where a.parent_id is not null and a.translated_message is not null and length(a.message) <= 40
group by 1, 2 order by 3 desc limit 60;
```
Check: no label appears with two different English values; labels like No / Yes / Male / Female are clean. The option dictionary in the
config is machine-translated and still needs a native-speaker review.

States and districts in native script:

```sql
select fs.language, a.question_key, a.message as original, a.translated_message as english, count(*) n
from feedbacks a join feedback_submissions fs using (submission_id, tenant_code)
where a.question_key in ('STATE_IDENTIFICATION', 'DISTRICT_IDENTIFICATION')
  and a.parent_id is not null and a.translated_message is not null
group by 1, 2, 3, 4 order by 5 desc;
```
Check: clean place names (states translated, districts transliterated and title-cased); 3 state answers are flagged `needs_review`
because the output did not look like a name: compare with query 5.

## 5. What the step flagged for a person to look at

```sql
select fs.session_type, c.value->>'kind' kind, c.value->>'status' status, a.question_key,
       a.message as original, a.translated_message as english
from feedback_submissions fs
join lateral jsonb_each(fs.meta_data->'translation'->'cells') c on true
join feedbacks a on a.submission_id = fs.submission_id and a.tenant_code = fs.tenant_code and a.sequence = c.key::int
where c.value->>'status' in ('needs_review', 'skipped')
order by 3, 2, 1;
```
Check: expected 3 `native_location` needs_review, 5 `romanized_weak` needs_review (a converted guess, check the English), 1 `romanized_weak`
skipped (it was English), 24 `romanized_unknown` skipped (Romanized text whose language could not be told; left untranslated on purpose).
Decide whether the 24 matter.

Summary of every answer by how it was handled:

```sql
select c.value->>'kind' kind, c.value->>'status' status, c.value->>'method' method, count(*)
from feedback_submissions fs, jsonb_each(fs.meta_data->'translation'->'cells') c
group by 1, 2, 3 order by 4 desc;
```
Expected: english 5,333; dictionary 149; native 222; romanized_strong 94; native_location 52; mixed 14; the rest are the flagged cells above.

## 6. The step's own record

```sql
select session_type, meta_data->'translation'->>'status' status, meta_data->'translation'->>'attempts' attempts, count(*)
from feedback_submissions group by 1, 2, 3 order by 1;
```
Check: every submission `success`, attempts 1 (429 rows, none failed).

```sql
select submission_id, jsonb_pretty(meta_data->'translation') from feedback_submissions
where meta_data->'translation'->'cells' is not null and language = 'hi' limit 1;
```
Check: the shape: service, translation_provider, translation_model, transliteration_provider, transliteration_model, glossary, run_at,
attempts, status, and per answer sequence: kind, method, src, status. For a current run `service` = `taas`, the providers are `bhashini`,
`translation_model` = `bhashini/bodhan/Indic-trans-v4` and `transliteration_model` = `ai4bharat/indicxlit--cpu-fsv2` (the values of the
config's `translation` block at the time of the run; the code holds no model id). Rows written by the run of 2026-12-04 (in-process client) have
`service` = `bhashini` and no provider or glossary keys; they are history and are not rewritten. No respondent text is stored there (the text stays in `feedbacks`). Other keys of `meta_data` are untouched.

## 7. Languages and dates

```sql
select session_type, language, count(*) from feedback_submissions group by 1, 2 order by 1, 3 desc;
```
Check against the sheets: Parent en 351 / hi 11 / kn 2 / te 1 / or 1; Educator sample en 28 / hi 14 / mr 4 / kn 3; Youth Kannada kn 14.

```sql
select fs.session_type, count(*) n,
       count(*) filter (where s.submission_date >= now() - interval '1 day') load_time_dates,
       count(*) filter (where s.submission_date <  now() - interval '1 day') sheet_dates,
       min(s.submission_date at time zone 'Asia/Kolkata') min_ist, max(s.submission_date at time zone 'Asia/Kolkata') max_ist
from submissions s join feedback_submissions fs using (submission_id, tenant_code) group by 1 order by 1;
```
Check: Parent has **167** responses whose sheet timestamp was blank: they carry the load time (today) in `submission_date`, 199 carry the
sheet date. The V2 sheets hold a date only, stored as that date at 00:00 IST (18:30 UTC of the previous day): look at the `_ist` columns.
Decide whether the load-time fallback for blank timestamps is acceptable for dashboards.

## 8. Intentionally empty (extraction was not run)

```sql
select (select count(*) from llm_logs) llm_logs, (select count(*) from feedback_extracted_data) extracted_rows,
       (select count(*) from feedback_submissions where pii_detected is not null) pii_decided,
       (select count(*) from submissions where state is not null or district is not null) with_geography;
```
Check: all 0. They fill when the metadata extraction runs (needs real LLM calls, so ask before doing it).

## 9. Config rows the upload used

```sql
select cf.session_type, v.is_active, v.config->'process_steps' steps,
       v.config->'translation'->>'max_attempts' max_attempts,
       v.config->'translation'->>'service' service,
       v.config->'translation'->'translation'->>'model' translation_model,
       v.config->'translation'->'transliteration'->>'model' transliteration_model,
       v.config->'ingestion_schema'->'create'->'required' ? 'data.submissionDate' submission_date_required
from config cf join config_version v on v.config_id = cf.id
where cf.config_type = 'feedback_upload' and cf.config_source = 'google_forms' order by 1;
```
Check: 4 rows (Educator, General Public, Parent, Youth), steps = translation then extraction, `max_attempts` 3, `service` `taas`,
`translation_model` `bhashini/bodhan/Indic-trans-v4`, `transliteration_model` `ai4bharat/indicxlit--cpu-fsv2` (service and both task objects are
required; a row without `service`, with `bhashini`, or with the old `*_model` keys means the config is not the current seed and the
step will fail it), `submission_date_required` false.

## Known gaps, not defects of this run
- The consumer path (`process_message`) was bypassed: events were captured instead of published to Kafka and ingested through the same
  database function the consumer ends in.
- A Kannada or Hindi reader has not reviewed the English; Romanized text of unknown language (24 answers here) is left as is.
- `submissions.state/district` stay empty until extraction runs.
