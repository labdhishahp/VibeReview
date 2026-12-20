import os

import dotenv
import pytest

# Tests must never see the developer's real configuration: no .env loading (modules
# import load_dotenv after this file runs, so they get the no-op), and no inherited
# credentials from the shell. Tests set what they need explicitly.
dotenv.load_dotenv = lambda *a, **k: False
for name in [n for n in os.environ if n.startswith(("OPENROUTER_", "GITHUB_", "LLM_"))] + [
        "DATABASE_URL", "ALLOWED_INSTALLATIONS", "RUN_WORKER", "DASHBOARD_TOKEN"]:
    os.environ.pop(name, None)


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
