"""Keep pytest runs offline even when the shell has live credentials."""

import pytest


@pytest.fixture(autouse=True)
def isolate_test_environment(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("DAYTONA_API_KEY", raising=False)
    monkeypatch.delenv("VIGILIX_MOCK_TICKET_TIMEOUT", raising=False)
