# Feedback extraction: fields, bands and prompts per persona

Written for: product (who confirms the bands) and the engineer who operates the extraction step.

Each persona has its own extraction config (the DOTS metadata columns of its export) and its own prompt, both stored as data in the database. **Where the bands live:** the fields, category lists and `prompt_name` of each persona are in the block `-- CONFIG feedback_extraction any <session_type>` of `seed_config.sql` (repo root); the live truth is the `config_version` row. The category lists are the data team's finalised lists (the "DATA team finalised categories/bands" column of the 1MV dashboard requirements sheet), written in one normalised spelling.

**What `feedback_extracted_data.value` holds.** A value is never empty. It is one of the field's categories, the label of its band (age and income are bands), or one of the labels the engine writes itself:

| `status` | `value` | When |
|---|---|---|
| `extracted` | a category / band label | the respondent answered and it maps (also `Prefer not to say`, `Others`, `Outside India` ...) |
| `unmapped` | the category (`Unmapped`, `Invalid response`, `Unclear`) the model chose, or the field's fallback (`Unmapped` if the field has it, else `Others`, else the field's `not_answered_label`, else `Invalid response`) | answered but needs a person's look; the respondent's words are in `raw_value` |
| `not_provided` | `Not answered`, or the field's `not_answered_label` (`Not specified`) | the question applies but there is no answer (skipped, or the session ended first) |
| `not_applicable` | `N/A`, or the field's `not_applicable_label` (`Not specified`) | the question does not exist in the session's questionnaire version (`versions`), or an earlier answer makes it moot (`applies_when`) |

`value_list` always lists the individual labels (one for a single-value field); a **multi** field (`multi`) can hold several, written in the config's order joined by `, ` in `value` (for example `Studying, Working`) and listed in `value_list` (count categories with `value_list`). Labels use sentence case (`Prefer not to say`, `Invalid response`, `Others`, `Not sure`), proper nouns keep their capitals, money and age bands use symbols (`< 12`, `≥ 12 and < 16`, `≥ ₹83,000`). The engine's `Not answered` and `N/A` are never listed in a config's categories.

