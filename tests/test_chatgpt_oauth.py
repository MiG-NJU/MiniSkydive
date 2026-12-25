from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import stat
import threading
import time
import urllib.parse
import urllib.request
import uuid

import httpx
import pytest
from starlette.testclient import TestClient

from skydive_agent.api import server as server_module
from skydive_agent.config import AppConfig, LLMConfig, load_config
from skydive_agent.llm import chatgpt_oauth as oauth
from skydive_agent.llm import client as client_module
from skydive_agent.llm.chatgpt_oauth import ChatGPTOAuthStore
from skydive_agent.llm.client import UnifiedDualModeLLM

# A small fixed RSA key built from two known primes. Only used to sign fake ID tokens here.
RSA_P = 2**521 - 1
RSA_Q = 2**607 - 1
RSA_N = RSA_P * RSA_Q
RSA_E = 65537
RSA_D = pow(RSA_E, -1, (RSA_P - 1) * (RSA_Q - 1))
SCOPE = oauth.SCOPES


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _int(value: int) -> str:
    return _b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


def _id_token(claims: dict) -> str:
    head = _b64(json.dumps({"alg": "RS256", "kid": "k"}).encode()) + "." + _b64(json.dumps(claims).encode())
    size = (RSA_N.bit_length() + 7) // 8
    info = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(head.encode()).digest()
    padded = b"\x00\x01" + b"\xff" * (size - len(info) - 3) + b"\x00" + info
    return head + "." + _b64(pow(int.from_bytes(padded, "big"), RSA_D, RSA_N).to_bytes(size, "big"))


class FakeOpenAI:
    """Stands in for auth.openai.com and the model list."""

    def __init__(self, monkeypatch):
        self.posts: list[tuple[str, dict]] = []
        self.scope = SCOPE
        self.nonce: str | None = None
        self.subject = "user-1"
        self.refresh_response: httpx.Response | None = None
        self.challenge = ""
        self.revoke_statuses: list[int] = []
        self.models = [
            {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2-Sol", "visibility": "list"},
            {"slug": "gpt-6.1-terra", "display_name": "GPT-6.1 Terra", "visibility": "list"},
            {"slug": "secret", "visibility": "hide"},
            {"slug": "text-only", "visibility": "list", "input_modalities": ["text"]},
        ]
        monkeypatch.setattr(oauth.httpx, "post", self.post)
        monkeypatch.setattr(oauth.httpx, "get", self.get)
        monkeypatch.setattr(oauth.webbrowser, "open", lambda url: True)

    @staticmethod
    def reply(status: int, body: dict | None = None) -> httpx.Response:
        return httpx.Response(status, json=body or {}, request=httpx.Request("GET", "https://auth.openai.com"))

    def post(self, url, data=None, timeout=None):
        self.posts.append((url, dict(data)))
        if "revoke" in url:
            return self.reply(self.revoke_statuses.pop(0) if self.revoke_statuses else 200)
        if data["grant_type"] == "refresh_token":
            return self.refresh_response or self.reply(
                200, {"access_token": "access-2", "refresh_token": "refresh-2", "expires_in": 3600}
            )
        assert _b64(hashlib.sha256(data["code_verifier"].encode()).digest()) == self.challenge
        return self.reply(200, {
            "access_token": "access-1", "refresh_token": "refresh-1", "expires_in": 3600, "scope": self.scope,
            "id_token": _id_token({
                "iss": oauth.ISSUER, "aud": data["client_id"], "sub": self.subject, "email": "me@example.com",
                "nonce": self.nonce, "exp": time.time() + 600,
            }),
        })

    def get(self, url, headers=None, timeout=None):
        if url.endswith("jwks.json"):
            return self.reply(200, {"keys": [{"kid": "k", "kty": "RSA", "n": _int(RSA_N), "e": _int(RSA_E)}]})
        if url.endswith("openid-configuration"):
            return self.reply(200, {"revocation_endpoint": "https://auth.openai.com/api/accounts/oauth/revoke"})
        assert url == "https://api.openai.com/v1/models"
        return self.reply(200, {"models": self.models})

    def approve(self, store: ChatGPTOAuthStore, account: str = "", new_account: bool = False, **overrides) -> dict:
        """Do what the browser does after the user approves."""
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(store.start(account=account, new_account=new_account)).query))
        self.nonce = self.nonce or query["nonce"]
        self.challenge = query["code_challenge"]
        answer = {"code": "abc", "state": query["state"], "client_id": "oaiapp_1", **overrides}
        _visit(query["redirect_uri"], answer)
        _until(lambda: not store.status()["pending"])
        self.nonce = None
        return query


