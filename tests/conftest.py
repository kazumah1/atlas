import glob
import os
import shutil
import subprocess
import time

import psycopg
import pytest
import redis
from psycopg.rows import dict_row

from infra import postgres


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


@pytest.fixture(scope="session")
def postgres_url(tmp_path_factory):
    """A throwaway Postgres that listens only on a unix socket."""
    binaries = sorted(glob.glob("/usr/lib/postgresql/*/bin")) + [
        os.path.dirname(shutil.which("initdb") or "")
    ]
    if not binaries[0]:
        pytest.skip("Postgres is not installed")
    if os.geteuid() == 0:
        pytest.skip("Postgres does not run as root")
    directory = tmp_path_factory.mktemp("pg")
    data = str(directory / "data")
    subprocess.run(
        [f"{binaries[0]}/initdb", "-D", data, "-U", "test", "-A", "trust"],
        check=True, stdout=subprocess.DEVNULL,
    )
    server = subprocess.Popen(
        [f"{binaries[0]}/postgres", "-D", data, "-k", str(directory), "-c", "listen_addresses="],
        stderr=subprocess.DEVNULL,
    )
    url = f"host={directory} user=test dbname=postgres"
    try:
        for _ in range(100):
            try:
                psycopg.connect(url).close()
                break
            except psycopg.OperationalError:
                time.sleep(0.05)
        else:
            pytest.fail("Postgres did not start")
        yield url
    finally:
        server.terminate()
        server.wait(timeout=10)


@pytest.fixture
def database(postgres_url, monkeypatch):
    """Empty papers and images tables. Leaves out pgvector, which these tests do not need."""
    def connect():
        return psycopg.connect(postgres_url, row_factory=dict_row)

    monkeypatch.setattr(postgres, "new_conn", connect)
    with connect() as conn:
        conn.execute("DROP TABLE IF EXISTS papers, images")
    postgres._postgres_db()
    postgres._images_db()
    return connect
