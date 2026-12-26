import json
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest
import redis

from apps.worker import jobs as jobs_module
from apps.worker.jobs import JOB_QUEUE, ArxivDataManager, JobManager

DEAD_QUEUE = "job_queue:dead"
HOUR = 3600


@pytest.fixture(scope="session")
def redis_socket(tmp_path_factory):
    """A throwaway redis-server that listens only on a unix socket."""
    binary = shutil.which("redis-server")
    if binary is None:
        pytest.skip("redis-server is not installed")
    directory = tmp_path_factory.mktemp("redis")
    socket = directory / "redis.sock"
    server = subprocess.Popen(
        [
            binary,
            "--port", "0",
            "--unixsocket", str(socket),
            "--dir", str(directory),
            "--save", "",
            "--appendonly", "no",
        ],
        stdout=subprocess.DEVNULL,
    )
    try:
        client = redis.Redis(unix_socket_path=str(socket))
        for _ in range(100):
            try:
                client.ping()
                break
            except redis.ConnectionError:
                time.sleep(0.05)
        else:
            pytest.fail("redis-server did not start")
        yield str(socket)
    finally:
        server.terminate()
        server.wait(timeout=10)


@pytest.fixture
def queue(redis_socket):
    client = redis.Redis(unix_socket_path=redis_socket)
    client.flushall()
    return client


@pytest.fixture
def clock(monkeypatch):
    """Replace the worker's clock, so that no test waits for a real backoff."""
    fake = SimpleNamespace(now=1_000_000.0)
    monkeypatch.setattr(
        jobs_module, "time", SimpleNamespace(time=lambda: fake.now), raising=False
    )
    return fake


def _manager(client, jobs):
    """A worker with fake handlers. A second one on the same Redis is a restart."""
    manager = object.__new__(JobManager)
    manager.redis = client
    manager.arxiv = ArxivDataManager()
    manager.JOBS = jobs
    return manager


def _job(job_type, number=1400):
    return {
        "id": f"arxiv.2408.0{number}",
        "source": "arxiv",
        "pdf_url": f"https://arxiv.org/pdf/2408.0{number}",
        "html_url": "broken",
        "job_type": job_type,
    }


def _add(client, job):
    """Write an entry in the format that is already in the production stream."""
    return client.xadd(JOB_QUEUE, {"job": json.dumps(job)})


def _queued_ids(client):
    return [stream_id for stream_id, _ in client.xrange(JOB_QUEUE)]


def _pending(client):
    """Everything the worker still tracks. Redis keeps an emptied stream as a key."""
    return _queued_ids(client) + client.keys("job_queue:retry_at") + client.keys(
        "job_queue:attempts"
    )


def _fails(_payload):
    raise RuntimeError("service unavailable")


def _run_worker(manager, max_jobs):
    """Run the long-lived loop, and fail instead of hanging if it never finishes."""
    results = []
    thread = threading.Thread(
        target=lambda: results.append(
            manager.process_jobs(max_jobs=max_jobs, block_ms=10)
        ),
        daemon=True,
    )
    thread.start()
    thread.join(timeout=5)
    assert results, "the worker stopped picking up jobs"
    return results[0]


def test_arxiv_rss_id_and_urls_are_normalized():
    arxiv = ArxivDataManager()

    identifier = arxiv.get_arxiv_id("oai:arXiv.org:2408.01400v5")

    assert identifier == "2408.01400v5"
    assert arxiv.convert_url_to_html_url(identifier) == (
        "https://arxiv.org/html/2408.01400v5"
    )
    assert arxiv.convert_url_to_html_url("https://arxiv.org/pdf/2408.01400") == (
        "https://arxiv.org/html/2408.01400"
    )


def test_worker_reads_backlog_and_deletes_only_successful_jobs(queue, clock):
    calls = {"success": 0, "failure": 0}

    def succeeds(_payload):
        calls["success"] += 1

    def fails(_payload):
        calls["failure"] += 1
        raise RuntimeError("temporary failure")

    _add(queue, _job("success"))
    failed_id = _add(queue, _job("failure"))

    result = _manager(queue, {"success": succeeds, "failure": fails}).drain_jobs()

    assert _queued_ids(queue) == [failed_id]
    assert calls == {"success": 1, "failure": 3}
    assert result == {"attempted": 2, "succeeded": 1}


def test_worker_repairs_html_url_before_processing(queue, clock):
    received = {}

    def capture(payload):
        received.update(json.loads(payload))

    job = _job("summarize")
    job["html_url"] = "oai:arXiv.org:240html1400v5"
    _add(queue, job)

    _manager(queue, {"summarize": capture}).drain_jobs()

    assert received["html_url"] == "https://arxiv.org/html/2408.01400"


def test_running_worker_retries_a_failed_job_after_the_outage(queue, clock):
    outage_ends = clock.now + HOUR
    embedded = []

    def embed(payload):
        if clock.now < outage_ends:
            clock.now += 30
            raise RuntimeError("OpenAI is down")
        embedded.append(json.loads(payload)["id"])

    def tick(_payload):
        clock.now += HOUR

    _add(queue, _job("embed", 1400))
    _add(queue, _job("tick", 1401))

    result = _run_worker(_manager(queue, {"embed": embed, "tick": tick}), max_jobs=3)

    assert embedded == ["arxiv.2408.01400"]
    assert result == {"attempted": 3, "succeeded": 2}
    assert _pending(queue) == []