Other config keys of a field: `aliases` (other spellings of a category, mapped by the code after the model answered: every spelling of Delhi, Orissa, Pondicherry ...), `bands` (a number stored as the label of the band that holds it; the number stays in `raw_value`), `versions` (the questionnaire versions that ask it; the others get `N/A` without asking the model), `applies_when` (`{"field": <an earlier field>, "in": [values], "if_answered_in": [values]}`; any other answer there makes it `N/A`; an `if_answered_in` value makes the field apply only when the respondent answered it, so no answer is `N/A` and not `Not answered`), `not_answered_label` (one of the field's own categories, written instead of `Not answered` for a skipped question and used as the fallback of a field without `Others`: the fields of the category update fold Prefer not to say, Invalid response, Not sure, Unclear and Not answered into one `Not specified`), `not_applicable_label` (one of the field's own categories, written instead of `N/A` when the field does not apply; the status stays `not_applicable`, so a report can still tell it apart: the Youth current_activity_status, education_level, course_details and institution_type store `Not specified` for every non-answer), `sensitive` (filled only when the respondent states it explicitly, `raw_value` not stored), `combines` (single-value category fields: `{category: [[category, category], ...]}`; a model answer given as a list of exactly one of these sets is stored as that category, for example Studying + Working is Studying and working; a list of one category is that category; any other list is `unmapped` with the words in `raw_value`, never a failed session), `allowed_by` (`{"field": <an earlier field>, "values": {<its value>: [categories of this field]}}`; with one of those earlier values, any other category of this field is stored `unmapped` with the fallback label and the model's answer in `raw_value`: `course_details` per `education_level`).

Configs: `prompt_name` in each config names the persona's prompt exactly:

| Persona (`session_type`) | `prompt_name` (prompts.name, analysis_type `feedback_metadata_extraction`) |
|---|---|
| Youth (`Youth_Voice`) | `Feedback Metadata Extraction - Youth` |
| General Public (`General_Public_Voice`) | `Feedback Metadata Extraction - General Public` |
| Parent (`Parent_Voice`) | `Feedback Metadata Extraction - Parent` |
| Educator (`Educator_Voice`) | `Feedback Metadata Extraction - Educator` |

`prompt_name` is required in every extraction config. The program-neutral prompt `Feedback Metadata Extraction` stays seeded only as a TEMPLATE to copy for a new program; no config falls back to it.

## Shared across personas

- **`state`**: the 28 states and 8 union territories (`Delhi` is the one name; New Delhi, NCT, NCT of Delhi, Delhi NCR, Delhi/NCR and NCR are `other_names` of the shared state list, config `state_list`), plus `Prefer not to say`, `Unmapped` (a direction, a region, a city, or a district name used in several states with no state given), `Invalid response`, `Outside India`. `Delhi/NCR` or `NCR` is decided with the place named: Noida, Greater Noida and Ghaziabad give Uttar Pradesh, Gurugram and Faridabad give Haryana, a Delhi place (or none) gives Delhi. When the respondent names no state but names a district, or the city they live in, that belongs to exactly one state, the state is derived and the justification says so. A place outside India is `Outside India` for the state AND the district. Both are copied to `submissions.state` / `district` when valid (config `copy_to_submission`; special answers leave NULL, a district needs a valid state), see `docs/feedback-extraction-and-dots-queries.md` section 3.
- **`district`**: a name of the official LGD district list or one of the special answers `Prefer not to say`, `Unmapped`, `Invalid response`, `Outside India`. The model is sent the list (every state with its districts) and picks one name; the code checks that name against the list of the respondent's state and saves the official name, or `Unmapped` when it is not a district of that state (config `district_list`, see "State and district lists" in `docs/feedback-extraction-and-dots-queries.md`).
- **`gender`** (Youth, General Public, Educator; `child_gender` for Parent, multi): `Male`, `Female`, `Others`, `Prefer not to say`, `Invalid response`, `Unsure / don't know`.
- **`age`** (Youth, General Public): a number (decimals such as 15.5 are valid) stored as a band label; the stated number is `raw_value`. Special answers `Prefer not to say`, `Unclear`, `Invalid response`; a number outside 0 to 150 is `Invalid response` (150 is the largest valid age, the same as the bot). Rows of respondents below 12 are recorded like any other; excluding them from a dashboard or a DOTS export is the job of the export query. Youth respondents above 25 are kept and sent for analysis.
- **Flagged sessions** (`pii_detected` TRUE) keep everything that was extracted. The extraction reads the ORIGINAL text, so `raw_value` and `justification` hold the respondent's own words: they are INTERNAL ONLY (never export them). What may be shared is `value` / `value_list` and the masked copy in `meta_data.extraction.masking`.
- **No answer**: `NA`, `idk`, `don't know`, `skip`, `none`, `nothing` are `Not answered` (the model returns null; if it copies the word into `value`, the code maps it to `Not answered` too).

## Youth (`Youth_Voice`, DOTS: 12 columns)

| Field | Kind | Categories / bands | Flags |
|---|---|---|---|
| `gender` | category | Male; Female; Others; Prefer not to say; Invalid response; Unsure / don't know |  |
| `age` | integer | < 12; ≥ 12 and < 16; ≥ 16 and < 22; ≥ 22 and < 26; ≥ 26 and < 30; ≥ 30 and < 35; ≥ 35 and < 40; ≥ 40 and < 45; ≥ 45 and < 50; ≥ 50 and < 55; ≥ 55 and < 60; ≥ 60 | special: Prefer not to say; Unclear; Invalid response |  |
| `state` | category | the 36 states and union territories | special: Prefer not to say; Unmapped; Invalid response; Outside India |  |
| `district` | category | a name of the district list | special: Prefer not to say; Unmapped; Invalid response; Outside India |  |
| `current_activity_status` | category | Studying; Working; Self-employed; Looking for work/unemployed; Neither studying nor working; Studying and working; Others; Not specified | one value (a student who works or runs a business is Studying and working; a model list Studying + Working or Studying + Self-employed is stored as Studying and working); Not specified (also a skipped question: `not_answered_label`; a question that does not apply is stored as Not specified with status `not_applicable`: `not_applicable_label`) |
| `education_level` | category | Grade 6 to 10; Grade 11 to 12; Skill programs; Undergraduate studies; Postgraduate studies; Others; Not specified | N/A unless current_activity_status is Studying or Studying and working, or Neither studying nor working with an answer about education: a named dropout ("BA dropout") is the last completed level, Grade 11 to 12; a bare "I dropped out" is Not specified; nothing said about education is N/A; Not specified (also a skipped question: `not_answered_label`; a question that does not apply is stored as Not specified with status `not_applicable`: `not_applicable_label`) |
| `course_details` | category | per education_level: Grade 11 to 12: Science; Commerce; Arts/humanities; Skill programs; Others. Skill programs: Electrical or Electronics; Mechanical or Manufacturing; Automobile or Transport; Civil or Construction; Computer or IT; Healthcare; Beauty; Hospitality; Others. Undergraduate studies and Postgraduate studies: Engineering & Technology; Pure & Applied Sciences; Medicine & Healthcare; Commerce, Business & Management; Arts, Humanities & Social Sciences; Law & Public Policy; Creative Arts, Design & Media; Hospitality & Aviation; Skill programs; Others. Every level: Not specified | checked against education_level (`allowed_by`): a course of another level is `unmapped`; N/A unless education_level is Grade 11 to 12, Skill programs, Undergraduate studies or Postgraduate studies; Not specified (also a skipped question: `not_answered_label`; a question that does not apply is stored as Not specified with status `not_applicable`: `not_applicable_label`) |
| `institution_type` | category | Government; Private; Government-aided; Others; Not specified | a college answer is valid and maps to its type (a government college is Government); Not sure, Prefer not to say and Invalid response are Not specified (`aliases`); Not specified (also a skipped question: `not_answered_label`, and never N/A: `not_applicable_label`) |
| `monthly_household_income` | category | Zero income / no income; < ₹25,000; ≥ ₹25,000 and < ₹66,000; ≥ ₹66,000 and < ₹83,000; ≥ ₹83,000; Don't know; Prefer not to say; Invalid response; Unclear | every version: V1 asked the income per year, so a yearly answer is divided by 12 before the band is picked |
| `disability` | category | Yes; No; Prefer not to say; Invalid response | sensitive |
| `disability_type` | category | Physical disability; Intellectual disability; Others; Prefer not to say; Invalid response | sensitive; multi; N/A unless disability is Yes |

## General Public (`General_Public_Voice`, DOTS: 5 columns)

| Field | Kind | Categories / bands | Flags |
|---|---|---|---|
| `gender` | category | Male; Female; Others; Prefer not to say; Invalid response; Unsure / don't know |  |
| `age` | integer | < 12; ≥ 12 and < 26; ≥ 26 and < 36; ≥ 36 and < 46; ≥ 46 and < 60; ≥ 60 | special: Prefer not to say; Unclear; Invalid response |  |
| `state` | category | the 36 states and union territories | special: Prefer not to say; Unmapped; Invalid response; Outside India |  |
| `district` | category | a name of the district list | special: Prefer not to say; Unmapped; Invalid response; Outside India |  |
| `occupation` | category | Working; Self-employed; Homemaker; Not currently working; Not specified | the occupation status (not the sector); studying is Not currently working; Not specified (also a skipped question: `not_answered_label`) |

## Parent (`Parent_Voice`, DOTS: 9 columns; `child_grade` was removed with the Children by Class/Grade metric; `child_*`, `disability*`, `school_type` are about the CHILD, `parent_*` about the respondent)

| Field | Kind | Categories / bands | Flags |
|---|---|---|---|
| `state` | category | the 36 states and union territories | special: Prefer not to say; Unmapped; Invalid response; Outside India |  |
| `district` | category | a name of the district list | special: Prefer not to say; Unmapped; Invalid response; Outside India |  |
| `child_gender` | category | Male; Female; Others; Prefer not to say; Invalid response; Unsure / don't know | multi |
| `disability` | category | Yes; No; Prefer not to say; Invalid response | sensitive |
| `disability_type` | category | Physical disability; Intellectual disability; Others; Prefer not to say; Invalid response | sensitive; multi; N/A unless disability is Yes |
| `respondent_relationship` | category | Mother; Father; Guardian; Not specified | any other relative or a bare 'parent' is Guardian; Not specified (also a skipped question: `not_answered_label`) |
| `school_type` | category | Government; Private; Government-aided; Others; Not specified | multi (children in different kinds of school); a board or an international school is Others; a college answer maps to its type; Not specified (also a skipped question: `not_answered_label`) |
| `parent_education` | category | Yes; No; Prefer not to say; Invalid response |  |
| `parent_education_level` | category | Pre-primary; Primary (classes 1-5); Middle (classes 6-8); High school (classes 9-12); Undergraduate; Postgraduate; Skill programs; Others; Did not go to school; Not specified | the highest level COMPLETED (a BA dropout is High school); a polytechnic diploma is Skill programs; a PhD is Others; Prefer not to say, Invalid response and Unsure / don't know are Not specified (`aliases`); Not specified (also a skipped question: `not_answered_label`) |

## Educator (`Educator_Voice`, DOTS: 5 columns)

| Field | Kind | Categories / bands | Flags |
|---|---|---|---|
| `state` | category | the 36 states and union territories | special: Prefer not to say; Unmapped; Invalid response; Outside India |  |
| `district` | category | a name of the district list | special: Prefer not to say; Unmapped; Invalid response; Outside India |  |
| `gender` | category | Male; Female; Others; Prefer not to say; Invalid response; Unsure / don't know |  |
| `institution_type` | category | Government; Private; Government-aided; Others; Not specified | Not specified (also a skipped question: `not_answered_label`) |
| `teaching_level` | category | Pre-primary; Primary (classes 1-5); Middle (classes 6-8); High school (classes 9-12); Undergraduate; Postgraduate; Skill programs; Others; Prefer not to say; Invalid response | multi; College in the dashboard is Undergraduate + Postgraduate only; doctoral programmes and tuitions are Others |

## Changing a band or a field (or a prompt) without a deploy

Seeds never overwrite: `seed_config.sql` inserts a config's version 1 only while that config has no version at all, and only `ON CONFLICT DO NOTHING`. A change to a running database is a new version row; every extracted row records the `config_version_id` and `prompt_version_id` it used, and rollback is re-activating the older version. Two places, two purposes:

- **a running database (any environment, no deploy):** the SQL recipe below writes a new `config_version`;
- **what a fresh database starts with:** edit the JSON of the persona's block in `seed_config.sql` (a diff of the file reads like a diff of the bands) and ship it with the next release. It does nothing to a database that is already seeded, so also apply the recipe there (next section).

**A new config version** (take the current JSON from `python tools/run_feedback_extraction.py show-config --session-type Youth_Voice`, edit it, keep it valid: a `guidance` key for a band you removed is rejected; the `llm` block of the active version is an operator setting, keep it in the new JSON):

```sql
BEGIN;
SELECT id FROM config WHERE config_type = 'feedback_extraction' AND session_type = 'Youth_Voice' FOR UPDATE;  -- lock first
UPDATE config_version SET is_active = FALSE, updated_at = now()
WHERE config_id = '<config id>' AND is_active;
INSERT INTO config_version (config_id, version, is_active, config, created_by, change_note)
SELECT config_id, max(version) + 1, TRUE, '<edited JSON>'::jsonb, 'your name', 'what changed and why'
FROM config_version WHERE config_id = '<config id>' GROUP BY config_id;
COMMIT;
```

**A new prompt version** of one persona's prompt (the name must be exactly the config's `prompt_name`; keep the safety and PII parts and the template variables `persona`, `fields`, `field_names`, `pii_types`, `output_format`, `conversation_id`, `conversation`):

