#!/usr/bin/env python3
"""
Backfill the state and district of feedback sessions stored before the official state/district lists (LGD) were used.

    python migrate-scripts/backfill_places.py --tenant-code mitra                       # dry run: find + group, no LLM
    python migrate-scripts/backfill_places.py --tenant-code mitra --use-llm             # dry run: LLM reads every group
    python migrate-scripts/backfill_places.py --tenant-code mitra --apply PLAN.json     # write the plan
    python migrate-scripts/backfill_places.py --tenant-code mitra --undo BACKUP.json    # put the old values back

1. Dry run: finds every session whose saved state + district is not in the district list, groups them by raw words and,
   with --use-llm, reads each group once (up to 2 tries) with the active Youth_Voice extraction config and its prompt,
   as new sessions are read. It writes the plan (old and new values) to --log-dir and nothing to the database.
2. --apply: in one transaction, backs up the old values to a file, then writes the plan to feedback_extracted_data and
   submissions. A session whose values changed since the dry run is skipped. raw_value, config_version_id and
   prompt_version_id stay as they are.
3. --undo: puts the backed-up values back, only where the row still holds what --apply wrote.

Connects with DATABASE_URL directly (not the application's startup, which can reset a development database).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.feedback_extraction_constants import (  # noqa: E402
    LABEL_INVALID, LABEL_NOT_ANSWERED, LABEL_OUTSIDE_INDIA, LABEL_PREFER_NOT_TO_SAY,
)
# the extraction's own code: the prompt and the answer check are the same as for new sessions
from app.services.feedback_extraction import (  # noqa: E402
    ExtractionConfig, ExtractionOutputError, ExtractionResult, build_conversation, complete_result,
    parse_extraction_config, parse_model_response, place_list_names, render_prompt,
)

LEFT_ALONE = (LABEL_NOT_ANSWERED, LABEL_PREFER_NOT_TO_SAY, LABEL_OUTSIDE_INDIA, LABEL_INVALID)   # district labels
STATE_LEFT_ALONE = (LABEL_NOT_ANSWERED, LABEL_PREFER_NOT_TO_SAY, LABEL_INVALID)                      # state labels
DEFAULT_LOG_DIR = Path(__file__).resolve().parent / "logs"
LLM_TRIES = 2                   # tries per group: a failed call or an unreadable answer is tried again
LLM_WAIT_SECONDS = 2.0          # wait before the second try

# every session whose (state, district) pair is not in the district list, or whose state alone is not an official state;
# $1 = tenant, $2 = the district labels left alone, $3 = the state labels left alone. Outside India is never touched.
FIND_BAD = """
WITH official AS (
  SELECT s.key AS state, d AS district
  FROM config_version cv
  JOIN config c ON c.id = cv.config_id AND c.name = 'district_list' AND cv.is_active
  CROSS JOIN jsonb_each(cv.config->'states') s
  CROSS JOIN jsonb_array_elements_text(s.value->'districts') d
),
saved AS (
  SELECT session_id, tenant_code,
         MAX(value)     FILTER (WHERE field_name = 'state')    AS state,
         MAX(value)     FILTER (WHERE field_name = 'district') AS district,
         MAX(raw_value) FILTER (WHERE field_name = 'state')    AS raw_state,
         MAX(raw_value) FILTER (WHERE field_name = 'district') AS raw_district
  FROM feedback_extracted_data JOIN submissions USING (submission_id, tenant_code)
  WHERE field_name IN ('state', 'district') AND tenant_code = $1
  GROUP BY session_id, tenant_code
)
SELECT sv.session_id, sv.tenant_code, sv.raw_state, sv.raw_district, sv.state, sv.district
FROM saved sv
WHERE sv.state IS DISTINCT FROM 'Outside India'
  AND (
    -- the pair: a district that is a name, not in that state
    (sv.district IS NOT NULL
     AND NOT (sv.district = ANY($2::text[]))
     AND NOT EXISTS (SELECT 1 FROM official o WHERE o.state = sv.state AND o.district = sv.district))
    OR
    -- the state alone: not an official state and not a label (also when the district is empty or a label)
    (sv.state IS NOT NULL
     AND NOT (sv.state = ANY($3::text[]))
     AND NOT EXISTS (SELECT 1 FROM official o WHERE o.state = sv.state))
  )"""

# the common state + district rules: the same in every persona's extraction config, so one of them is read
RULES_SESSION_TYPE = "Youth_Voice"
RULES_CONFIG = """
SELECT c.name, cv.version, cv.config FROM config c JOIN config_version cv ON cv.config_id = c.id AND cv.is_active
WHERE c.tenant_code = $1 AND c.config_type = 'feedback_extraction' AND c.session_type = $2
ORDER BY cv.version DESC LIMIT 1"""

PLACE_FIELDS = ("state", "district")
# the person's own words go to the prompt as a short chat: the bot's two questions and their answers
STATE_QUESTION = "Which state do you live in?"
DISTRICT_QUESTION = "Which district do you live in?"


class Field(NamedTuple):
    """One field of the answer, after the answer check: what new sessions store for it."""
    value: Optional[str]
    status: Optional[str]
    justification: Optional[str]
    confidence: Optional[float]


class Reading(NamedTuple):
    """The state and district of one group's words."""
    state: Field
    district: Field


