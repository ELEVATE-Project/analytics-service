# Translation seed notes (seed_config.sql, Google Forms upload configs)

Written 2026-12-03 for `docs/feedback-translation-plan.md` sections 5 and 7. Note (2026-12-29): the in-process Bhashini client was removed; the seed's `translation` blocks now say `"service": "taas"` with `translation` / `transliteration` `{provider, model}` objects (Bhashini is the provider), as in `seed_config.sql`. The notes below that mention `"service": "bhashini"` or the `*_model` keys describe the earlier seed. Scope: the four `feedback_upload google_forms` blocks of
`seed_config.sql` (dev phase: the latest content is version 1, edited in place, no v2 rows). Nothing here was run against an LLM or a
network service. Native header text is copied from the offline audit files; no respondent answer is copied anywhere.

## 1. What the seed holds now

| Persona | Config id (google_forms) | Forms (questionnaire_version) | Questions |
|---|---|---|---|
| Youth | `957b809a-028a-4139-8455-881d24696eb7` (existing) | `youth_launch` (V1), `youth_v2` (V2) | 18, 23 |
| Parent | `34bd6a47-1f76-4760-bf45-bea23bea72be` (existing) | `parents_english_launch` (V1), `parent_v2` (V2) | 15, 15 |
| General Public | `6543fdb5-8d6e-4929-ae6e-576d7237f38a` (existing) | `general_public_english_launch` (V1), `general_public_v2` (V2) | 11, 10 |
| Educator | `89045df6-eaf9-44f5-8c6a-6500c393a7cf` (NEW, random uuid4 like the other upload configs; program `b09ca040-...`, session_type `Educator_Voice`, no bot id) | `educator_v2` (V2) | 11 |

Every config: `datetime.formats` = `["%m/%d/%Y %H:%M:%S", "%m/%d/%Y"]`; `language` = default `en`, `column` `Language`, `names` (Hindi, Kannada,
Marathi, Telugu, Odia, English), `script_detect` kn plus Devanagari -> hi, `detect_kinds` open; the `translation` block (service taas, provider and model per task,
`location` STATE_IDENTIFICATION translate / DISTRICT_IDENTIFICATION transliterate, `option_dictionary`, `romanized_weak` convert_checked,
`max_attempts` 5); `process_steps` translation first, then extraction. `data.submissionDate` moved from `ingestion_schema.create.required` to
`optional` in the four Google Forms configs (the Mitra configs are untouched). The `Language` column is NOT in `ignored_columns` (the adapter
keeps it out of the questions through `language.column`). The Educator Mitra config is unchanged.

Question keys: the V1 key when the V2 question is the same concept (age, gender, state, district, status, school type, household income,
disability, confidence, learning needs, chance to learn, additional comments, hope, worry, achieve, defference, key support, school
improvements, respondent relation, parent education, future aspiration). New descriptive keys otherwise: `COURSE_STREAM`, `PLEASE_SPECIFY`,
`CAREER_ASPIRATION`, `LIFESTYLE_ASPIRATION`, `IDEAL_MONTHLY_INCOME`, `FUTURE_CHALLENGES`, `SCHOOL_EXPERIENCE_CHANGE`,
`SKILL_LEARNING_SOURCES`, `REASON_FOR_FEELING`, `CLASSROOM_EXPERIENCE`, `CHILD_GENDER`, `CHILD_CLASS`, `CHILD_DISABILITY`,
`SATISFACTION_REASON`, `FUTURE_SUPPORT_ACTIONS`, `INSTITUTION_TYPE`, `TEACHING_LEVEL`, `STUDENT_ASPIRATIONS`, `SCHOOL_SKILL_BUILDING`,
`EDUCATOR_SUPPORT_NEEDS`. Where the Mitra V2 bot already had a stage name for the question (CAREER_ASPIRATION, COURSE_STREAM,
FUTURE_CHALLENGES, SKILL_LEARNING_SOURCES, CHILD_GENDER, CHILD_DISABILITY) the same name is used.