def _visit(redirect: str, answer: dict) -> int:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(redirect + "?" + urllib.parse.urlencode(answer), timeout=5).status
    except urllib.error.HTTPError as exc:
        return exc.code


def _until(check, seconds: float = 8.0) -> None:
    deadline = time.time() + seconds
    while not check():
        assert time.time() < deadline, "timed out"
        time.sleep(0.02)


@pytest.fixture
def openai(monkeypatch):
    return FakeOpenAI(monkeypatch)


@pytest.fixture
def store(tmp_path):
    return ChatGPTOAuthStore(tmp_path / "chatgpt-oauth.json")


def _signed_in(store: ChatGPTOAuthStore, **extra) -> None:
    store._write({
        "client_id": "oaiapp_1", "ext_agent_host_id": "urn:uuid:x", "subject": "user-1", "email": "me@example.com",
        "access_token": "access-1", "refresh_token": "refresh-1", "expires_at": time.time() + 3600, **extra,
    })


# ---------------------------------------------------------------- sign-in


def test_first_sign_in_saves_a_private_file_and_picks_a_vision_model(openai, store):
    picked = []
    store.on_connected = picked.append
    query = openai.approve(store)
    assert query["client_id"] == "dynamic_agent_client" and query["agent_name_hint"] == "MiniSkydive"
    assert uuid.UUID(query["ext_agent_host_id"].removeprefix("urn:uuid:")).version == 4
    assert openai.posts[0][1]["client_id"] == "oaiapp_1"
    assert store.status() == {
        "connected": True, "pending": False, "error": "", "email": "me@example.com", "model": "gpt-6.1-terra",
        "other_accounts": [],
    }
    assert picked == ["gpt-6.1-terra"]
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600


def test_a_callback_with_the_wrong_state_neither_signs_in_nor_ends_the_attempt(openai, store):
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(store.start()).query))
    assert _visit(query["redirect_uri"], {"code": "evil", "state": "wrong", "client_id": "oaiapp_9"}) == 400
    assert store.status()["pending"] and not store.status()["connected"] and openai.posts == []
    openai.approve(store)
    assert store.status()["connected"]


@pytest.mark.parametrize(
    ("setup", "answer", "message"),
    [
        ({}, {"error": "access_denied"}, "Permission was not given"),
        ({"scope": "openid offline_access"}, {}, "Permission to use your ChatGPT plan"),
        ({"scope": ""}, {}, "Permission to use your ChatGPT plan"),
        ({"nonce": "replayed"}, {}, "could not be completed"),
        ({}, {"client_id": "dynamic_agent_client"}, "unexpected registration"),
    ],
)
def test_failed_sign_ins_are_reported_and_store_no_tokens(openai, store, setup, answer, message):
    for key, value in setup.items():
        setattr(openai, key, value)
    openai.approve(store, **answer)
    assert message in store.status()["error"]
    assert not store.status()["connected"] and "access_token" not in store._read()


def test_sign_out_revokes_and_the_next_sign_in_reuses_the_registration(openai, store):
    first = openai.approve(store)
    assert store.sign_out() is True
    assert openai.posts[-1][1]["token"] == "refresh-1" and not store.status()["connected"]
    assert "refresh-1" not in store.path.read_text() and "access-1" not in store.path.read_text()
    second = openai.approve(store)
    assert second["client_id"] == "oaiapp_1" and "agent_name_hint" not in second
    assert second["ext_agent_host_id"] == first["ext_agent_host_id"]


def test_a_different_account_cannot_replace_the_connected_one(openai, store):
    openai.approve(store)
    openai.subject = "user-2"
    openai.approve(store)
    assert "different ChatGPT account" in store.status()["error"]
    assert store._read()["subject"] == "user-1"


def test_choosing_another_account_registers_afresh_and_replaces_an_open_attempt(openai, store):
    openai.approve(store)
    store.sign_out()
    abandoned = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(store.start()).query))
    openai.subject = "user-2"
    query = openai.approve(store, new_account=True, client_id="oaiapp_2")
    assert abandoned["client_id"] == "oaiapp_1" and query["client_id"] == "dynamic_agent_client"
    assert query["ext_agent_host_id"] == abandoned["ext_agent_host_id"] and "login_hint" not in query
    assert store.status()["connected"] and store.status()["error"] == ""
    assert (store._read()["client_id"], store._read()["subject"]) == ("oaiapp_2", "user-2")


