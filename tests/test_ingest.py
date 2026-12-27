import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pymupdf
import pytest
import redis
import requests

from apps.worker import cron_ingest, download, processor
from apps.worker import jobs as jobs_module
from apps.worker.jobs import JOB_QUEUE, ArxivDataManager, JobManager

JOB_TYPES = ["embed", "figures", "summarize", "keywords"]


def _pdf(images=1):
    """A one page PDF with some text and differently sized images."""
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), "Attention is all you need.")
    for k in range(images):
        picture = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 10 + k, 10))
        picture.clear_with(50 * k)
        page.insert_image((72, 100 + 60 * k, 122, 150 + 60 * k), pixmap=picture)
    return document.tobytes()


@pytest.fixture
def server():
    """A local web server that gives its scripted (status, headers, body) replies in turn."""
    state = SimpleNamespace(replies=[], requests=0)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.requests += 1
            status, headers, body = (
                state.replies.pop(0) if len(state.replies) > 1 else state.replies[0]
            )
            if status == "hang":
                state.released.wait(10)
                return
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    state.released = threading.Event()
    http = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{http.server_port}/pdf/2408.01400"
    yield state
    state.released.set()
    http.shutdown()
    http.server_close()


@pytest.fixture
def waits(monkeypatch):
    slept = []
    monkeypatch.setattr(download, "time", SimpleNamespace(sleep=slept.append))
    return slept


@pytest.fixture
def cache(monkeypatch):
    stored = {}
    monkeypatch.setattr(download, "get_cached_pdf", stored.get)
    monkeypatch.setattr(download, "cache_pdf", stored.__setitem__)
    return stored


@pytest.fixture
def manager(queue, database, cache, monkeypatch):
    monkeypatch.setattr(jobs_module, "new_conn", database)
    monkeypatch.setattr(jobs_module, "upload_paper", lambda *_args: True)
    manager = object.__new__(JobManager)
    manager.redis = queue
    manager.arxiv = ArxivDataManager()
    manager.JOBS = dict.fromkeys(JOB_TYPES)
    return manager


def _entry(url, title="Attention"):
    return {
        "id": "oai:arXiv.org:2408.01400v1",
        "title": title,
        "links": [{"title": "pdf", "href": url}],
        "authors": [{"name": "A. Author"}],
        "tags": [{"term": "cs.CL"}],
        "published": "2024-08-02T00:00:00Z",
    }


def _papers(database):
    with database() as conn:
        return [row["external_id"] for row in conn.execute("SELECT external_id FROM papers")]


def _queued_types(client):
    return [json.loads(fields[b"job"])["job_type"] for _, fields in client.xrange(JOB_QUEUE)]


# Downloads


def test_download_waits_out_a_busy_server(server, waits, cache):
    pdf = _pdf()
    server.replies = [(503, {"Retry-After": "7"}, b"busy"), (429, {}, b"slow down"), (200, {}, pdf)]

    assert download.get_pdf("p", server.url) == pdf
    assert waits == [7, 4]
    assert cache == {"p": pdf}


@pytest.mark.parametrize(
    ("status", "body", "error", "requests_made"),
    [
        (404, b"gone", requests.HTTPError, 1),
        (503, b"busy", requests.HTTPError, download.ATTEMPTS),
        (200, b"<html>Generating the PDF, please wait</html>", ValueError, 1),
    ],
)
def test_bad_response_is_an_error_and_never_cached(
    server, waits, cache, status, body, error, requests_made
):
    server.replies = [(status, {}, body)]

    with pytest.raises(error):
        download.get_pdf("p", server.url)

    assert cache == {}
    assert server.requests == requests_made


def test_download_gives_up_on_a_server_that_hangs(server, waits, cache, monkeypatch):
    monkeypatch.setattr(download, "TIMEOUT", (1, 0.1))
    monkeypatch.setattr(download, "ATTEMPTS", 1)
    server.replies = [("hang", {}, b"")]

    with pytest.raises(requests.Timeout):
        download.get_pdf("p", server.url)


def test_error_page_cached_before_this_check_is_replaced(server, waits, cache):
    cache["p"] = b"<html>error</html>"
    server.replies = [(200, {}, _pdf())]

    assert download.get_pdf("p", server.url).startswith(b"%PDF-")
    assert cache["p"].startswith(b"%PDF-")


