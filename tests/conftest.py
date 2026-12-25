import os

import pytest

# Starlette's TestClient sends "Host: testserver". The local API guard (skydive_agent.api.security)
# only accepts localhost / IP literals by default, so allow that test-only name here.
os.environ.setdefault("SKYDIVE_ALLOWED_HOSTS", "testserver")


@pytest.fixture(autouse=True)
def _no_real_chatgpt_login(monkeypatch, tmp_path):
    """Tests must never see, use or change the developer's own ChatGPT sign-in."""
    from skydive_agent.llm import chatgpt_oauth

    monkeypatch.setattr(chatgpt_oauth, "_STORE", chatgpt_oauth.ChatGPTOAuthStore(tmp_path / "no-login.json"))