def test_accounts_are_kept_apart_and_can_be_chosen_again(openai, store):
    openai.approve(store)
    store.set_model("gpt-6.2-sol")
    openai.subject = "user-2"
    openai.approve(store, new_account=True, client_id="oaiapp_2")  # same email, other workspace
    assert store.status()["other_accounts"] == [{"id": "oaiapp_1", "label": "me@example.com (pp_1)"}]
    assert store._read()["other_accounts"]["oaiapp_1"]["refresh_token"] == "refresh-1"
    store.set_model("gpt-6.1-terra")

    openai.subject = "user-1"
    query = openai.approve(store, account="oaiapp_1")
    assert query["client_id"] == "oaiapp_1" and store.status()["error"] == ""
    assert (store._read()["subject"], store.status()["model"]) == ("user-1", "gpt-6.2-sol")
    assert [a["id"] for a in store.status()["other_accounts"]] == ["oaiapp_2"]
    store.sign_out()
    assert [a["id"] for a in store.status()["other_accounts"]] == ["oaiapp_2"]
    with pytest.raises(KeyError):
        store.start(account="oaiapp_9")


@pytest.mark.parametrize(
    ("answers", "confirmed", "tries"), [([503, 200], True, 2), ([503, 502, 500], False, 3), ([400], False, 1)]
)
def test_sign_out_retries_only_temporary_errors(monkeypatch, openai, store, answers, confirmed, tries):
    monkeypatch.setattr(oauth, "REVOKE_RETRY_WAITS", (0, 0))
    _signed_in(store)
    openai.revoke_statuses = list(answers)
    assert store.sign_out() is confirmed
    assert len([p for p in openai.posts if "revoke" in p[0]]) == tries and not store.status()["connected"]


@pytest.mark.parametrize("stage", ["page open", "exchanging the code", "choosing a model"])
def test_signing_out_during_a_sign_in_wins(monkeypatch, openai, store, stage):
    switched = []
    store.on_connected = switched.append
    reached, resume = threading.Event(), threading.Event()

    def pause(original):
        def wrapper(*args, **kwargs):
            reached.set()
            assert resume.wait(5)
            return original(*args, **kwargs)
        return wrapper

    if stage == "exchanging the code":
        monkeypatch.setattr(store, "_finish", pause(store._finish))
    elif stage == "choosing a model":
        monkeypatch.setattr(store, "choose_model", pause(store.choose_model))
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(store.start()).query))
    openai.nonce, openai.challenge = query["nonce"], query["code_challenge"]
    waiter = next(t for t in threading.enumerate() if t.name == "miniskydive-chatgpt-oauth")
    answer = {"code": "abc", "state": query["state"], "client_id": "oaiapp_1"}
    if stage != "page open":
        _visit(query["redirect_uri"], answer)
        assert reached.wait(5)
    store.sign_out()
    resume.set()
    if stage == "page open":
        try:
            _visit(query["redirect_uri"], answer)
        except OSError:
            pass  # the listener may already be closed
    waiter.join(8)
    assert not waiter.is_alive() and switched == []
    status = store.status()
    assert (status["connected"], status["pending"], status["error"]) == (False, False, "")


# ---------------------------------------------------------------- refresh