class Rules(NamedTuple):
    """The common rules: the state + district part of the extraction config, its prompt and its LLM settings."""
    config: ExtractionConfig
    system_prompt: str
    user_prompt: str
    llm: Dict[str, object]
    needs_pii: bool                 # the prompt asks for a "pii" part too (then the answer must have it)
    name: str                       # the extraction config the rules were read from
    version: int                    # its version


def group_key(raw_state: Optional[str], raw_district: Optional[str]) -> str:
    return f"{(raw_state or '').strip().lower()} | {(raw_district or '').strip().lower()}"


def reading_of(result: ExtractionResult) -> Reading:
    """The state and district of a result; confidence rounded to 2 places."""
    by_name = {f.field_name: f for f in result.fields}

    def field(name: str) -> Field:
        found = by_name.get(name)
        if found is None:
            return Field(None, None, None, None)
        conf = found.confidence
        return Field(found.value, found.status, found.justification, None if conf is None else round(float(conf), 2))
    return Reading(field("state"), field("district"))


def place_conversation(raw_state: Optional[str], raw_district: Optional[str]):
    """The person's state and district words as the short chat the prompt reads (a blank answer is left out)."""
    rows = [{"sequence": 1, "parent_id": None, "message": STATE_QUESTION},
            {"sequence": 2, "parent_id": 1, "message": raw_state or ""},
            {"sequence": 3, "parent_id": None, "message": DISTRICT_QUESTION},
            {"sequence": 4, "parent_id": 3, "message": raw_district or ""}]
    return build_conversation(rows)


async def ask_llm(raw_state: Optional[str], raw_district: Optional[str], rules: Rules,
                  model: Optional[str]) -> Reading:
    """
    One call for one group: the prompt with the state + district rules, the person's words as the chat; the answer is
    checked by the parser (ExtractionOutputError when it cannot be read).
    """
    from app.services.llm import llm_chat_completion
    prompt = render_prompt(rules.system_prompt, rules.user_prompt, rules.config, place_conversation(raw_state, raw_district))
    answer, _usage = await asyncio.to_thread(
        llm_chat_completion, prompt, model=model or rules.llm["model"], max_tokens=rules.llm["max_tokens"],
        timeout=rules.llm["timeout"])
    result = parse_model_response(answer, rules.config, require_pii=rules.needs_pii)
    return reading_of(complete_result(rules.config, None, result))


def place_part(raw: dict) -> dict:
    """The extraction config with only its state and district fields (and only their copy to submissions)."""
    part = {**raw, "fields": [f for f in raw.get("fields", []) if isinstance(f, dict) and f.get("name") in PLACE_FIELDS]}
    if isinstance(raw.get("copy_to_submission"), dict):
        copy = {col: name for col, name in raw["copy_to_submission"].items() if name in PLACE_FIELDS}
        if copy:
            part["copy_to_submission"] = copy
        else:
            part.pop("copy_to_submission")
    return part


