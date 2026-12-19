import os

import pytest


@pytest.fixture(scope="session")
def url(tmp_path_factory):
    """A disposable Postgres: CI's service (TEST_DATABASE_URL) or a local pgserver.
    Never DATABASE_URL, so no test can reach a live database."""
    if os.environ.get("TEST_DATABASE_URL"):
        yield os.environ["TEST_DATABASE_URL"]
        return
    pgserver = pytest.importorskip("pgserver")
    server = pgserver.get_server(str(tmp_path_factory.mktemp("pg")), cleanup_mode="stop")
    yield server.get_uri()
    server.cleanup()