def test_failing_job_does_not_block_a_healthy_one(queue, clock):
    done = []
    manager = _manager(queue, {"bad": _fails, "good": done.append})
    failing_id = _add(queue, _job("bad", 1400))
    manager.drain_jobs()
    _add(queue, _job("good", 1401))

    result = manager.drain_jobs(max_jobs=1)

    assert len(done) == 1
    assert result == {"attempted": 1, "succeeded": 1}
    assert _queued_ids(queue) == [failing_id]


def test_retry_delay_grows_and_an_exhausted_job_is_kept_with_its_error(queue, clock):
    job = _job("embed")
    stream_id = _add(queue, job)
    manager = _manager(queue, {"embed": _fails})
    started = clock.now
    attempt_times = []

    while queue.xlen(JOB_QUEUE) and len(attempt_times) < 50:
        if manager.drain_jobs()["attempted"]:
            attempt_times.append(clock.now)
        waiting = queue.zrange("job_queue:retry_at", 0, -1, withscores=True)
        if waiting:
            clock.now = waiting[0][1] - 1
            assert manager.drain_jobs()["attempted"] == 0
            clock.now += 1

    delays = [b - a for a, b in zip(attempt_times, attempt_times[1:])]
    assert len(attempt_times) == jobs_module.MAX_ATTEMPTS
    assert delays == sorted(set(delays))
    # A bad PDF response is cached for an hour, so retries must outlast the cache.
    assert attempt_times[-1] - started > 2 * HOUR

    [(_, dead)] = queue.xrange(DEAD_QUEUE)
    assert json.loads(dead[b"job"]) == job
    assert dead[b"error"] == b"RuntimeError: service unavailable"
    assert dead[b"stream_id"] == stream_id
    assert dead[b"attempts"] == str(jobs_module.MAX_ATTEMPTS).encode()
    assert _pending(queue) == []
    clock.now += 1000 * HOUR
    assert manager.drain_jobs() == {"attempted": 0, "succeeded": 0}


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"other": "value"}, b"no payload"),
        ({"job": "{not json"}, b"JSONDecodeError"),
        ({"job": b"\xff\xfe"}, b"UnicodeDecodeError"),
        ({"job": "[1, 2]"}, b"not a JSON object"),
        ({"job": json.dumps(_job("translate"))}, b"Unknown job type 'translate'"),
        ({"job": json.dumps({"source": "arxiv", "job_type": "good"})}, b"pdf_url"),
    ],
)
def test_malformed_job_is_set_aside_and_later_jobs_still_run(
    queue, clock, fields, error
):
    done = []
    queue.xadd(JOB_QUEUE, fields)
    _add(queue, _job("good"))

    result = _manager(queue, {"good": done.append}).drain_jobs()

    assert len(done) == 1
    assert result == {"attempted": 2, "succeeded": 1}
    [(_, dead)] = queue.xrange(DEAD_QUEUE)
    assert error in dead[b"error"]
    [(name, value)] = fields.items()
    assert dead[name.encode()] == (value if isinstance(value, bytes) else value.encode())
    assert _pending(queue) == []


def test_restart_keeps_the_delay_and_the_attempt_count(queue, clock):
    _add(queue, _job("embed"))
    attempts = 0

    for _ in range(50):
        attempts += _manager(queue, {"embed": _fails}).drain_jobs()["attempted"]
        restarted = _manager(queue, {"embed": _fails})
        assert restarted.drain_jobs() == {"attempted": 0, "succeeded": 0}
        clock.now += 1000 * HOUR

    assert attempts == jobs_module.MAX_ATTEMPTS
    assert queue.xlen(DEAD_QUEUE) == 1


def test_job_survives_a_worker_that_dies_while_running_it(queue, clock):
    def dies(_payload):
        raise SystemExit

    _add(queue, _job("embed"))
    with pytest.raises(SystemExit):
        _manager(queue, {"embed": dies}).drain_jobs()

    done = []
    result = _manager(queue, {"embed": done.append}).drain_jobs()

    assert len(done) == 1
    assert result == {"attempted": 1, "succeeded": 1}
    assert _pending(queue) == []


def test_job_that_always_kills_the_worker_is_eventually_set_aside(queue, clock):
    def dies(_payload):
        raise SystemExit

    _add(queue, _job("figures"))
    deaths = 0
    for _ in range(50):
        try:
            _manager(queue, {"figures": dies}).drain_jobs()
        except SystemExit:
            deaths += 1

    assert deaths == jobs_module.MAX_ATTEMPTS
    [(_, dead)] = queue.xrange(DEAD_QUEUE)
    assert b"worker stopped" in dead[b"error"]


def test_retry_state_is_dropped_when_the_queue_is_cleared(queue, clock):
    manager = _manager(queue, {"embed": _fails})
    _add(queue, _job("embed"))
    manager.drain_jobs()
    manager.clear_job_queue()
    clock.now += 1000 * HOUR

    assert manager.drain_jobs() == {"attempted": 0, "succeeded": 0}
    assert _pending(queue) == []