```sql
BEGIN;
UPDATE prompt_version SET is_active = FALSE
WHERE is_active AND prompt_id = (SELECT id FROM prompts WHERE name = 'Feedback Metadata Extraction - Youth');
INSERT INTO prompt_version (prompt_id, version, system_prompt, user_prompt, is_active, change_note)
SELECT id, (SELECT coalesce(max(version), 0) + 1 FROM prompt_version WHERE prompt_id = prompts.id),
       '<system prompt>', '<user prompt>', TRUE, 'what changed and why'
FROM prompts WHERE name = 'Feedback Metadata Extraction - Youth';
COMMIT;
```

**To point a persona at a different prompt**, add a new prompt row (`INSERT INTO prompts (name, analysis_type) VALUES ('<name>', 'feedback_metadata_extraction')` plus its version 1) and put the exact name in a new config version's `prompt_name`. A `prompt_name` that does not resolve fails loudly; there is no silent fallback to any other prompt.

After a band or prompt change, re-run the affected sessions (one real LLM call each): `python tools/run_feedback_extraction.py run --session-type Youth_Voice --tenant-code <tenant>` without `--only-unprocessed`. Try one or two first with `--limit 2`.

### Reprocessing stored sessions with the latest config

`migrate-scripts/reprocess_feedback_extraction.py` re-extracts stored sessions with the ACTIVE (latest) extraction config and prompt of each persona, using `tools/run_feedback_extraction.py` (called as a subprocess, one `run` per persona, every session: never `--only-unprocessed`, so sessions that were already extracted are extracted again and their rows overwritten). The personas are the ones given with `--session-type` (also `--session_type` or `--persona`; repeatable), or by default every persona that has an active extraction config. Before anything runs it checks that each persona has an active config and that the prompt the config names has an active version, and the report lists the config version and prompt version each persona will use. If one persona fails the check, nothing runs (exit code 2).

