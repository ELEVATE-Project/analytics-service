"""
Real-Postgres tests of the backfill of existing story / discussion rows (migrate-scripts/backfill_session_fields.py).
SYNTHETIC data only.
"""
import json
import sys
from pathlib import Path

import pytest

import pg_support
from app.database.operations import insert_or_update_submission
from test_feedback_pii_masking_pg import _run as _run_pg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "migrate-scripts"))
from backfill_session_fields import apply_fills, fetch_rows_to_fill, plan_fills  # noqa: E402

DSN = pg_support.SERVER_URL
pytestmark = pytest.mark.skipif(DSN is None or DSN == "", reason=pg_support.SKIP_REASON)

EVENTS = Path(__file__).resolve().parent / "kafka_events" / "create"


def _run(body):
    """The shared PG runner. The statements of the story / discussion events are removed first, children before their
    parents: the runner's DELETE FROM submissions cascades into them all at once, which the statement trigger
    (promote_statement_child) refuses when a parent and its child go in the same statement."""
    async def wrapped(conn, pool):
        try:
            return await body(conn, pool)
        finally:
            await conn.execute("DELETE FROM statements WHERE parent_id IS NOT NULL")   # children first
            await conn.execute("DELETE FROM statements")
    return _run_pg(wrapped)


def _event(kind: str, submission_id: str):
    ev = json.loads((EVENTS / f"create_{kind}.json").read_text(encoding="utf-8"))
    ev["submissionId"] = submission_id
    ev["sessionId"] = f"sess-{kind}-{submission_id.replace(',', '')}"
    return ev


async def _fields(conn, table, sid):
    return await conn.fetchrow(
        f"SELECT t.id, t.title, t.completion_status, t.user_location, t.language, s.session_type, s.status "
        f"FROM {table} t JOIN submissions s USING (submission_id, tenant_code) WHERE t.submission_id = $1", sid)


async def _set(conn, table, sid, **values):
    for col, val in values.items():
        target = "submissions" if col == "session_type" else table
        await conn.execute(f"UPDATE {target} SET {col} = $2 WHERE submission_id = $1", sid, val)


def test_backfill_fills_only_empty_values_and_a_second_run_changes_nothing():
    async def body(conn, pool):
        await insert_or_update_submission(conn, _event("story", "9,030"))
        await insert_or_update_submission(conn, _event("discussion", "9,031"))
        await _set(conn, "story_submissions", "9,030", language=None)
        await _set(conn, "discussion_submissions", "9,031", completion_status="COMPLETED", language="ta",
                   session_type="kept-type")
        stored = await fetch_rows_to_fill(conn, "mitra")
        assert sorted(r["submission_id"] for r in stored) == ["9,030", "9,031"]

        prod = [
            {"submission_id": "1", "session_id": "sess-story-9030", "session_status": "IN_PROGRESS",
             "session_type": "normal", "user_location": "Town, State", "language": "hi"},
            {"submission_id": "2", "session_id": "sess-discussion-9031", "session_status": "IN_PROGRESS",
             "session_type": "guest-discussion", "user_location": "Village, State", "language": "kn"},
        ]
        fills, _ = plan_fills(stored, prod)
        await apply_fills(conn, "mitra", fills)

        story = await _fields(conn, "story_submissions", "9,030")
        disc = await _fields(conn, "discussion_submissions", "9,031")
        assert (story["completion_status"], story["session_type"], story["user_location"]) == \
            ("IN_PROGRESS", "normal", "Town, State")
        assert story["language"] == "hi"
        # stored values are kept; only the empty location is filled
        assert (disc["completion_status"], disc["session_type"], disc["user_location"]) == \
            ("COMPLETED", "kept-type", "Village, State")
        assert disc["language"] == "ta"                                       # discussion language is never backfilled

        assert await fetch_rows_to_fill(conn, "mitra") == []                # nothing left to fill
        await apply_fills(conn, "mitra", fills)                              # applying again changes nothing
        assert await _fields(conn, "story_submissions", "9,030") == story
    _run(body)
