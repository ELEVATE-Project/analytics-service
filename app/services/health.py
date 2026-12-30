"""
Health report of the web process (`GET /health`): what the service depends on, each one checked with a short timeout.

  * postgres  - a `SELECT 1` on the web process's own pool;
  * kafka     - the broker answers a metadata request, and the ingestion topic exists;
  * temporal  - the server answers its health check;
  * taas      - Translation as a Service answers its own /health (not_configured when TAAS_URL is empty);
  * llm       - settings only: which provider and whether its credentials are set. NO call is made (a call costs money);
  * storage   - settings only: provider and whether the buckets are named. No call is made.

The two services of this project that run elsewhere are read from the dependencies, NOT from the mode a process was
started with (that says nothing about the other machines):

  * consumer  - the Kafka consumer group has at least one member (Kafka knows it, wherever the consumer runs);
  * worker    - at least one worker polls the Temporal workflow queue (Temporal knows it, wherever the worker runs).
    The queue can be shared with another environment (TEMPORAL_QUEUE): its workers count here too.

Statuses of one dependency: up, down, degraded (answers, but something is missing: no worker polling, no ingestion topic),
not_configured, configured, misconfigured; a consumer or worker is up, down, or unknown (its dependency cannot
be asked). The overall status is:

  * unhealthy  (HTTP 503) - Postgres is down: the API cannot do anything without it;
  * degraded   (HTTP 200) - any other dependency, the consumer or the worker is down, degraded, unknown or misconfigured: the API still answers, and a
                            liveness probe must not restart the web process for the outage of a service it does not own;
  * healthy    (HTTP 200) - all of them are up or configured.

The output never holds a URL, a host, a credential or the text of an exception: only the exception's class name.
The result of the checks is kept for CACHE_SECONDS, so a probe that calls often (or anyone, the endpoint is public) cannot
make the service open connections to its dependencies for every request. """
import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

import httpx
from fastapi.responses import JSONResponse

from app.config import settings

logger = logging.getLogger("analytics_service.health")

CHECK_TIMEOUT_SECONDS = 4.0        # one dependency, whatever it does; the checks run side by side
POSTGRES_STEP_TIMEOUT_SECONDS = 1.2      # acquire, query and release each, three steps inside the 4 seconds
KAFKA_METADATA_TIMEOUT_SECONDS = 1.8     # the broker metadata, then the consumer group: two requests inside the 4 seconds
TEMPORAL_RPC_TIMEOUT_SECONDS = 2.5
CACHE_SECONDS = 5.0

UP, DOWN, DEGRADED, UNKNOWN = "up", "down", "degraded", "unknown"
NOT_CONFIGURED, CONFIGURED, MISCONFIGURED = "not_configured", "configured", "misconfigured"
HEALTHY, UNHEALTHY = "healthy", "unhealthy"          # the overall status; DEGRADED is the third value

CRITICAL_DEPENDENCIES = ("postgres",)               # down: overall unhealthy and HTTP 503
GROUP_ACTIVE_STATES = ("STABLE", "PREPARING_REBALANCING", "COMPLETING_REBALANCING")   # confluent_kafka.ConsumerGroupState names; a group with members in one of these is running

Check = Callable[[], Awaitable[Dict[str, Any]]]


def _text_set(value: Any) -> bool:
    return isinstance(value, str) and len(value.strip()) > 0


# ------------------------------------------------------------------------------------------------ the checks

def _drop_connection(connection: Any) -> None:
    """Close a connection for good. asyncpg's pool.release() already terminates a connection whose reset timed out and detaches
    the proxy from it, so a second terminate() raises InterfaceError: that one is nothing to report, the connection is gone."""
    try:
        connection.terminate()
    except Exception:  # noqa: BLE001 - already terminated and detached by the pool
        pass


