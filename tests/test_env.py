import pytest

from vibereview import env
from vibereview.__main__ import main

PEM = "-----BEGIN RSA PRIVATE KEY-----\\nMIIEabc\\n-----END RSA PRIVATE KEY-----"
POOLER = "postgresql://postgres.ref:pw@aws-0-eu-west-1.pooler.supabase.com:5432/postgres"
ALL = ["DATABASE_URL", "GITHUB_WEBHOOK_SECRET", "GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY", "OPENROUTER_API_KEY",
       "RUN_WORKER", "ALLOWED_INSTALLATIONS", "LLM_DAILY_REQUESTS", "LLM_MAX_OUTPUT_TOKENS"]


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for n in ALL:
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setattr("vibereview.__main__.load_dotenv", lambda: None)  # never read the developer's .env


def valid_worker(monkeypatch):
    for n, v in {"DATABASE_URL": POOLER, "GITHUB_APP_ID": "123456", "GITHUB_APP_PRIVATE_KEY": PEM,
                 "OPENROUTER_API_KEY": "test-not-a-key"}.items():
        monkeypatch.setenv(n, v)


def test_web_needs_database_and_webhook_secret(monkeypatch):
    assert env.check("web")[0] == ["DATABASE_URL is not set", "GITHUB_WEBHOOK_SECRET is not set"]
    monkeypatch.setenv("DATABASE_URL", POOLER)
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "x" * 40)
    assert env.check("web") == ([], [])


def test_worker_refuses_to_run_without_a_model_key(monkeypatch):
    valid_worker(monkeypatch)
    assert env.check("worker") == ([], [])
    monkeypatch.delenv("OPENROUTER_API_KEY")
    with pytest.raises(RuntimeError, match="OPENROUTER_API_KEY is not set"):
        env.require("worker")
    assert main(["worker"]) == 2  # the CLI exits before any connection or job


def test_run_worker_in_web_also_requires_worker_settings(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", POOLER)
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "x" * 40)
    monkeypatch.setenv("RUN_WORKER", "1")
    assert "GITHUB_APP_ID is not set" in env.check("web")[0]


def test_malformed_values_are_reported_by_name_only(monkeypatch, capsys):
    valid_worker(monkeypatch)
    secret_ish = "not-a-pem-but-secret-value"
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", secret_ish)
    monkeypatch.setenv("GITHUB_APP_ID", "my-app")
    monkeypatch.setenv("DATABASE_URL", "mysql://u:p@h/db")
    monkeypatch.setenv("ALLOWED_INSTALLATIONS", "12, abc")
    monkeypatch.setenv("LLM_DAILY_REQUESTS", "0")
    assert main(["check", "worker"]) == 1
    out = capsys.readouterr().out
    for expected in ["GITHUB_APP_PRIVATE_KEY is not a PEM", "GITHUB_APP_ID must be", "not a postgresql://",
                     "ALLOWED_INSTALLATIONS must be", "LLM_DAILY_REQUESTS must be", "INVALID"]:
        assert expected in out
    assert secret_ish not in out and "u:p@h" not in out


def test_direct_supabase_host_and_short_secret_are_warnings(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://postgres:pw@db.abcdefghij.supabase.co:5432/postgres")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "short")
    errors, warnings = env.check("web")
    assert errors == [] and len(warnings) == 2


def test_pem_with_escaped_newlines_is_accepted(monkeypatch):
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", PEM)
    assert env.private_key().count("\n") == 2