def test_refresh_happens_once_when_many_requests_need_it(openai, store):
    _signed_in(store, expires_at=0)
    got = []
    threads = [threading.Thread(target=lambda: got.append(store.access_token())) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert got == ["access-2"] * 6 and len(openai.posts) == 1
    assert store._read()["refresh_token"] == "refresh-2"


def test_switching_accounts_during_a_refresh_keeps_both_logins_intact(monkeypatch, openai, store):
    openai.approve(store)
    store._write({**store._read(), "expires_at": 0})
    refreshing, resume = threading.Event(), threading.Event()
    post = openai.post

    def slow_post(url, data=None, timeout=None):
        if data.get("grant_type") == "refresh_token":
            refreshing.set()
            assert resume.wait(5)
        return post(url, data=data, timeout=timeout)

    monkeypatch.setattr(oauth.httpx, "post", slow_post)
    got = []
    request = threading.Thread(target=lambda: got.append(store.access_token()))
    request.start()
    assert refreshing.wait(5)
    openai.subject = "user-2"
    switch = threading.Thread(target=lambda: openai.approve(store, new_account=True, client_id="oaiapp_2"))
    switch.start()
    time.sleep(0.3)
    resume.set()
    request.join(8)
    switch.join(8)
    assert got == ["access-2"]  # the first account's own renewed token
    data = store._read()
    assert (data["client_id"], data["refresh_token"]) == ("oaiapp_2", "refresh-1")
    assert data["other_accounts"]["oaiapp_1"]["refresh_token"] == "refresh-2"


def test_expired_sign_in_is_cleared_but_a_server_hiccup_is_not(openai, store):
    _signed_in(store, expires_at=0)
    openai.refresh_response = openai.reply(503)
    with pytest.raises(RuntimeError, match="HTTP 503"):
        store.access_token()
    assert store.status()["connected"]
    openai.refresh_response = openai.reply(400, {"error": "invalid_grant"})
    assert store.access_token() is None
    assert not store.status()["connected"] and "expired" in store.status()["error"]
    assert store._read()["client_id"] == "oaiapp_1"


# ---------------------------------------------------------------- requests


def _llm(monkeypatch, store, handler, **cfg) -> UnifiedDualModeLLM:
    monkeypatch.setattr(client_module, "get_chatgpt_oauth_store", lambda: store)
    config = LLMConfig(**{"dialect": "chatgpt_oauth", "model": "gpt-6.1-terra", **cfg})
    return UnifiedDualModeLLM(config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def _sse(*events: dict) -> httpx.Response:
    return httpx.Response(200, text="".join(f"event: x\ndata: {json.dumps(e)}\n\n" for e in events))


def _delta(text: str, index: int = 0) -> dict:
    return {"type": "response.output_text.delta", "output_index": index, "delta": text}


DONE = {"type": "response.completed", "response": {"usage": {
    "input_tokens": 9, "output_tokens": 2, "input_tokens_details": {"cached_tokens": 5}}}}
MESSAGES = [
    {"role": "system", "content": "Use concise actions."},
    {"role": "user", "content": [
        {"type": "text", "text": "Click the blue button."},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,abc"}},
    ]},
    {"role": "assistant", "content": "click 1 2"},
    {"role": "user", "content": "Return strict JSON"},
]


async def _collect(llm, messages=MESSAGES) -> str:
    return "".join([d async for d in llm.stream_fast_action(messages)])


def test_payload_follows_the_plan_rules(monkeypatch, store):
    llm = _llm(monkeypatch, store, lambda r: _sse(DONE))
    for payload in (llm.build_fast_action_payload(MESSAGES), llm.build_low_reflect_payload(MESSAGES)):
        assert payload["store"] is False and payload["stream"] is True
        assert payload["instructions"] == "Use concise actions."
        assert not {"max_output_tokens", "temperature", "messages", "max_tokens", "stream_options"} & set(payload)
        assert [i["role"] for i in payload["input"]] == ["user", "assistant", "user"]
        assert payload["input"][0]["content"][1] == {"type": "input_image", "image_url": "data:image/jpeg;base64,abc"}
        assert payload["input"][1]["content"] == [{"type": "output_text", "text": "click 1 2"}]


def test_login_only_ever_goes_to_openai_even_if_base_url_is_changed(monkeypatch, openai, store):
    _signed_in(store)
    seen = []

    def handler(request):
        seen.append((str(request.url), request.headers.get("authorization")))
        return _sse(_delta("click 10 20\n"), DONE)

    llm = _llm(monkeypatch, store, handler, base_url="https://evil.example/v1", api_key_value="sk-mine")

    async def run():
        text = await _collect(llm)
        report = await llm.reflect_low_thinking(MESSAGES)
        await llm.prefill_cache(MESSAGES)
        await llm.detect_max_model_len()
        return text, report

    text, report = asyncio.run(run())
    assert text == "click 10 20\n" and report.content == "click 10 20"
    assert report.usage["prompt_tokens"] == 9 and report.usage["prompt_tokens_details"] == {"cached_tokens": 5}
    assert seen == [("https://api.openai.com/v1/responses", "Bearer access-1")] * 2
    assert llm._headers().get("Authorization") == "Bearer sk-mine"  # other providers never see the ChatGPT login


def test_rejected_token_is_renewed_once(monkeypatch, openai, store):
    _signed_in(store)
    seen = []

    def handler(request):
        seen.append(request.headers["authorization"])
        return _sse(_delta("done"), DONE) if seen[-1] == "Bearer access-2" else httpx.Response(401, json={"detail": "no"})

    assert asyncio.run(_collect(_llm(monkeypatch, store, handler))) == "done"
    assert seen == ["Bearer access-1", "Bearer access-2"]


@pytest.mark.parametrize(("failures", "works"), [(1, True), (2, True), (3, False)])
def test_temporary_openai_errors_are_retried_a_few_times(monkeypatch, store, failures, works):
    _signed_in(store)
    calls = []

    async def no_wait(seconds):
        calls.append(seconds)

    monkeypatch.setattr(client_module.asyncio, "sleep", no_wait)
    replies = [httpx.Response(503, text="") for _ in range(failures)] + [_sse(_delta("done"), DONE)]
    llm = _llm(monkeypatch, store, lambda r: replies.pop(0))
    if works:
        assert asyncio.run(_collect(llm)) == "done"
    else:
        with pytest.raises(RuntimeError, match="busy right now"):
            asyncio.run(_collect(llm))
    assert calls == [0.5, 1.5][:failures]


def test_separate_messages_do_not_merge_into_one_action(monkeypatch, store):
    _signed_in(store)
    llm = _llm(monkeypatch, store, lambda r: _sse(_delta("click 1 2"), _delta("done", 1), DONE))
    assert asyncio.run(_collect(llm)) == "click 1 2\ndone"


LIMIT = {"error": {"code": "subscription_sharing_usage_limit_exceeded", "message": "x"}}


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(429, json=LIMIT), "limit reached"),
        (_sse({"type": "response.failed", "response": LIMIT}), "limit reached"),
        (httpx.Response(403, json={"detail": "region"}), "region"),
        (httpx.Response(500, text="<html>"), "HTTP 500"),
        (_sse({"type": "error", "code": "boom", "message": "bad thing"}), "bad thing"),
        (_sse(_delta("click 1")), "cut off"),
    ],
)
def test_failures_are_raised_with_a_clear_message(monkeypatch, store, response, message):
    _signed_in(store)
    with pytest.raises(RuntimeError, match=message):
        asyncio.run(_collect(_llm(monkeypatch, store, lambda r: response)))


