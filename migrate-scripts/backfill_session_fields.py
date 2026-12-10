#!/usr/bin/env python3
"""
Fill the empty completion_status, session_type, user_location and (story) language of the story / discussion rows
already in analytics, from prod, matched on session_id, for our sessions only.

    python migrate-scripts/backfill_session_fields.py            # dry run: counts only
    python migrate-scripts/backfill_session_fields.py --apply    # write
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from migrate import (  # noqa: E402
    BASE_DIR, Config, MetabaseClient, RunIdFilter, asyncpg, clean_empty, format_sql, setup_logging,
)

TABLES = {"story": "story_submissions", "discussion": "discussion_submissions"}
FIELDS = ("completion_status", "session_type", "user_location", "language")
STORY_ONLY_FIELDS = ("language",)


def fetch_session_sync_rows(source: MetabaseClient, cfg: Config, session_ids: list[str]) -> list[dict]:
    """session_sync.sql for the given session ids, in batches."""
    sql = (BASE_DIR / "session_sync.sql").read_text(encoding="utf-8")
    rows: list[dict] = []
    for i in range(0, len(session_ids), cfg.batch_size):
        batch = ", ".join("'" + s.replace("'", "''") + "'" for s in session_ids[i:i + cfg.batch_size])
        query = sql.replace("%(session_ids)s::text[]", f"ARRAY[{batch}]::text[]")
        rows.extend(source.execute_query(format_sql(query, {"discussion_types": cfg.discussion_types})))
    return rows


async def fetch_rows_to_fill(conn, tenant_code: str) -> list[dict]:
    rows: list[dict] = []
    for sub_type, table in TABLES.items():
        is_story = sub_type == "story"
        language = "t.language" if is_story else "NULL::text AS language"
        language_empty = "OR NULLIF(btrim(t.language), '') IS NULL" if is_story else ""
        found = await conn.fetch(
            f"""
            SELECT t.submission_id, s.session_id, s.session_type, t.completion_status, t.user_location, {language}
            FROM {table} t
            JOIN submissions s ON s.submission_id = t.submission_id AND s.tenant_code = t.tenant_code
            WHERE t.tenant_code = $1
              AND (NULLIF(btrim(s.session_type), '') IS NULL
                   OR NULLIF(btrim(t.completion_status), '') IS NULL
                   OR NULLIF(btrim(t.user_location), '') IS NULL
                   {language_empty})
            """,
            tenant_code,
        )
        rows.extend({**dict(r), "submission_type": sub_type} for r in found)
    return rows


def plan_fills(stored_rows: list[dict], prod_rows: list[dict]) -> tuple[list[dict], Counter]:
    prod = {clean_empty(r.get("session_id")): r for r in prod_rows if clean_empty(r.get("session_id"))}
    fills: list[dict] = []
    counts: Counter = Counter()
    for stored in stored_rows:
        session_id = clean_empty(stored.get("session_id"))
        if session_id is None:
            counts["no_session_id"] += 1
            continue
        row = prod.get(session_id)
        if row is None:
            counts["missing_in_prod"] += 1
            continue
        prod_values = {
            "completion_status": row.get("session_status"),
            "session_type": row.get("session_type"),
            "user_location": row.get("user_location"),
            "language": clean_empty(row.get("language")) or "en",
        }
        fill = {"submission_id": stored["submission_id"], "submission_type": stored["submission_type"]}
        for field in FIELDS:
            if field in STORY_ONLY_FIELDS and stored["submission_type"] != "story":
                continue
            if clean_empty(stored.get(field)) is None and clean_empty(prod_values[field]) is not None:
                fill[field] = prod_values[field] if field == "user_location" else clean_empty(prod_values[field])
                counts[f"fill_{field}"] += 1
        if len(fill) > 2:
            fills.append(fill)
            counts["rows_to_update"] += 1
        else:
            counts["nothing_in_prod_to_fill"] += 1
    return fills, counts


async def apply_fills(conn, tenant_code: str, fills: list[dict]) -> None:
    async with conn.transaction():
        for fill in fills:
            table = TABLES[fill["submission_type"]]
            await conn.execute(
                f"""
                UPDATE {table} SET
                    completion_status = CASE WHEN NULLIF(btrim(completion_status), '') IS NULL
                                             THEN COALESCE($3, completion_status) ELSE completion_status END,
                    user_location     = CASE WHEN NULLIF(btrim(user_location), '') IS NULL
                                             THEN COALESCE($4, user_location) ELSE user_location END
                WHERE submission_id = $1 AND tenant_code = $2
                  AND ($3::text IS NOT NULL OR $4::text IS NOT NULL)
                """,
                fill["submission_id"], tenant_code, fill.get("completion_status"), fill.get("user_location"),
            )
            if fill.get("language") is not None:
                await conn.execute(
                    """
                    UPDATE story_submissions SET language = $3
                    WHERE submission_id = $1 AND tenant_code = $2 AND NULLIF(btrim(language), '') IS NULL
                    """,
                    fill["submission_id"], tenant_code, fill["language"],
                )
            if fill.get("session_type") is not None:
                await conn.execute(
                    """
                    UPDATE submissions SET session_type = $3
                    WHERE submission_id = $1 AND tenant_code = $2 AND NULLIF(btrim(session_type), '') IS NULL
                    """,
                    fill["submission_id"], tenant_code, fill["session_type"],
                )


async def run(cfg: Config, source: MetabaseClient, log, apply: bool) -> dict:
    conn = await asyncpg.connect(cfg.analytics_db_url, timeout=10)
    try:
        stored = await fetch_rows_to_fill(conn, cfg.target_tenant_code)
        log.info("Found %d story/discussion row(s) with an empty field in Analytics DB.", len(stored))
        session_ids = sorted({clean_empty(r["session_id"]) for r in stored if clean_empty(r["session_id"])})
        prod_rows = fetch_session_sync_rows(source, cfg, session_ids) if session_ids else []
        log.info("Mitra returned %d row(s) for %d session(s).", len(prod_rows), len(session_ids))
        fills, counts = plan_fills(stored, prod_rows)
        if apply and fills:
            await apply_fills(conn, cfg.target_tenant_code, fills)
        return {"applied": bool(apply), "rows_checked": len(stored), **dict(sorted(counts.items()))}
    finally:
        await conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="write the values; without it nothing is written (dry run)")
    args = ap.parse_args()

    cfg = Config()
    log = setup_logging(cfg)
    RunIdFilter.run_id = "backfill"
    if asyncpg is None:
        log.error("asyncpg is required to connect to the Analytics DB.")
        return 1
    if not (cfg.metabase_url and cfg.metabase_api_key):
        log.error("METABASE_API_KEY (with METABASE_URL) not configured.")
        return 1
    source = MetabaseClient(cfg, log)
    source.login()
    try:
        result = asyncio.run(run(cfg, source, log, args.apply))
    except Exception:
        log.exception("Backfill crashed; nothing was committed.")
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