async def check_postgres() -> Dict[str, Any]:
    """SELECT 1 on a pooled connection. Acquiring, querying and RELEASING each have a time limit of their own: the release of
    a connection whose query hung would otherwise wait for it, and the outer timeout only returns after that cleanup."""
    from app.database.db import db
    pool = db.pool
    if pool is None:
        return {"status": DOWN, "error": "pool not connected"}
    connection = await pool.acquire(timeout=POSTGRES_STEP_TIMEOUT_SECONDS)
    try:
        await connection.fetchval("SELECT 1", timeout=POSTGRES_STEP_TIMEOUT_SECONDS)
    except BaseException:
        _drop_connection(connection)   # a connection with a failed or cancelled query is closed, never given back to the pool
        raise
    finally:
        try:
            await pool.release(connection, timeout=POSTGRES_STEP_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 - the query answered; only the clean-up failed, so the connection is dropped
            _drop_connection(connection)
    return {"status": UP}


def _kafka_probe() -> Tuple[int, bool, Optional[Tuple[str, int]]]:
    """(brokers, the ingestion topic exists, (state, members) of the consumer group or None when it could not be read)."""
    from confluent_kafka.admin import AdminClient
    # log_level 0: librdkafka would otherwise write its own connection error to the log on every probe while Kafka is down
    admin = AdminClient({"bootstrap.servers": settings.KAFKA_BOOTSTRAP_SERVERS, "log_level": 0})
    metadata = admin.list_topics(timeout=KAFKA_METADATA_TIMEOUT_SECONDS)
    group: Optional[Tuple[str, int]] = None
    if len(metadata.brokers) > 0:
        try:
            futures = admin.describe_consumer_groups([settings.KAFKA_GROUP_ID], request_timeout=KAFKA_METADATA_TIMEOUT_SECONDS)
            description = futures[settings.KAFKA_GROUP_ID].result(timeout=KAFKA_METADATA_TIMEOUT_SECONDS + 0.5)
            group = (description.state.name, len(description.members))
        except Exception:  # noqa: BLE001 - the broker answered; only the group could not be read
            group = None
    return len(metadata.brokers), settings.KAFKA_TOPIC_INGESTION in metadata.topics, group


async def check_kafka() -> Dict[str, Any]:
    brokers, topic_exists, group = await asyncio.to_thread(_kafka_probe)
    if brokers == 0:
        return {"status": DOWN, "error": "no broker answered"}
    result: Dict[str, Any] = {
        "status": UP if topic_exists else DEGRADED,
        "brokers": brokers,
        "ingestion_topic": "present" if topic_exists else "missing",
    }
    if group is not None:
        result["consumer_group"] = {"state": group[0], "members": group[1]}
    return result


async def check_temporal() -> Dict[str, Any]:
    from temporalio.api.enums.v1 import TaskQueueType
    from temporalio.api.taskqueue.v1 import TaskQueue
    from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest

    from app.temporal.client import get_temporal_client

    client = await get_temporal_client()
    if not await client.service_client.check_health(timeout=timedelta(seconds=TEMPORAL_RPC_TIMEOUT_SECONDS)):
        return {"status": DOWN, "error": "the server reports itself not serving"}
    response = await client.workflow_service.describe_task_queue(
        DescribeTaskQueueRequest(
            namespace=settings.TEMPORAL_NAMESPACE,
            task_queue=TaskQueue(name=settings.TEMPORAL_QUEUE),
            task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW,
        ),
        timeout=timedelta(seconds=TEMPORAL_RPC_TIMEOUT_SECONDS),
    )
    pollers = len(response.pollers)
    if pollers == 0:
        return {"status": DEGRADED, "workflow_pollers": 0, "error": "no worker polls the workflow queue"}
    return {"status": UP, "workflow_pollers": pollers}


async def check_taas() -> Dict[str, Any]:
    if not _text_set(settings.TAAS_URL):
        return {"status": NOT_CONFIGURED}
    async with httpx.AsyncClient(timeout=CHECK_TIMEOUT_SECONDS) as client:
        response = await client.get(settings.TAAS_URL.rstrip("/") + "/health")
    if response.status_code != 200:
        return {"status": DOWN, "error": f"HTTP {response.status_code}"}
    return {"status": UP}


async def check_llm() -> Dict[str, Any]:
    provider = settings.LLM_PROVIDER
    if provider == "bedrock":
        credentials = (_text_set(settings.BEDROCK_REGION) and _text_set(settings.BEDROCK_ACCESS_KEY_ID)
                       and _text_set(settings.BEDROCK_SECRET_ACCESS_KEY))
    else:
        credentials = _text_set(settings.OPENROUTER_API_KEY)
    return {"status": CONFIGURED if credentials else MISCONFIGURED, "provider": provider, "credentials_set": credentials}


async def check_storage() -> Dict[str, Any]:
    private_bucket = _text_set(settings.STORAGE_PRIVATE_BUCKET)
    public_bucket = _text_set(settings.STORAGE_PUBLIC_BUCKET)
    return {
        "status": CONFIGURED if private_bucket else NOT_CONFIGURED,
        "provider": settings.STORAGE_PROVIDER,
        "private_bucket_set": private_bucket,
        "public_bucket_set": public_bucket,
    }


CHECKS: Dict[str, Check] = {
    "postgres": check_postgres,
    "kafka": check_kafka,
    "temporal": check_temporal,
    "taas": check_taas,
    "llm": check_llm,
    "storage": check_storage,
}


# ------------------------------------------------------------------------------------------------ the report

async def _run(check: Check) -> Dict[str, Any]:
    """One check with the timeout; a failure is `down` with the CLASS of the error only (a message can hold a host or a key)."""
    started = time.perf_counter()
    try:
        result = await asyncio.wait_for(check(), timeout=CHECK_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        result = {"status": DOWN, "error": "timeout"}
    except Exception as exc:  # noqa: BLE001 - a health check must report, never raise
        result = {"status": DOWN, "error": type(exc).__name__}
    result["latency_ms"] = round((time.perf_counter() - started) * 1000)
    return result


def consumer_status(kafka: Dict[str, Any]) -> Dict[str, Any]:
    """The Kafka consumer, as the consumer group of the broker shows it (not as a process says it runs)."""
    if kafka.get("status") == DOWN:
        return {"status": UNKNOWN, "error": "Kafka cannot be asked"}
    group = kafka.get("consumer_group")
    if group is None:
        return {"status": UNKNOWN, "error": "the consumer group could not be read"}
    if group["members"] > 0 and group["state"] in GROUP_ACTIVE_STATES:
        return {"status": UP, "members": group["members"], "group_state": group["state"]}
    return {"status": DOWN, "members": group["members"], "group_state": group["state"], "error": "no consumer in the group"}


def worker_status(temporal: Dict[str, Any]) -> Dict[str, Any]:
    """The Temporal worker, as the task queue of the server shows it (not as a process says it runs)."""
    pollers = temporal.get("workflow_pollers")
    if temporal.get("status") == DOWN or pollers is None:
        return {"status": UNKNOWN, "error": "Temporal cannot be asked"}
    if pollers > 0:
        return {"status": UP, "pollers": pollers}
    return {"status": DOWN, "pollers": 0, "error": "no worker polls the workflow queue"}


def components_of(dependencies: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {"consumer": consumer_status(dependencies.get("kafka", {})), "worker": worker_status(dependencies.get("temporal", {}))}


def overall_status(dependencies: Dict[str, Dict[str, Any]], components: Optional[Dict[str, Dict[str, Any]]] = None) -> str:
    if any(dependencies[name]["status"] == DOWN for name in CRITICAL_DEPENDENCIES if name in dependencies):
        return UNHEALTHY
    everything = [*dependencies.values(), *(components or {}).values()]
    if any(d["status"] in (DOWN, DEGRADED, MISCONFIGURED, UNKNOWN) for d in everything):
        return DEGRADED
    return HEALTHY


# (monotonic time, wall-clock time of the checks, their results) and the refresh that is running now, if any
_cache: Optional[Tuple[float, str, Dict[str, Dict[str, Any]]]] = None
_refresh: Optional["asyncio.Task[Tuple[str, Dict[str, Dict[str, Any]]]]"] = None


def clear_cache() -> None:
    global _cache, _refresh
    _cache = None
    _refresh = None


async def _run_all() -> Tuple[str, Dict[str, Dict[str, Any]]]:
    global _cache
    names = list(CHECKS)
    results = await asyncio.gather(*(_run(CHECKS[name]) for name in names))
    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    dependencies = dict(zip(names, results))
    _cache = (time.monotonic(), checked_at, dependencies)
    return checked_at, dependencies


async def check_dependencies() -> Tuple[str, Dict[str, Dict[str, Any]]]:
    """(when the checks ran, their results). One refresh at a time: callers that arrive while it runs wait for it."""
    global _refresh
    if _cache is not None and time.monotonic() - _cache[0] < CACHE_SECONDS:
        return _cache[1], _cache[2]
    loop = asyncio.get_running_loop()
    if _refresh is None or _refresh.done() or _refresh.get_loop() is not loop:
        _refresh = loop.create_task(_run_all())
    # shield: a caller that gives up (its request was cancelled) must not cancel the refresh the others wait for
    return await asyncio.shield(_refresh)


async def build_health_report() -> Dict[str, Any]:
    checked_at, dependencies = await check_dependencies()
    components = components_of(dependencies)
    return {
        "status": overall_status(dependencies, components),
        "checked_at": checked_at,
        "components": components,
        "dependencies": dependencies,
    }


async def health_response() -> JSONResponse:
    report = await build_health_report()
    return JSONResponse(report, status_code=503 if report["status"] == UNHEALTHY else 200)