```bash
python migrate-scripts/reprocess_feedback_extraction.py --tenant-code mitra                                  # preflight only: no LLM call
python migrate-scripts/reprocess_feedback_extraction.py --tenant-code mitra --apply --limit 20 --dry-run     # a sample, nothing written
python migrate-scripts/reprocess_feedback_extraction.py --tenant-code mitra --apply --retry-failed           # everything
python migrate-scripts/reprocess_feedback_extraction.py --tenant-code mitra --apply --session-type Youth_Voice    # one persona
```

`--retry-failed` first sends every `failed` feedback session of the selected personas to `POST /v1/retry-step`, one session at a time, so its workflow status is set again by the normal path (the tool writes the extracted values but never changes a session's status; `--api-url`, `AUTH_TOKEN`); it is skipped with `--dry-run`. `--limit`, `--concurrency` and `--model` are passed to the tool. The report (the tool's aggregates only, no respondent text) is printed and written to `logs/reprocess_feedback_extraction_<UTC time>.json`; the exit code is 1 when a run, a session or a retry failed.

## How an existing database picks this up

A new database gets the persona configs and prompts at the first start (`seed_config.sql`, `seed_prompts.sql`). **An existing database keeps what it has**: the seed never overwrites, so a change made to `seed_config.sql` reaches it only through a new config version. (The old `run_feedback_extraction.py upgrade-config` command and the Python seed definitions it compared with are gone.) To bring one persona of an existing database to the content of the file:

1. copy the JSON between the dollar quotes of the block `-- CONFIG feedback_extraction any <session_type>` of `seed_config.sql` (or edit it first), and keep the active version's `llm` block in it if one was set;
2. run the recipe of the previous section with that JSON: it deactivates the active version (kept as history) and inserts the next version in one transaction. Dry run: `SELECT config = '<JSON>'::jsonb AS already_equal FROM config_version WHERE config_id = '<config id>' AND is_active;` tells whether anything would change;
3. make sure the prompt the config names (`prompt_name`) exists: the persona prompts arrive with the normal start (`seed_prompts.sql`, `ON CONFLICT DO NOTHING`), so apply a config only on a database whose application version includes them;
4. re-run the sessions you want re-extracted (`run` without `--only-unprocessed`; one real LLM call each).

The same applies to the two upload configs (`-- CONFIG feedback_upload mitra|google_forms <session_type>`): their settings can also be changed with `python tools/feedback_config.py set ...` (one key at a time, a new version each).