Decisions to confirm (key names are frozen once data is loaded, plan section 11):
- General Public V2 reuses the V1 key `DEFFERENCE` (a typo) because the header text is identical in both forms; the Mitra V2 bot renamed the
  stage to `DIFFERENCE`.
- Youth V2 status question uses `CURRENT_STATUS` (the V1 key); the Mitra V2 bot calls that stage `CURRENT_OCCUPATION`.
- `PLEASE_SPECIFY` ("Please specify:", Youth V2): its parent question is not known (it follows "What course or stream are you in?" in the
  column order). Ask the form owner; rename before data is loaded if it belongs to another question. Kind `metadata`.
- Youth V2 `CLASSROOM_EXPERIENCE` (a "tick all that are true" question) is kind `open`; `IDEAL_MONTHLY_INCOME` (the respondent's ideal income) is
  kind `open`, not metadata.
- The Educator Google Form is labelled V2 (it is the V2 persona-wise sheet); the Mitra Educator bot is V1 by bot-id rank. A DOTS filter on
  questionnaire_version will therefore split Educator Mitra (V1) from Educator Google Forms (V2).

## 2. Native aliases of the V1 forms

Source: `1MV-V1-GF-Responses/_translation_audit/*audit.csv`, rows `kind=header` (the `english` column holds the matched English-launch header;
the `column` column of those rows is just the word `header`). Added to the `headers` list of the matching question, as exported (whitespace
collapsed, trailing `/ " quotes` stripped), written so that `normalise_header(alias) == alias`:

| Form | Aliases added |
|---|---|
| `youth_launch` | 18 (Youth Kannada sheet) |
| `parents_english_launch` | 44 (Hindi 15, Kannada 14, Tamil 15) |
| `general_public_english_launch` | 22 (Hindi 11, Kannada 11) |

- The 17 headers of the Karnataka (Mysore) bilingual sheet need no alias: `normalise_header` cuts them to their English part and that already
  equals a configured header (checked with the real function). One of them (column 7, the school-type question) is on the audit's NOT matched
  list for that reason only.
- Two English wordings were MISSING from the seed and are added to `SCHOOL_TYPE` (they are what the English-launch sheets print): Parent
  "What type of school / college does your child study in?" and Youth "What type of school / college did you attend or are attending?". Before
  this the Parents (English Launch) sheet had an unmapped column.
- Other V1 sheets (Youth 12-16 / 16-21 / 21-25 Broad and Probing, Redraft Youth) are different test questionnaires with no form definition;
  they are out of scope and still do not match any form.
- A sheet-by-sheet check with the real matcher (`match_gforms_form` / `check_gforms_file`): every V1 native sheet (Kannada, Hindi, Tamil,
  Mysore) and the four V2 sheets resolve to one form with no unmapped column; the V2 sheets load with 0 skipped responses (date-only
  timestamps parse).

### Headers that need a human (all are machine translations; no native reader has checked any of them)

The 6 headers the offline run marked NOT matched were decided from their position in the sheet and their meaning:

| Sheet, column | Native header means | Decision |
|---|---|---|
| General Public (Hindi), 1 | "What's your age?" | alias of `AGE_IDENTIFICATION` (clear) |
| Parents (Kannada), 4 | "Is your child studying in a government or private school?" | alias of `SCHOOL_TYPE` (clear) |
| Parents (Tamil), 4 | "Is your child in a public or private school?" | alias of `SCHOOL_TYPE` (clear) |
| Youth (Kannada), 14 | "Are you currently getting the chance to learn the things you just mentioned?" | alias of `CHANCE_TO_LEARN_NOW` (clear) |
| Youth (Kannada), 7 (similarity 0.48) | "Is your school or college (current or past) government, aided or private?" | alias of `SCHOOL_TYPE` (clear) |
| Mysore Youth, 7 | bilingual, resolves by its English part | no alias needed |

Please confirm with a Kannada reader (low similarity, matched by position and meaning): Youth Kannada column 11 (0.55, work and lifestyle
-> `FUTURE_LIFE_AND_WORK_VISION`), 15 (0.57, "who or what helped you, with an example" -> second `CHANCE_TO_LEARN_NOW`), 17 (0.55, the Kannada
asks only "who do you talk to", the English also "where do you get this information" -> `ADVICE_AND_INFORMATION_SOURCES`) and 18 (0.51
-> `ADDITIONAL_COMMENTS`). The matches of all sheets are in the same order as the form, which is why they were accepted. Defect in the Mysore
sheet, not in the seed: its column 10 has the English disability-type question but the Kannada text of the future-life question; the
English part decides, so it maps to `DISABILITY_STATUS` (disability kind).

## 3. option_dictionary (machine translated, needs native-speaker review)

Built from the audit rows `kind=native` of each persona's audit files (V1 and V2), keyed by the script of the cell (Devanagari -> `hi`, or `mr`
when the V2 `Language` column says Marathi; Kannada -> `kn`): the label is at most 40 characters, appears at least 3 times in that persona's
audits and always got the same English output. Locations (`native_location`) are not in the dictionary: `translation.location` handles them.
Short-label tidy applied: first letter upper-case, trailing full stop removed.

