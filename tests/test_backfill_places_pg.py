"""
Real-Postgres tests of migrate-scripts/backfill_places.py: the dry run reads only the tenant's own district list, and
--apply does not deadlock with a live extraction save of the same session.

Opt-in: skipped unless FEEDBACK_TEST_DATABASE_URL names a Postgres server. Synthetic data only, no LLM call.
"""
import asyncio
import json

import asyncpg
import pytest
import pg_support

from test_backfill_places import script

DSN = pg_support.SERVER_URL
pytestmark = pytest.mark.skipif(DSN is None, reason=pg_support.SKIP_REASON)


def _run(body):
    """Runs `body(conn)` on the scratch database: schema applied, two tenants with their own district list, one session."""
    async def main():
        conn = await asyncpg.connect(DSN)
        try:
            await conn.execute(pg_support.schema_sql())
            await conn.execute("DELETE FROM config_version; DELETE FROM config; DELETE FROM tenant")
            for tenant, district in (("mitra", "Bengaluru South"), ("other", "Ramanagara")):
                await conn.execute("INSERT INTO tenant (name, code) VALUES ($1, $1)", tenant)
                config_id = await conn.fetchval(
                    "INSERT INTO config (config_source, name, config_type, tenant_code, session_type) "
                    "VALUES ('any', 'district_list', 'district_list', $1, 'any') RETURNING id", tenant)
                await conn.execute(
                    "INSERT INTO config_version (config_id, version, is_active, config, created_by) "
                    "VALUES ($1, 1, TRUE, $2::jsonb, 'test')",
                    config_id, json.dumps({"states": {"Karnataka": {"districts": [district]}}}))
            await conn.execute("INSERT INTO submissions (session_id, submission_id, tenant_code, submission_type, state, district) "
                               "VALUES ('s1', 'sub1', 'mitra', 'feedback', 'Karnataka', 'Ramanagara')")
            await conn.execute("INSERT INTO feedback_extracted_data (submission_id, tenant_code, field_name, value, raw_value, status) "
                               "VALUES ('sub1', 'mitra', 'state', 'Karnataka', 'Karnataka', 'extracted'), "
                               "('sub1', 'mitra', 'district', 'Ramanagara', 'Ramanagara', 'extracted')")
            return await body(conn)
        finally:
            await conn.close()
    return asyncio.run(main())


def _plan_file(tmp_path):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps({"tenant_code": "mitra", "sessions": [{
        "session_id": "s1", "raw_state": "Karnataka", "raw_district": "Ramanagara",
        "old_state": "Karnataka", "old_district": "Ramanagara",
        "new_state": "Karnataka", "new_district": "Bengaluru South",
        "state_status": "extracted", "district_status": "extracted"}]}))
    return path


async def _saved(conn):
    return (await conn.fetchval("SELECT value FROM feedback_extracted_data WHERE submission_id = 'sub1' AND field_name = 'district'"),
            await conn.fetchval("SELECT district FROM submissions WHERE submission_id = 'sub1'"))


def test_the_list_of_another_tenant_does_not_make_an_old_name_official(tmp_path):
    async def body(conn):
        result = await script.prepare(conn, "mitra", False, None, None, 1, tmp_path)
        assert result["bad_sessions"] == 1
    _run(body)


def test_apply_writes_the_extracted_row_and_its_copy(tmp_path):
    async def body(conn):
        assert (await script.apply(conn, "mitra", _plan_file(tmp_path)))["rows_written"] == 1
        assert await _saved(conn) == ("Bengaluru South", "Bengaluru South")
    _run(body)


def test_apply_waits_for_a_live_save_of_the_same_session_and_then_skips_it(tmp_path):
    async def body(conn):
        live = await asyncpg.connect(DSN)
        try:
            transaction = live.transaction()
            await transaction.start()
            await live.execute("SELECT 1 FROM submissions WHERE submission_id = 'sub1' FOR NO KEY UPDATE")
            applying = asyncio.create_task(script.apply(conn, "mitra", _plan_file(tmp_path)))
            await asyncio.sleep(0.5)                   # the apply now waits for the live save
            assert not applying.done()
            await live.execute("UPDATE feedback_extracted_data SET raw_value = 'near river' "
                               "WHERE submission_id = 'sub1' AND field_name = 'district'")
            await transaction.commit()
            result = await applying
        finally:
            await live.close()
        assert (result["sessions_updated"], result["changed_since_dry_run"]) == (0, 1)
        assert await _saved(conn) == ("Ramanagara", "Ramanagara")
    _run(body)