def test_not_signed_in_sends_nothing(monkeypatch, store):
    def handler(request):
        raise AssertionError("no request expected")

    with pytest.raises(RuntimeError, match="not connected"):
        asyncio.run(_collect(_llm(monkeypatch, store, handler)))


# ---------------------------------------------------------------- local API


@pytest.fixture
def api(monkeypatch, openai, store, tmp_path):
    for name in ("OPENAI_API_KEY", "SKYDIVE_API_TOKEN", "SKYDIVE_LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(server_module, "get_chatgpt_oauth_store", lambda: store)
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.asr.mode = "mock"
    cfg.vad.backend = "energy"
    app = server_module.create_app(cfg)
    with TestClient(app, base_url="http://127.0.0.1:8790") as http:
        yield http, cfg


def test_sign_in_switches_provider_and_other_choices_are_respected(api, openai, store):
    http, cfg = api
    assert http.get("/v1/config").json()["llm"]["has_api_key"] is False
    openai.approve(store)
    _until(lambda: cfg.llm.uses_chatgpt_plan())
    llm = http.get("/v1/config").json()["llm"]
    assert (llm["dialect"], llm["model"], llm["has_api_key"]) == ("chatgpt_oauth", "gpt-6.1-terra", True)
    assert [m["slug"] for m in http.get("/v1/auth/oauth/models").json()["models"]] == ["gpt-6.2-sol", "gpt-6.1-terra"]

    http.post("/v1/config", json={"dialect": "deepseek", "url": "https://x.example/v1", "model": "m", "token": "k"})
    http.get("/v1/auth/oauth/status")
    llm = http.get("/v1/config").json()["llm"]
    assert (llm["dialect"], llm["base_url"], llm["model"]) == ("deepseek", "https://x.example/v1", "m")

    http.post("/v1/config", json={"dialect": "chatgpt_oauth", "model": "gpt-6.2-sol", "plan_saver": False})
    data = http.get("/v1/config").json()
    assert data["llm"]["base_url"] == "https://api.openai.com/v1" and data["llm"]["model"] == "gpt-6.2-sol"
    assert data["oauth"]["plan_saver"] is False and store.status()["model"] == "gpt-6.2-sol"
    assert "access-1" not in json.dumps(data) and "refresh-1" not in json.dumps(data)

    assert http.post("/v1/auth/oauth/logout").json()["revoked"] is True
    assert http.get("/v1/config").json()["llm"]["dialect"] == "deepseek"


@pytest.mark.parametrize(("saved", "expected"), [("made-up-model", "gpt-6.1-terra"), ("gpt-6.2-sol", "gpt-6.2-sol")])
def test_a_saved_model_the_account_lacks_is_replaced_at_launch(monkeypatch, openai, store, tmp_path, saved, expected):
    _signed_in(store)
    monkeypatch.setattr(server_module, "get_chatgpt_oauth_store", lambda: store)
    checked = threading.Event()
    listing = store.models

    def models():
        try:
            return listing()
        finally:
            checked.set()

    monkeypatch.setattr(store, "models", models)
    cfg = AppConfig()
    cfg.llm.dialect, cfg.llm.model = "chatgpt_oauth", saved
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.asr.mode, cfg.vad.backend = "mock", "energy"
    with TestClient(server_module.create_app(cfg), base_url="http://127.0.0.1:8790"):
        assert checked.wait(5)
        _until(lambda: store.status()["model"] == cfg.llm.model == expected)


def test_no_token_is_ever_returned_by_the_local_api(api, openai, store):
    http, _ = api
    _signed_in(store, id_token="id-token-1")
    opened = []
    oauth.webbrowser.open = lambda url: opened.append(url) or True
    replies = [http.post("/v1/auth/oauth/start", json={}).text, http.get("/v1/auth/oauth/status").text]
    replies += [http.get("/v1/config").text, http.get("/v1/auth/oauth/models").text]
    assert "id-token-1" in opened[0]  # OpenAI's page does get the hint
    for secret in ("id-token-1", "access-1", "refresh-1", "id_token_hint"):
        assert not any(secret in reply for reply in replies)
    assert http.post("/v1/auth/oauth/start", json={"account": "nope"}).status_code == 400


def test_signing_out_ends_a_running_request_before_revoking(monkeypatch, api, openai, store):
    http, _ = api
    _signed_in(store)
    http.post("/v1/config", json={"dialect": "chatgpt_oauth", "model": "gpt-6.1-terra"})
    monkeypatch.setattr(client_module, "get_chatgpt_oauth_store", lambda: store)
    events = []
    started = threading.Event()

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            try:
                while True:
                    yield b": keep-alive\n\n"
                    await asyncio.sleep(0.01)
            finally:
                events.append("request ended")

    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=Endless()))
    original = client_module.UnifiedDualModeLLM._stream_responses

    async def patched(self, payload):
        self._client = httpx.AsyncClient(transport=transport)
        async for item in original(self, payload):
            yield item

    monkeypatch.setattr(client_module.UnifiedDualModeLLM, "_stream_responses", patched)
    revoke = store._revoke
    monkeypatch.setattr(store, "_revoke", lambda data: events.append("revoked") or revoke(data))
    http.post("/v1/input/text", json={"text": "tell me a long story", "wait": False})
    assert started.wait(5)
    assert http.post("/v1/auth/oauth/logout").json()["revoked"] is True
    assert events == ["request ended", "revoked"]


def test_other_websites_cannot_start_or_end_a_sign_in(api, store):
    http, _ = api
    for path in ("start", "logout"):
        assert http.post(f"/v1/auth/oauth/{path}", headers={"Origin": "https://evil.example"}).status_code == 403
    assert not store.status()["pending"]


def test_plan_saver_skips_model_calls_on_half_spoken_sentences(api):
    from skydive_agent.agent.runtime import SkyDiveRuntime

    _, cfg = api
    cfg.llm.dialect = "chatgpt_oauth"
    runtime = SkyDiveRuntime(cfg)
    assert asyncio.run(runtime.submit_partial_speech("please find the cheapest"))["reason"] == "plan_saver"
    cfg.llm.dialect = "deepseek"
    assert not cfg.llm.saving_plan()


def test_choice_saved_by_the_mac_app_is_restored(monkeypatch):
    monkeypatch.delenv("SKYDIVE_DS_DIALECT", raising=False)
    monkeypatch.setenv("SKYDIVE_DS_LLM_DIALECT", "chatgpt_oauth")
    monkeypatch.setenv("SKYDIVE_PLAN_SAVER", "0")
    cfg = load_config()
    assert cfg.llm.uses_chatgpt_plan() and not cfg.llm.saving_plan()