| Persona | hi | kn | mr |
|---|---|---|---|
| Youth | 20 | 20 | - |
| Parent | 10 | 6 | - |
| General Public | 2 | 2 | - |
| Educator | 5 | 2 | 2 |

Only categorical labels (gender, yes/no, age bands, income bands, school type, class, stream, confidence, disability type, relationship, a few
satisfaction levels). Every value is Bhashini's output (unreviewed) except one hand correction: Hindi `सरकारी` came back as "Governmental" and is
stored as "Government" (the Kannada and Marathi outputs for the same word). Candidates that met the counting rule and were left OUT because
the English is poor or the cell may be free text: `ग्रेजुएशन कर रहे हैं` ("are graduating"), `शायद` ("Perhaps"), `मैं सुरक्षित हूँ` (a tick-box
experience option), Kannada `ವ್ಯಾಸಂಗ (ಓದು)` ("Studying (reading)"), `ಸರ್ಕಾರಿ ಅನುದಾನಿತ` ("Government-funded", should be "Government aided"),
`ವ್ಯವಸಾಯ` ("Business", it means farming), `ಸರ್ಕಾರಿ ಕೆಲಸ`, `ಸುಲಭ`. Reviewers: correct the values in the seed and the dictionary becomes the golden
file of plan section 9. Telugu, Odia and Gujarati labels are too few (under 3 repeats) to be listed; they go to the translation service.

## 4. Extraction compatibility (the open item of plan section 11)

Compared: each V2 sheet's questions with the fields, `versions` and `applies_when` of `feedback_extraction any <persona>`. The extraction reads
the whole conversation (question rows are the form's English text, answer rows the respondent's text and its translation), so a field can be
answered whenever the form asks a question about it. Field `versions` use the form's `questionnaire_version` (V2 here).

| Persona | Every field answerable from the V2 form? | Notes |
|---|---|---|
| Youth | Yes, all 11 | gender, age, state, district, status, institution ("Where did you or are you currently studying?"), monthly income ("How much does your family generally earn in a month?"), disability and kind each have a question. `education_level` has NO question of its own in the V2 sheet (Mitra V2 had GRADE_INFORMATION): the class is read from the status question's options, whose labels carry the class ("In school, class 11-12", seen in the audit option labels). `course_details` <- "What course or stream are you in?" and probably "Please specify:". |
| Parent | 8 of 10 fully; `child_grade` is N/A in V2 although the form asks the class, `disability_type` has no question | see decisions below. `disability_type` has no counterpart: the V2 sheet only asks yes/no, so it stays "Not answered" unless the parent names a kind. |
| General Public | Yes, all 5 | occupation <- "What do you currently do - your work or occupation?". |
| Educator | Yes, all 5 (see risks) | |

