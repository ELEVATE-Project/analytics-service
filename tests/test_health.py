"""
GET /health (app/services/health.py): a report of every dependency with a short timeout, an overall status, no secrets.
Pure tests: the checks are replaced by fakes, or the network objects they use are.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from app.services import health as h


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _fresh_cache():
    h.clear_cache()
    yield
    h.clear_cache()


def _fakes(monkeypatch, **statuses):
    """Replace every check by one that answers `statuses[name]` (default up); returns the list of names that were called."""
    called = []
    checks = {}
    extras = {"kafka": {"consumer_group": {"state": "STABLE", "members": 1}}, "temporal": {"workflow_pollers": 1}}
    for name in h.CHECKS:
        status = statuses.get(name, h.UP)

        async def check(name=name, status=status):
            called.append(name)
            return {"status": status, **extras.get(name, {})}
        checks[name] = check
    monkeypatch.setattr(h, "CHECKS", checks)
    return called


def _report():
    response = _run(h.health_response())
    return response.status_code, json.loads(response.body)


# ------------------------------------------------------------------------------------------------ overall status

def test_everything_up_is_healthy_and_lists_every_dependency(monkeypatch):
    _fakes(monkeypatch)
    code, report = _report()
    assert (code, report["status"]) == (200, "healthy")
    assert set(report["dependencies"]) == {"postgres", "kafka", "temporal", "taas", "llm", "storage"}
    assert all("latency_ms" in d for d in report["dependencies"].values())
    assert report["components"]["consumer"]["status"] == "up" and report["components"]["worker"]["status"] == "up"
    assert "consumer_running" not in report and "worker_running" not in report       # no longer read from the process mode


def test_postgres_down_is_unhealthy_with_http_503(monkeypatch):
    _fakes(monkeypatch, postgres=h.DOWN)
    code, report = _report()
    assert (code, report["status"]) == (503, "unhealthy")


@pytest.mark.parametrize("name", ["kafka", "temporal", "taas"])
def test_any_other_dependency_down_is_degraded_but_still_http_200(monkeypatch, name):
    _fakes(monkeypatch, **{name: h.DOWN})
    code, report = _report()
    assert (code, report["status"]) == (200, "degraded")


@pytest.mark.parametrize("name, status", [("temporal", h.DEGRADED), ("kafka", h.DEGRADED), ("llm", h.MISCONFIGURED)])
def test_a_dependency_that_answers_but_lacks_something_is_degraded(monkeypatch, name, status):
    _fakes(monkeypatch, **{name: status})
    assert _report()[1]["status"] == "degraded"


def test_a_dependency_that_is_not_configured_does_not_degrade_the_service(monkeypatch):
    _fakes(monkeypatch, taas=h.NOT_CONFIGURED, storage=h.NOT_CONFIGURED, llm=h.CONFIGURED)
    assert _report()[1]["status"] == "healthy"


def test_the_consumer_is_read_from_the_kafka_consumer_group_not_from_how_a_process_was_started():
    up = h.consumer_status({"status": "up", "consumer_group": {"state": "STABLE", "members": 2}})
    assert up == {"status": "up", "members": 2, "group_state": "STABLE"}
    assert h.consumer_status({"status": "up", "consumer_group": {"state": "PREPARING_REBALANCING", "members": 1}})["status"] == "up"
    for state in ("PREPARING_REBALANCING", "COMPLETING_REBALANCING"):               # the real names of confluent_kafka.ConsumerGroupState
        assert h.consumer_status({"status": "up", "consumer_group": {"state": state, "members": 2}})["status"] == "up"
    for state, members in [("EMPTY", 0), ("DEAD", 0), ("STABLE", 0)]:
        down = h.consumer_status({"status": "up", "consumer_group": {"state": state, "members": members}})
        assert down["status"] == "down" and down["error"] == "no consumer in the group"
    assert h.consumer_status({"status": "up"})["status"] == "unknown"                 # the group could not be read
    assert h.consumer_status({"status": "down", "error": "x"})["status"] == "unknown"  # Kafka itself cannot be asked


def test_the_worker_is_read_from_the_temporal_pollers_not_from_how_a_process_was_started():
    assert h.worker_status({"status": "up", "workflow_pollers": 3}) == {"status": "up", "pollers": 3}
    assert h.worker_status({"status": "degraded", "workflow_pollers": 0})["status"] == "down"
    assert h.worker_status({"status": "down", "error": "x"})["status"] == "unknown"


def test_a_consumer_or_worker_that_is_down_or_unknown_makes_the_service_degraded_not_unhealthy(monkeypatch):
    called = _fakes(monkeypatch)
    monkeypatch.setitem(h.CHECKS, "kafka", _constant({"status": "up", "consumer_group": {"state": "EMPTY", "members": 0}}))
    code, report = _report()
    assert (code, report["status"], report["components"]["consumer"]["status"]) == (200, "degraded", "down")
    h.clear_cache()
    _fakes(monkeypatch)
    monkeypatch.setitem(h.CHECKS, "temporal", _constant({"status": "degraded", "workflow_pollers": 0}))
    code, report = _report()
    assert (code, report["status"], report["components"]["worker"]["status"]) == (200, "degraded", "down")


def _constant(answer):
    async def check():
        return dict(answer)
    return check


# ------------------------------------------------------------------------------------------------ safety of the output

def test_a_failing_check_shows_the_class_of_the_error_and_never_its_text(monkeypatch):
    _fakes(monkeypatch)

    async def leaks():
        raise ConnectionError("could not connect to postgresql://admin:s3cret@db.internal:5432/x")
    monkeypatch.setitem(h.CHECKS, "postgres", leaks)
    code, report = _report()
    assert report["dependencies"]["postgres"]["status"] == "down"
    assert report["dependencies"]["postgres"]["error"] == "ConnectionError"
    assert "s3cret" not in json.dumps(report) and "db.internal" not in json.dumps(report)
    assert code == 503


def test_a_check_that_hangs_is_down_with_timeout_and_does_not_hold_the_others(monkeypatch):
    _fakes(monkeypatch)
    monkeypatch.setattr(h, "CHECK_TIMEOUT_SECONDS", 0.05)

    async def hangs():
        await asyncio.sleep(30)
    monkeypatch.setitem(h.CHECKS, "kafka", hangs)
    code, report = _report()
    assert report["dependencies"]["kafka"] == {**report["dependencies"]["kafka"], "status": "down", "error": "timeout"}
    assert report["dependencies"]["postgres"]["status"] == "up"
    assert (code, report["status"]) == (200, "degraded")


def test_the_checks_are_kept_for_a_few_seconds_so_that_probes_cannot_hammer_the_dependencies(monkeypatch):
    called = _fakes(monkeypatch)
    _report(); _report(); _report()
    assert len(called) == len(h.CHECKS)               # once each, not three times
    monkeypatch.setattr(h, "CACHE_SECONDS", 0)
    _report()
    assert len(called) == 2 * len(h.CHECKS)


# ------------------------------------------------------------------------------------------------ the checks themselves

class _Connection:
    def __init__(self, pool):
        self.pool, self.terminated, self.detached = pool, False, False

    async def fetchval(self, sql, timeout=None):
        self.pool.queries.append(sql)
        if self.pool.query_hangs:
            await asyncio.sleep(30)
        return 1

    def terminate(self):
        if self.detached:
            raise RuntimeError("Connection proxy has been detached")        # asyncpg raises InterfaceError here
        self.terminated = True


class _Pool:
    def __init__(self, acquire_fails=False, query_hangs=False, release_hangs=False):
        self.acquire_fails, self.query_hangs, self.release_hangs = acquire_fails, query_hangs, release_hangs
        self.queries, self.connections, self.released, self.timeouts = [], [], 0, []

    async def acquire(self, timeout=None):
        self.timeouts.append(timeout)
        if self.acquire_fails:
            raise OSError("pool exhausted")
        connection = _Connection(self)
        self.connections.append(connection)
        return connection

    async def release(self, connection, timeout=None):
        self.timeouts.append(timeout)
        self.released += 1
        if self.release_hangs:
            await asyncio.sleep(30)


def _with_pool(pool, scenario):
    from app.database.db import db

    async def run():
        db.pool = pool
        try:
            return await scenario()
        finally:
            db.pool = None
    return _run(run())


def test_postgres_is_down_without_a_pool_and_up_when_select_1_answers():
    async def no_pool():
        return await h.check_postgres()
    assert _with_pool(None, no_pool)["status"] == "down"
    pool = _Pool()
    assert _with_pool(pool, h.check_postgres) == {"status": "up"}
    assert pool.queries == ["SELECT 1"] and pool.released == 1 and not pool.connections[0].terminated
    assert pool.timeouts == [h.POSTGRES_STEP_TIMEOUT_SECONDS] * 2          # acquire and release are bounded too


def test_a_hung_query_is_cut_and_its_connection_is_closed_not_returned_to_the_pool(monkeypatch):
    monkeypatch.setattr(h, "POSTGRES_STEP_TIMEOUT_SECONDS", 0.05)
    pool = _Pool(query_hangs=True)

    async def scenario():
        # the connection's own timeout does not fire on the fake: the outer limit does, and the clean-up still runs
        try:
            await asyncio.wait_for(h.check_postgres(), timeout=0.1)
        except asyncio.TimeoutError:
            pass
    _with_pool(pool, scenario)
    assert pool.connections[0].terminated is True and pool.released == 1


def test_a_release_that_hangs_does_not_keep_the_check_waiting(monkeypatch):
    monkeypatch.setattr(h, "POSTGRES_STEP_TIMEOUT_SECONDS", 0.05)
    pool = _Pool(release_hangs=True)

    async def scenario():
        async def hang_release(connection, timeout=None):
            pool.timeouts.append(timeout)
            await asyncio.wait_for(asyncio.sleep(30), timeout=timeout)       # what asyncpg does with its timeout argument
        pool.release = hang_release
        return await asyncio.wait_for(h.check_postgres(), timeout=1.0)
    assert _with_pool(pool, scenario) == {"status": "up"}                    # the query answered: Postgres is up
    assert pool.connections[0].terminated is True                            # the connection that would not be released is dropped


def test_a_release_that_timed_out_inside_asyncpg_has_already_detached_the_proxy(monkeypatch):
    pool = _Pool()

    async def scenario():
        async def release_like_asyncpg(connection, timeout=None):
            # asyncpg 0.29: a reset that exceeds the timeout terminates the connection and detaches the proxy, then raises
            connection.terminated, connection.detached = True, True
            raise asyncio.TimeoutError()
        pool.release = release_like_asyncpg
        return await h.check_postgres()
    assert _with_pool(pool, scenario) == {"status": "up"}                    # the query answered; the second terminate() is harmless


def test_a_failing_acquire_is_reported_by_the_class_of_the_error(monkeypatch):
    _fakes(monkeypatch)
    pool = _Pool(acquire_fails=True)

    async def scenario():
        return await h._run(h.check_postgres)
    result = _with_pool(pool, scenario)
    assert result["status"] == "down" and result["error"] == "OSError"


def test_kafka_is_down_with_no_broker_degraded_without_the_topic_and_up_with_both(monkeypatch):
    for probe, expected in [((0, False, None), "down"), ((1, False, None), "degraded"), ((1, True, ("STABLE", 1)), "up")]:
        monkeypatch.setattr(h, "_kafka_probe", lambda probe=probe: probe)
        result = _run(h.check_kafka())
        assert result["status"] == expected
    assert result["brokers"] == 1 and result["ingestion_topic"] == "present"
    assert result["consumer_group"] == {"state": "STABLE", "members": 1}
    monkeypatch.setattr(h, "_kafka_probe", lambda: (1, True, None))
    assert "consumer_group" not in _run(h.check_kafka())          # the broker answered, the group could not be read


def _temporal(monkeypatch, serving=True, pollers=1):
    import app.temporal.client as client_module
    requests = []

    async def describe(request, timeout=None):
        requests.append(request)
        return SimpleNamespace(pollers=[object()] * pollers)

    async def check_health(timeout=None):
        return serving
    client = SimpleNamespace(service_client=SimpleNamespace(check_health=check_health),
                             workflow_service=SimpleNamespace(describe_task_queue=describe))

    async def get_client():
        return client
    monkeypatch.setattr(client_module, "get_temporal_client", get_client)
    return requests


def test_temporal_is_up_with_a_polling_worker_degraded_without_one_and_down_when_not_serving(monkeypatch):
    requests = _temporal(monkeypatch, pollers=2)
    assert _run(h.check_temporal()) == {"status": "up", "workflow_pollers": 2}
    assert requests[0].task_queue.name == h.settings.TEMPORAL_QUEUE and requests[0].namespace == h.settings.TEMPORAL_NAMESPACE
    _temporal(monkeypatch, pollers=0)
    assert _run(h.check_temporal())["status"] == "degraded"
    _temporal(monkeypatch, serving=False)
    assert _run(h.check_temporal())["status"] == "down"


def test_taas_is_not_configured_without_a_url_and_follows_its_own_health_endpoint(monkeypatch):
    monkeypatch.setattr(h.settings, "TAAS_URL", "")
    assert _run(h.check_taas()) == {"status": "not_configured"}
    monkeypatch.setattr(h.settings, "TAAS_URL", "http://taas.example/")
    seen = []

    class _Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url):
            seen.append(url)
            return SimpleNamespace(status_code=code)
    monkeypatch.setattr(h.httpx, "AsyncClient", _Client)
    code = 200
    assert _run(h.check_taas()) == {"status": "up"}
    assert seen == ["http://taas.example/health"]
    code = 503
    assert _run(h.check_taas()) == {"status": "down", "error": "HTTP 503"}
    assert "taas.example" not in json.dumps(_run(h.check_taas()))


def test_the_llm_check_reads_settings_only_and_never_shows_a_key(monkeypatch):
    monkeypatch.setattr(h.settings, "LLM_PROVIDER", "openrouter")
    monkeypatch.setattr(h.settings, "OPENROUTER_API_KEY", "sk-secret")
    result = _run(h.check_llm())
    assert result == {"status": "configured", "provider": "openrouter", "credentials_set": True}
    monkeypatch.setattr(h.settings, "OPENROUTER_API_KEY", "  ")
    assert _run(h.check_llm())["status"] == "misconfigured"
    monkeypatch.setattr(h.settings, "LLM_PROVIDER", "bedrock")
    monkeypatch.setattr(h.settings, "BEDROCK_REGION", "ap-south-1")
    monkeypatch.setattr(h.settings, "BEDROCK_ACCESS_KEY_ID", "AKIAEXAMPLE")
    monkeypatch.setattr(h.settings, "BEDROCK_SECRET_ACCESS_KEY", "")
    result = _run(h.check_llm())
    assert result["status"] == "misconfigured" and "AKIAEXAMPLE" not in json.dumps(result)


def test_the_storage_check_reports_the_provider_and_whether_the_buckets_are_named_but_not_their_names(monkeypatch):
    monkeypatch.setattr(h.settings, "STORAGE_PROVIDER", "aws")
    monkeypatch.setattr(h.settings, "STORAGE_PRIVATE_BUCKET", "my-private-bucket")
    monkeypatch.setattr(h.settings, "STORAGE_PUBLIC_BUCKET", "")
    result = _run(h.check_storage())
    assert result == {"status": "configured", "provider": "aws", "private_bucket_set": True, "public_bucket_set": False}
    monkeypatch.setattr(h.settings, "STORAGE_PRIVATE_BUCKET", "")
    assert _run(h.check_storage())["status"] == "not_configured"


def test_a_burst_of_requests_on_a_cold_cache_runs_the_checks_once(monkeypatch):
    called = _fakes(monkeypatch)

    async def slow():
        called.append("postgres")
        await asyncio.sleep(0.05)
        return {"status": "up"}
    monkeypatch.setitem(h.CHECKS, "postgres", slow)

    async def burst():
        return await asyncio.gather(*(h.build_health_report() for _ in range(50)))
    reports = _run(burst())
    assert len(called) == len(h.CHECKS)               # one refresh for 50 callers, not 50
    assert len({r["checked_at"] for r in reports}) == 1


def test_checked_at_is_when_the_checks_ran_not_when_the_cached_answer_was_given(monkeypatch):
    _fakes(monkeypatch)
    first = _report()[1]["checked_at"]
    monkeypatch.setattr(h, "datetime", SimpleNamespace(now=lambda tz=None: (_ for _ in ()).throw(AssertionError("clock read"))))
    assert _report()[1]["checked_at"] == first        # served from the cache: the stored time, no new clock reading


def test_the_group_states_are_names_that_the_kafka_library_really_has():
    from confluent_kafka import ConsumerGroupState
    assert set(h.GROUP_ACTIVE_STATES) <= {state.name for state in ConsumerGroupState}
