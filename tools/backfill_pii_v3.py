"""
Backfill PII & abusive-language masking (v3 natural-language anonymisation) on
existing processed `story`, `discussion`, and `feedback` submissions WITHOUT
re-running thematic analysis, metrics, ranking, or feedback metadata extraction.

    python tools/backfill_pii_v3.py [--tenant-code T] [--types story discussion feedback]
    python tools/backfill_pii_v3.py --tenant-code mitra --submission-ids 76806 --apply

Without --apply it is a DRY RUN: it only prints matched counts and sample IDs.
"""
import argparse
import asyncio
import json
import sys
import time
import urllib.request
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402


TAG_PATTERN = "%<PERSON>%|%<LOCATION>%|%<PHONE>%|%<ID>%|%<EMAIL>%"
TAG_TOKENS = ("<PERSON>", "<LOCATION>", "<PHONE>", "<ID>", "<EMAIL>")


def trigger_temporal_retry(api_url: str, submission_id: str, session_id: str, tenant_code: str) -> dict:
    """Call POST /v1/retry-step to start or resume the submission's Temporal workflow."""
    body = json.dumps({
        "submission_id": submission_id,
        "session_id": session_id,
        "tenant_code": tenant_code,
    }).encode("utf-8")
    req = urllib.request.Request(
        api_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {settings.AUTH_TOKEN}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_json_value(value):
    """Safely parse a JSON string or return an existing dict/list value."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return None
    return value if isinstance(value, (dict, list)) else None


def merge_masked_column_names(old_cols, new_cols) -> list[str]:
    """Return an ordered, deduplicated union of old and new masked column names."""
    merged = list(old_cols or [])
    for col in (new_cols or []):
        if col not in merged:
            merged.append(col)
    return merged


def contains_placeholder_tag(finding) -> bool:
    """Return True if a pii_found entry only holds an old placeholder tag like <PERSON>."""
    return isinstance(finding, dict) and any(
        tag in str(finding.get("text") or "") for tag in TAG_TOKENS
    )


def restore_statement_findings(old_entry: dict, new_entry: dict) -> None:
    """Keep new v3 masked_text while restoring original pii_found and abusive_spans if needed."""
    old_pii = old_entry.get("pii_found") or []
    new_pii = new_entry.get("pii_found") or []
    real_new_pii = [item for item in new_pii if not contains_placeholder_tag(item)]

    if old_pii and (not new_pii or len(real_new_pii) < len(new_pii)):
        new_entry["pii_found"] = list(old_pii) + real_new_pii
    elif len(real_new_pii) < len(new_pii):
        new_entry["pii_found"] = real_new_pii

    if not new_entry.get("abusive_language") and old_entry.get("abusive_language"):
        new_entry["abusive_language"] = old_entry["abusive_language"]
        if not new_entry.get("abusive_spans") and old_entry.get("abusive_spans"):
            new_entry["abusive_spans"] = old_entry["abusive_spans"]


def merge_masking_metadata(old_meta, new_meta):
    """Merge snapshotted pii_found/abusive_spans into the newly generated v3 meta_data."""
    if not isinstance(new_meta, dict):
        return old_meta if isinstance(old_meta, dict) else new_meta
    if not isinstance(old_meta, dict):
        return new_meta

    old_by_lower = {k.lower(): v for k, v in old_meta.items()}
    for col, new_entry in new_meta.items():
        old_entry = old_by_lower.get(col.lower())
        if isinstance(new_entry, list) and isinstance(old_entry, list):
            old_by_index = {
                e.get("statement_index"): e
                for e in old_entry
                if isinstance(e, dict) and e.get("statement_index") is not None
            }
            for item in new_entry:
                if isinstance(item, dict):
                    prior_item = old_by_index.get(item.get("statement_index"))
                    if prior_item:
                        restore_statement_findings(prior_item, item)
        elif isinstance(new_entry, dict) and isinstance(old_entry, dict):
            restore_statement_findings(old_entry, new_entry)
    return new_meta


async def fetch_story_or_discussion_records(
    conn,
    submission_type: str,
    tenant_code: str | None,
    submission_ids: list[str] | None,
    limit: int | None,
) -> list[asyncpg.Record]:
    """Fetch completed story or discussion records that still need v3 PII masking."""
    detail_table = "story_submissions" if submission_type == "story" else "discussion_submissions"
    text_expr = (
        "CONCAT_WS(' ', d.title, d.objective, d.impact, d.blurb, d.content, "
        "array_to_string(d.challenge, ' '), array_to_string(d.\"action_steps\", ' '))"
        if submission_type == "story"
        else "CONCAT_WS(' ', d.title, array_to_string(d.challenges, ' '), array_to_string(d.solutions, ' '))"
    )
    return await conn.fetch(
        f"""
        SELECT s.submission_id, s.session_id, s.tenant_code, s.process_status,
               d.pii_masked_at, d.abusive_masked_at, d.meta_data
        FROM submissions s
        JOIN {detail_table} d
          ON d.submission_id = s.submission_id AND d.tenant_code = s.tenant_code
        WHERE s.submission_type = $1
          AND s.status = 'success'
          AND ($2::text IS NULL OR s.tenant_code = $2)
          AND ($3::text[] IS NULL OR s.submission_id = ANY($3))
          AND (
            $3::text[] IS NOT NULL
            OR d.pii_masked IS NOT TRUE
            OR {text_expr} SIMILAR TO $4
          )
        ORDER BY s.tenant_code, s.submission_id
        LIMIT COALESCE($5::int, 1000000)
        """,
        submission_type,
        tenant_code,
        submission_ids or None,
        TAG_PATTERN,
        limit,
    )


async def fetch_feedback_records(
    conn,
    tenant_code: str | None,
    submission_ids: list[str] | None,
    limit: int | None,
) -> list[asyncpg.Record]:
    """Fetch completed feedback records that had PII detected or still contain placeholder tags."""
    return await conn.fetch(
        """
        SELECT s.submission_id, s.session_id, s.tenant_code, s.process_status
        FROM submissions s
        JOIN feedback_submissions fs
          ON fs.submission_id = s.submission_id AND fs.tenant_code = s.tenant_code
        WHERE s.submission_type = 'feedback'
          AND s.status = 'success'
          AND ($1::text IS NULL OR s.tenant_code = $1)
          AND ($2::text[] IS NULL OR s.submission_id = ANY($2))
          AND (
            $2::text[] IS NOT NULL
            OR fs.pii_detected IS TRUE
            OR fs.meta_data::text SIMILAR TO $3
          )
        ORDER BY s.tenant_code, s.submission_id
        LIMIT COALESCE($4::int, 1000000)
        """,
        tenant_code,
        submission_ids or None,
        TAG_PATTERN,
        limit,
    )


def build_pii_only_process_status(existing_process_status, configured_steps: list[dict]) -> dict:
    """Mark only pii_and_abusive_language_detection as failed so Temporal skips all other steps."""
    parsed = parse_json_value(existing_process_status)
    existing_by_name = {}
    if isinstance(parsed, dict) and isinstance(parsed.get("steps"), list):
        for step in parsed["steps"]:
            if isinstance(step, dict) and step.get("name"):
                existing_by_name[step["name"]] = step

    new_steps = []
    for cfg_step in configured_steps:
        name = cfg_step.get("name")
        if not name:
            continue
        if name == "pii_and_abusive_language_detection":
            new_steps.append({
                "name": name,
                "status": "failed",
                "error": "Backfill v3 PII",
                "completed_timestamp": None,
            })
        elif name in existing_by_name and existing_by_name[name].get("status") == "success":
            new_steps.append(existing_by_name[name])
        else:
            prior = existing_by_name.get(name, {})
            new_steps.append({
                "name": name,
                "status": "success",
                "error": None,
                "completed_timestamp": prior.get("completed_timestamp"),
            })

    updated = parsed if isinstance(parsed, dict) else {}
    updated["steps"] = new_steps
    updated["status"] = "failed"
    return updated


def extract_failed_step_error(raw_process_status) -> str:
    """Extract a readable error message from a failed submission's process_status."""
    ps_err = parse_json_value(raw_process_status) or {}
    step_errs = [
        f"{s.get('name')}: {s.get('error')}"
        for s in (ps_err.get("steps") or [])
        if isinstance(s, dict) and s.get("status") == "failed" and s.get("error")
    ]
    return "; ".join(step_errs) or ps_err.get("error") or "workflow failed"


async def backfill_story_or_discussion(
    conn,
    submission_type: str,
    records: list[asyncpg.Record],
    args,
    errors: list[dict],
) -> int:
    """Re-trigger PII-only masking in batches via Temporal and restore prior audit metadata."""
    detail_table = "story_submissions" if submission_type == "story" else "discussion_submissions"
    configured_steps = settings.get_process_config(submission_type) or []
    completed_count = 0

    for start in range(0, len(records), args.batch_size):
        batch = records[start:start + args.batch_size]
        dispatched = []

        for row in batch:
            sid, tc = row["submission_id"], row["tenant_code"]
            try:
                ps_dict = build_pii_only_process_status(row["process_status"], configured_steps)
                await conn.execute(
                    "UPDATE submissions SET status = 'failed', process_status = $3::jsonb, updated_at = now() "
                    "WHERE submission_id = $1 AND tenant_code = $2",
                    sid, tc, json.dumps(ps_dict),
                )
                trigger_temporal_retry(args.api_url, sid, row["session_id"], tc)
                dispatched.append({
                    "sid": sid,
                    "tc": tc,
                    "old_pii_at": list(row["pii_masked_at"] or []),
                    "old_abusive_at": list(row["abusive_masked_at"] or []),
                    "old_meta": parse_json_value(row["meta_data"]),
                })
            except Exception as exc:
                errors.append({"type": submission_type, "submission_id": sid, "error": str(exc)})

        if not dispatched:
            continue

        pending = {(d["sid"], d["tc"]): d for d in dispatched}
        deadline = time.monotonic() + args.wait_timeout
        while pending and time.monotonic() < deadline:
            await asyncio.sleep(1.5)
            for key in list(pending.keys()):
                sid, tc = key
                sub_row = await conn.fetchrow(
                    "SELECT status, process_status FROM submissions WHERE submission_id = $1 AND tenant_code = $2",
                    sid, tc,
                )
                status = sub_row["status"] if sub_row else None
                if status not in ("success", "failed"):
                    continue

                snap = pending.pop(key)
                if status == "failed":
                    err_msg = extract_failed_step_error(sub_row["process_status"])
                    # If our own pre-dispatch marker is still present, Temporal hasn't started yet — keep waiting.
                    if err_msg == "pii_and_abusive_language_detection: Backfill v3 PII":
                        pending[key] = snap
                        continue
                    errors.append({
                        "type": submission_type,
                        "submission_id": sid,
                        "error": err_msg,
                    })
                    continue

                if snap["old_pii_at"] or snap["old_abusive_at"] or isinstance(snap["old_meta"], dict):
                    cur = await conn.fetchrow(
                        f"SELECT pii_masked_at, abusive_masked_at, meta_data "
                        f"FROM {detail_table} WHERE submission_id = $1 AND tenant_code = $2",
                        sid, tc,
                    )
                    if cur:
                        merged_pii_at = merge_masked_column_names(snap["old_pii_at"], cur["pii_masked_at"])
                        merged_abusive_at = merge_masked_column_names(snap["old_abusive_at"], cur["abusive_masked_at"])
                        merged_meta = merge_masking_metadata(snap["old_meta"], parse_json_value(cur["meta_data"]))
                        await conn.execute(
                            f"UPDATE {detail_table} "
                            f"SET pii_masked_at = $3, abusive_masked_at = $4, meta_data = $5::jsonb, updated_at = now() "
                            f"WHERE submission_id = $1 AND tenant_code = $2",
                            sid, tc, merged_pii_at, merged_abusive_at,
                            json.dumps(merged_meta) if merged_meta is not None else None,
                        )
                completed_count += 1

        for key in pending:
            errors.append({"type": submission_type, "submission_id": key[0], "error": "timed out waiting for workflow"})

    return completed_count


async def backfill_feedback(
    conn,
    records: list[asyncpg.Record],
    api_url: str,
    errors: list[dict],
) -> int:
    """Re-trigger full feedback_metadata_extraction via Temporal for matched feedback records."""
    completed_count = 0
    for row in records:
        sid, tc = row["submission_id"], row["tenant_code"]
        try:
            await conn.execute(
                "UPDATE submissions SET status = 'failed', process_status = NULL, updated_at = now() "
                "WHERE submission_id = $1 AND tenant_code = $2",
                sid, tc,
            )
            trigger_temporal_retry(api_url, sid, row["session_id"], tc)
            completed_count += 1
        except Exception as exc:
            errors.append({"type": "feedback", "submission_id": sid, "error": str(exc)})
    return completed_count


async def run_backfill(args) -> dict:
    """Find matching records and (when --apply is set) run the v3 PII backfill."""
    pool = await asyncpg.create_pool(settings.DATABASE_URL, min_size=1, max_size=4)
    summary = {"applied": args.apply, "matched": {}, "retried": {}, "errors": []}
    try:
        async with pool.acquire() as conn:
            targets = {}
            for sub_type in args.types:
                if sub_type in ("story", "discussion"):
                    targets[sub_type] = await fetch_story_or_discussion_records(
                        conn, sub_type, args.tenant_code, args.submission_ids, args.limit
                    )
                elif sub_type == "feedback":
                    targets[sub_type] = await fetch_feedback_records(
                        conn, args.tenant_code, args.submission_ids, args.limit
                    )
                summary["matched"][sub_type] = {
                    "count": len(targets[sub_type]),
                    "sample_ids": [r["submission_id"] for r in targets[sub_type][:5]],
                }

            if not args.apply:
                return summary

            for sub_type in ("story", "discussion"):
                if sub_type in targets:
                    summary["retried"][sub_type] = await backfill_story_or_discussion(
                        conn, sub_type, list(targets[sub_type]), args, summary["errors"]
                    )

            if "feedback" in targets and targets["feedback"]:
                summary["retried"]["feedback"] = await backfill_feedback(
                    conn, list(targets["feedback"]), args.api_url, summary["errors"]
                )
    finally:
        await pool.close()
    return summary


def build_cli_parser() -> argparse.ArgumentParser:
    """Build the command-line argument parser for the backfill script."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tenant-code", help="only this tenant (default: every tenant)")
    parser.add_argument("--types", nargs="+", choices=["story", "discussion", "feedback"],
                        default=["story", "discussion", "feedback"],
                        help="submission types to backfill")
    parser.add_argument("--submission-ids", nargs="+", help="only these submission_ids")
    parser.add_argument("--limit", type=int, help="max records per type")
    parser.add_argument("--api-url", default="http://localhost:8000/v1/retry-step",
                        help="retry-step endpoint URL")
    parser.add_argument("--batch-size", type=int, default=10,
                        help="story/discussion batch size while polling Temporal")
    parser.add_argument("--wait-timeout", type=int, default=180,
                        help="seconds to wait per batch for Temporal completion")
    parser.add_argument("--apply", action="store_true",
                        help="execute backfill (without it: dry run)")
    return parser


def main(argv=None) -> int:
    """CLI entry point."""
    args = build_cli_parser().parse_args(argv)
    try:
        result = asyncio.run(run_backfill(args))
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print("APPLIED: PII v3 backfill" if result["applied"] else "DRY RUN: nothing was written")
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