Fields with `versions`: Parent `child_gender` and `disability` list `V2` (the V2 sheet asks both: fine); Parent `child_grade` lists `V1` only. No
other field lists versions, so every other field is already asked for a V2 form. Youth `education_level` / `course_details` and every
`disability_type` have `applies_when` chains that work on the V2 answers.

V2 questions with no extraction field (they feed the thematic classification, not the metadata): all open questions of every sheet, plus
Youth "ideal monthly income", "Please specify:", "tick all that are true"; Parent "Please share why you think so" (a follow-up).

Config changes made to the extraction configs: NONE. Open decisions:
1. Parent `child_grade` (`versions: ["V1"]`) for the Google Forms V2 sheet, which asks "In which class does your child study?" (the field was set V1
   only because the Mitra V2 bot dropped the question). Adding "V2" would change the Mitra V2 Parent sessions from
   N/A to Not answered. Options: leave N/A (the class is stored as the answer row, just not extracted), or give the form a different
   questionnaire_version label (not recommended: DOTS filters on it). Not changed.
2. Youth `monthly_household_income` vs the V2 question "What would be your ideal monthly income?" in the same conversation: the extraction
   could confuse an ideal income with the household income. The field description does not say "not the ideal income". Check on a sample
   (it needs LLM calls, not done here) before the full run; a one-sentence addition to the description would be a config version.
3. Parent `school_type` says an answer about a college is Invalid response ("the question is about schools") but the V2 question is
   "Which school or college does your child or did your child study in?"; Youth `institution_type` and Educator `institution_type` carry the
   same rule. Decide whether college answers should be valid for the V2 forms.
4. Educator `teaching_level` is written for the Mitra question "primary, middle, high school or college"; the V2 sheet asks "What age group do
   you teach?". If the answers are ages ("6-10 years") the description needs an age-to-level rule. Not verified (answers were not read).
5. Educator Google Forms label V2 vs Educator Mitra V1 (see section 1).

## 5. For the other engineers

- Seed-pinned tests outside my files that now fail (not edited, per my brief): `tests/test_seed_config.py` (counts 11 -> 12 blocks, 19 -> 20 ids,
  "Educator has no Google Forms config", the `ingestion_schema` and `process_steps` defaults, the V1 form version), `tests/test_feedback_config_validation.py`
  (`test_every_google_forms_seed_carries_the_three_settings`: process steps), `tests/test_feedback_platform.py` (11 -> 12 blocks; the
  seeded-header normalisation pin now sees the native aliases), `tests/test_feedback_upload_api.py` (`test_gforms_educator_has_no_google_forms_config`),
  `tests/test_feedback_consumer.py` and `tests/test_feedback_platform_consumer.py` (the consumer validates the seeded Google Forms config
  without the wide_form relaxation of `data.submissionDate`).
- History: the two required keys `translation_model` (`bhashini/bodhan/Indic-trans-v4`) and `transliteration_model`
  (`ai4bharat/indicxlit--cpu-fsv2`) were first added to the `translation` block of all four Google Forms configs (Youth, Parent, General Public,
  Educator). Since 2026-12-29 those keys are not accepted: the block says `"service": "taas"` and has `translation` and `transliteration`
  objects `{"provider": "bhashini", "model": "..."}` with the same ids (and an optional `glossary`, default `off`). A block without `service`, or
  with `"service": "bhashini"` or the old keys, is refused by the config validation, so an already-seeded database must have its four Google
  Forms config rows replaced (a new config version): the seed never overwrites version 1.
- A database that is already seeded keeps its old version 1 (the seed never overwrites): dev needs its Google Forms config rows replaced by
  the new JSON (dev phase rule) and the Educator row created; applying `seed_config.sql` twice on an empty database was checked on Postgres.
- V1 sheets have no `Language` column: the adapter must (and does) tolerate its absence; script detection then decides (kn, hi).