async def load_rules(con, tenant: str) -> Rules:
    """
    The common state + district rules (the same for every persona and bot): the state + district part of the active
    Youth_Voice extraction config, the prompt it names and its LLM settings. Stops when that config has no
    state/district list (the seed with the lists is not deployed yet).
    """
    from app.database.feedback_extraction_operations import (
        load_place_lists, load_prompt_for_config, resolve_llm_settings,
    )
    row = await con.fetchrow(RULES_CONFIG, tenant, RULES_SESSION_TYPE)
    if row is None:
        raise ValueError(f"no active {RULES_SESSION_TYPE} extraction config for tenant {tenant!r}")
    raw = json.loads(row["config"]) if isinstance(row["config"], str) else row["config"]
    part = place_part(raw)
    if "district_list_config" not in json.dumps(part["fields"]):
        raise ValueError(f"{row['name']} v{row['version']} has no state/district list (deploy the seed first)")
    config = parse_extraction_config(part, await load_place_lists(con, tenant, place_list_names(part)))
    prompt = await load_prompt_for_config(con, config)
    return Rules(config, prompt["system_prompt"], prompt["user_prompt"], resolve_llm_settings(config, {}),
                 "{{pii_types}}" in prompt["system_prompt"], row["name"], row["version"])


async def prepare(con, tenant: str, use_llm: bool, limit: Optional[int], model: Optional[str],
                  concurrency: int, log_dir: Path) -> Dict[str, object]:
    """Dry run: reads the database only and writes the plan (JSON)."""
    rules = await load_rules(con, tenant) if use_llm else None
    bad = await con.fetch(FIND_BAD, tenant, list(LEFT_ALONE), list(STATE_LEFT_ALONE))

    groups: Dict[str, List] = {}
    for r in bad:
        groups.setdefault(group_key(r["raw_state"], r["raw_district"]), []).append(r)
    keys = sorted(groups, key=lambda k: -len(groups[k]))[:limit] if limit else list(groups)

    # one call per group; each session of the group then gets that answer as it is
    answers: Dict[str, Reading] = {}
    llm_failed = 0
    llm_tries = 0
    if use_llm and keys:
        gate = asyncio.Semaphore(concurrency)

        async def one(key: str) -> None:
            nonlocal llm_failed, llm_tries
            row = groups[key][0]
            async with gate:
                for attempt in range(1, LLM_TRIES + 1):
                    llm_tries += 1
                    try:
                        answers[key] = await ask_llm(row["raw_state"], row["raw_district"], rules, model)
                        return
                    except ExtractionOutputError as exc:
                        problem = f"unreadable answer: {exc}"[:200]
                    except Exception as exc:        # the provider's message (an HTTP code, a cut connection), no chat text
                        problem = f"{type(exc).__name__}: {exc}"[:200]
                    print(f"llm try {attempt}/{LLM_TRIES} failed for one group: {problem}", file=sys.stderr)
                    if attempt < LLM_TRIES:
                        await asyncio.sleep(LLM_WAIT_SECONDS)
                llm_failed += 1                 # all tries failed: the group stays out of the plan; the run goes on

        await asyncio.gather(*(one(k) for k in keys))

    plan = []
    for key in keys:
        if key not in answers:
            continue
        a = answers[key]
        for r in groups[key]:
            if (a.state.value, a.district.value) == (r["state"], r["district"]):
                continue                        # nothing to change for this session
            plan.append({"session_id": r["session_id"], "group_key": key,
                         "raw_state": r["raw_state"], "raw_district": r["raw_district"],
                         "old_state": r["state"], "old_district": r["district"],
                         "new_state": a.state.value, "new_district": a.district.value,
                         "state_status": a.state.status, "district_status": a.district.status,
                         "state_justification": a.state.justification, "state_confidence": a.state.confidence,
                         "district_justification": a.district.justification,
                         "district_confidence": a.district.confidence})

    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    plan_path = log_dir / f"backfill_places_{tenant}_{stamp}.json"
    plan_path.write_text(json.dumps({"tenant_code": tenant, "created_at": stamp, "sessions": plan},
                                    indent=1, ensure_ascii=False), encoding="utf-8")

    return {
        "applied": False, "bad_sessions": len(bad), "groups": len(groups), "groups_tried": len(keys),
        "sessions_answered": sum(len(groups[k]) for k in answers), "sessions_changing": len(plan),
        "llm_calls": llm_tries, "llm_groups_asked": len(keys) if use_llm else 0, "llm_failed": llm_failed,
        "plan": str(plan_path),
        "rules_from": f"{rules.name} v{rules.version}" if rules else None,
    }