# Saving a paper and queueing its jobs


def test_new_paper_is_saved_with_all_of_its_jobs(server, manager, queue, database):
    server.replies = [(200, {}, _pdf())]

    manager.create_job_set(_entry(server.url))

    assert _papers(database) == ["arxiv.2408.01400v1"]
    assert _queued_types(queue) == JOB_TYPES


def test_paper_is_not_saved_when_its_jobs_cannot_be_queued(server, manager, queue, database):
    server.replies = [(200, {}, _pdf())]
    manager.redis = redis.Redis(unix_socket_path="/nonexistent/redis.sock")

    with pytest.raises(redis.ConnectionError):
        manager.create_job_set(_entry(server.url))
    assert _papers(database) == []

    # The next run starts over and completes.
    manager.redis = queue
    manager.create_job_set(_entry(server.url))
    assert _papers(database) == ["arxiv.2408.01400v1"]
    assert _queued_types(queue) == JOB_TYPES


def test_paper_listed_in_two_feeds_at_once_is_queued_once(server, manager, queue, database):
    server.replies = [(200, {}, _pdf())]
    barrier = threading.Barrier(2)
    manager.store = lambda _job: barrier.wait(timeout=5)
    threads = [
        threading.Thread(target=manager.create_job_set, args=(_entry(server.url),))
        for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert _papers(database) == ["arxiv.2408.01400v1"]
    assert _queued_types(queue) == JOB_TYPES


def test_one_bad_paper_or_feed_does_not_stop_the_others(monkeypatch):
    done = []

    def create_job_set(entry):
        if entry["title"] == "bad":
            raise requests.HTTPError("404")
        done.append(entry["title"])

    def subscribe(categories):
        if "math" in categories:
            raise requests.ConnectionError("feed is down")
        return [{"title": "first"}, {"title": "bad"}, {"title": "last"}]

    monkeypatch.setattr(cron_ingest, "subscribe", subscribe)

    failures = cron_ingest.ingest(
        SimpleNamespace(create_job_set=create_job_set), ["math", "stat", "cs", "econ"]
    )

    assert done == ["first", "last"]
    assert failures == [
        ("feed math+stat", "ConnectionError: feed is down"),
        ("bad", "HTTPError: 404"),
    ]


# Figures


@pytest.fixture
def figures(server, manager, database, monkeypatch):
    """Run the figures job on a saved paper with three images."""
    server.replies = [(200, {}, _pdf(images=3))]
    manager.create_job_set(_entry(server.url))
    monkeypatch.setattr(processor, "new_conn", database)
    state = SimpleNamespace(uploads=[], fail_at=None)

    def upload(file, destination):
        if state.fail_at == len(state.uploads):
            raise ConnectionError("GCS is down")
        assert isinstance(file, io.BytesIO)
        state.uploads.append(destination)

    monkeypatch.setattr(processor, "upload_figure", upload)
    job = json.dumps({"id": "arxiv.2408.01400v1", "pdf_url": server.url})
    state.run = lambda: processor.figures(job)

    def rows():
        with database() as conn:
            return [row["blob_url"] for row in conn.execute("SELECT blob_url FROM images ORDER BY blob_url")]

    state.rows = rows
    return state


ALL_FIGURES = [f"arxiv.2408.01400v1/{k}" for k in range(3)]


def test_interrupted_figures_are_completed_by_the_retry(figures):
    figures.fail_at = 2
    with pytest.raises(ConnectionError):
        figures.run()
    assert figures.rows() == []

    figures.fail_at = None
    figures.run()
    assert figures.rows() == ALL_FIGURES

    figures.uploads.clear()
    figures.run()
    assert figures.uploads == []
    assert figures.rows() == ALL_FIGURES


def test_unreadable_image_does_not_cost_the_paper_its_other_figures(figures, monkeypatch):
    original = pymupdf.Document.extract_image
    calls = []

    def extract(document, xref):
        calls.append(xref)
        if len(calls) == 2:
            raise ValueError("bad image")
        return original(document, xref)

    monkeypatch.setattr(pymupdf.Document, "extract_image", extract)
    figures.run()

    assert figures.rows() == ALL_FIGURES[:2]