def what_to_write(plan: List[dict], current: Dict[Tuple[str, str], dict]) -> Tuple[Dict[str, List[tuple]], Dict[str, int]]:
    """
    Which rows --apply writes. current = {(session_id, field): {"id", "value", ...}} as the database holds them now.
    A session is written only when both its rows still hold the plan's old values; a field whose row does not exist
    is not written. Returns ({field: [(session_id, new value, status, justification, confidence)]}, counts).
    """
    writes: Dict[str, List[tuple]] = {"state": [], "district": []}
    counts = {"sessions_to_write": 0, "already_applied": 0, "changed_since_dry_run": 0}
    for p in plan:
        now = {f: (current.get((p["session_id"], f)) or {}).get("value") for f in ("state", "district")}
        if now == {"state": p["new_state"], "district": p["new_district"]}:
            counts["already_applied"] += 1
            continue
        if now != {"state": p["old_state"], "district": p["old_district"]}:
            counts["changed_since_dry_run"] += 1
            continue
        wrote = False
        for f in ("state", "district"):
            new = p[f"new_{f}"]
            if new is not None and new != p[f"old_{f}"] and (p["session_id"], f) in current:
                writes[f].append((p["session_id"], new, p.get(f"{f}_status"), p.get(f"{f}_justification"),
                                  p.get(f"{f}_confidence")))
                wrote = True
        counts["sessions_to_write"] += wrote
    return writes, counts


# value, value_list and status as the extraction stores them (a place field holds one value)
SET_VALUE = """
UPDATE feedback_extracted_data f
SET value = u.new, value_list = ARRAY[u.new], status = u.status,
    justification = u.why, confidence = u.conf
FROM unnest($2::text[], $3::text[], $5::text[], $6::text[], $7::numeric[]) AS u(sid, new, status, why, conf)
JOIN submissions s ON s.session_id = u.sid
WHERE f.tenant_code = $1 AND s.tenant_code = $1 AND f.submission_id = s.submission_id AND f.field_name = $4"""

# submissions keep a copy of the two values for the dashboards
COPY_TO_SUBMISSIONS = """
UPDATE submissions s
SET state    = COALESCE((SELECT f.value FROM feedback_extracted_data f WHERE f.tenant_code = s.tenant_code
                         AND f.submission_id = s.submission_id AND f.field_name = 'state'), s.state),
    district = COALESCE((SELECT f.value FROM feedback_extracted_data f WHERE f.tenant_code = s.tenant_code
                         AND f.submission_id = s.submission_id AND f.field_name = 'district'), s.district)
WHERE s.tenant_code = $1 AND s.session_id = ANY($2::text[])"""


async def apply(con, tenant: str, plan_path: Path) -> Dict[str, object]:
    data = json.loads(plan_path.read_text(encoding="utf-8"))
    if data.get("tenant_code") != tenant:
        raise ValueError(f"the plan is for tenant {data.get('tenant_code')!r}, not {tenant!r}")
    plan = data["sessions"]
    ids = [p["session_id"] for p in plan]
    async with con.transaction():
        rows = await con.fetch(
            """SELECT f.id, s.session_id, f.field_name, f.value, f.value_list, f.status, f.justification, f.confidence
               FROM feedback_extracted_data f JOIN submissions s USING (submission_id, tenant_code)
               WHERE f.tenant_code = $1 AND s.session_id = ANY($2::text[]) AND f.field_name IN ('state', 'district')
               FOR UPDATE OF f""", tenant, ids)
        current = {(r["session_id"], r["field_name"]): dict(r) for r in rows}
        writes, counts = what_to_write(plan, current)
        sids = sorted({w[0] for f in writes for w in writes[f]})
        if not sids:
            return {"applied": True, "sessions_updated": 0, **counts}
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup_path = plan_path.with_name(f"{plan_path.stem}_backup_{stamp}.json")
        backup = [{"id": str(current[(sid, f)]["id"]), "session_id": sid, "field_name": f,
                   "value": current[(sid, f)]["value"], "value_list": list(current[(sid, f)]["value_list"] or []) or None,
                   "status": current[(sid, f)]["status"], "justification": current[(sid, f)]["justification"],
                   "confidence": None if current[(sid, f)]["confidence"] is None else float(current[(sid, f)]["confidence"]),
                   "written": new}
                  for f in writes for sid, new, *_rest in writes[f]]
        # the backup is on disk before anything changes; if the transaction fails, it only describes untouched rows
        backup_path.write_text(json.dumps({"tenant_code": tenant, "plan": str(plan_path), "rows": backup},
                                          indent=1, ensure_ascii=False), encoding="utf-8")
        for f in ("state", "district"):
            if writes[f]:
                rows_f = writes[f]
                await con.execute(SET_VALUE, tenant, [w[0] for w in rows_f], [w[1] for w in rows_f], f,
                                  [w[2] for w in rows_f], [w[3] for w in rows_f],
                                  # as the extraction stores it: the decimal as written (0.99), not a binary float
                                  [None if w[4] is None else Decimal(str(round(float(w[4]), 2))) for w in rows_f])
        await con.execute(COPY_TO_SUBMISSIONS, tenant, sids)
    return {"applied": True, "sessions_updated": len(sids), "rows_written": len(backup),
            "backup": str(backup_path), **counts}


async def undo(con, tenant: str, backup_path: Path) -> Dict[str, object]:
    data = json.loads(backup_path.read_text(encoding="utf-8"))
    if data.get("tenant_code") != tenant:
        raise ValueError(f"the backup is for tenant {data.get('tenant_code')!r}, not {tenant!r}")
    rows = data["rows"]
    async with con.transaction():
        # only a row that still holds what --apply wrote is put back
        done = await con.execute(
            """UPDATE feedback_extracted_data f
               SET value = b.value, value_list = b.value_list, status = b.status,
                   justification = b.justification, confidence = b.confidence
               FROM jsonb_to_recordset($2::jsonb)
                    AS b(id uuid, value text, value_list text[], status text, justification text, confidence numeric,
                         written text)
               WHERE f.tenant_code = $1 AND f.id = b.id AND f.value IS NOT DISTINCT FROM b.written""",
            tenant, json.dumps(rows))
        await con.execute(COPY_TO_SUBMISSIONS, tenant, sorted({r["session_id"] for r in rows}))
    return {"applied": True, "undo": True, "rows_restored": int(done.split()[-1]), "rows_in_backup": len(rows)}


async def _run(args) -> Dict[str, object]:
    import asyncpg
    from app.config import settings
    con = await asyncpg.connect(settings.DATABASE_URL)
    try:
        if args.undo:
            return await undo(con, args.tenant_code, args.undo)
        if args.apply:
            return await apply(con, args.tenant_code, args.apply)
        return await prepare(con, args.tenant_code, args.use_llm, args.limit, args.model, args.concurrency, args.log_dir)
    finally:
        await con.close()


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tenant-code", required=True, help="tenant of the sessions, for example mitra")
    parser.add_argument("--apply", type=Path, metavar="PLAN.json", help="write the dry run's plan (no LLM call)")
    parser.add_argument("--undo", type=Path, metavar="BACKUP.json", help="put back the values in an --apply backup")
    parser.add_argument("--use-llm", action="store_true",
                        help="dry run: the LLM (raw place words only) decides every group, one call per group")
    parser.add_argument("--limit", type=_positive, help="dry run: only the N biggest groups")
    parser.add_argument("--model", help="dry run: LLM model for this run")
    parser.add_argument("--concurrency", type=_positive, default=4, help="dry run: LLM calls at once (default 4)")
    parser.add_argument("--log-dir", type=Path, default=DEFAULT_LOG_DIR, help="where the plan JSON is written")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.undo and (args.apply or args.use_llm or args.limit):
        print("error: --undo runs alone", file=sys.stderr)
        return 2
    if args.apply and (args.use_llm or args.limit):
        print("error: --apply takes no --use-llm or --limit; it writes the plan as it is", file=sys.stderr)
        return 2
    try:
        result = asyncio.run(_run(args))
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if result.get("undo"):
        print("UNDO: old values put back")
    else:
        print("APPLIED: changes committed" if result["applied"] else "DRY RUN: nothing written to the database")
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
