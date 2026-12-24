"""Local Sign in with ChatGPT OAuth support for the Codex provider.

The desktop app owns the loopback callback. Credentials are kept in a private
0600 file so the embedded Python runtime can refresh them without putting a
refresh token in the model configuration or in process arguments.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable

import httpx

from ..config import _default_user_data_dir


AUTHORIZATION_ENDPOINT = "https://auth.openai.com/api/accounts/authorize"
TOKEN_ENDPOINT = "https://auth.openai.com/api/accounts/oauth/token"
ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
DYNAMIC_CLIENT_ID = "dynamic_agent_client"
APP_NAME = "MiniSkydive"
SIGN_IN_TIMEOUT_S = 600.0
REVOKE_RETRY_WAITS = (0.5, 1.5)
REQUIRED_SCOPES = {"openid", "offline_access", "resource.invoke", "chatgpt.tokens.use.direct"}
# Tried in order against the account's own model list. The first entry is described by OpenAI as
# efficient and strong at visual understanding and computer use, which is what this app does.
PREFERRED_MODELS = ("gpt-6.1-terra", "gpt-6.2-sol", "gpt-6-luna", "gpt-6.1-sol")
# What stays on this Mac after signing out: who the accounts are, never their credentials.
_REGISTRATION_KEYS = ("client_id", "ext_agent_host_id", "email", "subject", "model", "other_accounts")
# Refresh errors after which the saved refresh token can never work again.
_DEAD_REFRESH_CODES = {
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused",
}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _decode_b64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _pkce() -> tuple[str, str]:
    verifier = _b64(secrets.token_bytes(32))
    challenge = _b64(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _safe_json(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _verify_rs256(token: str, jwks: dict[str, Any]) -> dict[str, Any]:
    """Verify the ID token with the JWKS using only Python's standard library."""
    pieces = token.split(".")
    if len(pieces) != 3:
        raise ValueError("invalid id_token")
    header = json.loads(_decode_b64(pieces[0]))
    claims = json.loads(_decode_b64(pieces[1]))
    if header.get("alg") != "RS256":
        raise ValueError("unsupported id_token algorithm")
    kid = header.get("kid")
    jwk = next((x for x in jwks.get("keys", []) if x.get("kid") == kid), None)
    if not isinstance(jwk, dict) or jwk.get("kty") != "RSA":
        raise ValueError("id_token key not found")
    n = int.from_bytes(_decode_b64(jwk["n"]), "big")
    e = int.from_bytes(_decode_b64(jwk["e"]), "big")
    sig = int.from_bytes(_decode_b64(pieces[2]), "big")
    size = (n.bit_length() + 7) // 8
    decoded = pow(sig, e, n).to_bytes(size, "big")
    digest = hashlib.sha256((pieces[0] + "." + pieces[1]).encode("ascii")).digest()
    digest_info = bytes.fromhex("3031300d060960864801650304020105000420") + digest
    expected = b"\x00\x01" + b"\xff" * (size - len(digest_info) - 3) + b"\x00" + digest_info
    if not secrets.compare_digest(decoded, expected):
        raise ValueError("id_token signature invalid")
    return claims


class _CallbackHandler(BaseHTTPRequestHandler):
    server: "_CallbackServer"
    timeout = 5  # a silent local connection must not block the real callback

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/auth/callback":
            self.send_error(404)
            return
        result = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        if not secrets.compare_digest(result.get("state", "").encode(), self.server.expected_state.encode()):
            self.send_error(400, "Unexpected sign-in response")
            return
        self.server.result = result
        ok = bool(result.get("code")) and not result.get("error")
        title = "Almost done" if ok else "Sign-in was not completed"
        note = "You can close this tab and go back to MiniSkydive." if ok else "Go back to MiniSkydive to try again."
        body = (
            "<!doctype html><meta charset=utf-8><title>MiniSkydive</title>"
            "<body style='font:16px -apple-system,sans-serif;margin:18vh auto;max-width:420px;text-align:center'>"
            f"<h2>{title}</h2><p>{note}</p></body>"
        )
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.server.event.set()

    def log_message(self, *_args: Any) -> None:
        return


class _CallbackServer(HTTPServer):
    allow_reuse_address = True

    def __init__(self, expected_state: str) -> None:
        super().__init__(("127.0.0.1", 0), _CallbackHandler)
        self.timeout = 1.0
        self.expected_state = expected_state
        self.event = threading.Event()
        self.result: dict[str, str] | None = None
        self.cancelled = False


class SignInError(Exception):
    """A sign-in problem whose message is safe to show to the user."""


class ChatGPTOAuthStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (_default_user_data_dir() / "chatgpt-oauth.json")
        self._lock = threading.RLock()  # guards _pending and file writes, never held during network calls
        # Held by a refresh, a sign-out and the end of a sign-in, so credentials change one at a time
        # and a refresh can never be saved to, or answered from, another account. Taken before _lock.
        self._refresh_lock = threading.Lock()
        self._pending: dict[str, Any] | None = None
        self._last_error = ""
        self.on_connected: Callable[[str], None] | None = None  # receives the model to use

    # ------------------------------------------------------------ file
    def _write(self, data: dict[str, Any]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.unlink(missing_ok=True)
            # Create the file private from the start so tokens are never briefly readable by others.
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)

    def _read(self) -> dict[str, Any]:
        return _safe_json(self.path)  # writes are atomic, so no lock is needed

    def _drop_tokens(self) -> None:
        """Forget the credentials but keep the registration, as OpenAI asks, for the next sign-in."""
        with self._lock:
            data = self._read()
            keep = {k: data[k] for k in _REGISTRATION_KEYS if data.get(k)}
            if keep:
                self._write(keep)
            else:
                self.path.unlink(missing_ok=True)

    # ------------------------------------------------------------ state
    def connected(self) -> bool:
        data = self._read()
        return bool(
            data.get("refresh_token")
            or (data.get("access_token") and float(data.get("expires_at", 0) or 0) > time.time())
        )

    def status(self) -> dict[str, Any]:
        data = self._read()
        return {
            "connected": self.connected(),
            "pending": self._pending is not None,
            "error": self._last_error,
            "email": str(data.get("email") or ""),
            "model": str(data.get("model") or ""),
            "other_accounts": self._other_accounts(data),
        }

    @staticmethod
    def _other_accounts(data: dict[str, Any]) -> list[dict[str, str]]:
        """Accounts connected earlier. Two workspaces can share an email, so repeats get a suffix."""
        others = data.get("other_accounts") or {}
        emails = [str(data.get("email") or ""), *(str(a.get("email") or "") for a in others.values())]
        out = []
        for client_id, account in others.items():
            email = str(account.get("email") or "")
            label = email if email and emails.count(email) == 1 else f"{email or 'ChatGPT account'} ({client_id[-4:]})"
            out.append({"id": client_id, "label": label})
        return out

    def set_model(self, model: str) -> None:
        with self._lock:
            data = self._read()
            if data and model and data.get("model") != model:
                self._write({**data, "model": model})

    # ------------------------------------------------------------ tokens
    def access_token(self, *, rejected: str = "") -> str | None:
        """Return a usable access token, refreshing when it is about to expire or was just rejected."""
        with self._refresh_lock:
            data = self._read()
            current = str(data.get("access_token") or "")
            fresh = float(data.get("expires_at", 0) or 0) > time.time() + 60
            if current and fresh and current != rejected:
                return current
            if not data.get("refresh_token"):
                return None
            response = httpx.post(
                TOKEN_ENDPOINT,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": data["refresh_token"],
                    "client_id": data["client_id"],
                    "resource": RESOURCE,
                },
                timeout=20,
            )
            if response.status_code >= 400:
                if _error_code(response) in _DEAD_REFRESH_CODES:
                    self._drop_tokens()
                    self._last_error = "Your ChatGPT sign-in has expired. Please sign in again."
                    return None
                raise RuntimeError(f"Could not renew the ChatGPT sign-in (HTTP {response.status_code}). Please try again.")
            token = response.json()
            with self._lock:
                latest = self._read()
                if latest.get("refresh_token") != data["refresh_token"]:
                    return None  # another MiniSkydive process changed the sign-in meanwhile
                self._write({
                    **latest,
                    "access_token": token["access_token"],
                    "refresh_token": token.get("refresh_token") or data["refresh_token"],
                    "id_token": token.get("id_token") or data.get("id_token", ""),
                    "scope": token.get("scope") or data.get("scope", ""),
                    "expires_at": time.time() + float(token.get("expires_in", 3600)),
                })
            return str(token["access_token"])

    def models(self) -> list[dict[str, str]]:
        """Models this ChatGPT account may use and that can read screenshots, in OpenAI's order."""
        token = self.access_token()
        if not token:
            return []
        response = httpx.get(f"{RESOURCE}/models", headers={"Authorization": f"Bearer {token}"}, timeout=20)
        if response.status_code == 401 and (token := self.access_token(rejected=token)):
            response = httpx.get(f"{RESOURCE}/models", headers={"Authorization": f"Bearer {token}"}, timeout=20)
        response.raise_for_status()
        out: list[dict[str, str]] = []
        for item in response.json().get("models") or []:
            if not isinstance(item, dict) or not item.get("slug") or item.get("visibility") != "list":
                continue
            if isinstance(item.get("input_modalities"), list) and "image" not in item["input_modalities"]:
                continue
            out.append({"slug": str(item["slug"]), "name": str(item.get("display_name") or item["slug"])})
        return out

    def choose_model(self) -> str:
        """Keep the saved model while the account still offers it, otherwise pick a suitable one."""
        saved = str(self._read().get("model") or "")
        try:
            slugs = [m["slug"] for m in self.models()]
        except (httpx.HTTPError, RuntimeError, ValueError):
            return saved or PREFERRED_MODELS[0]  # still usable; the user can change it in Settings
        if saved in slugs:
            return saved
        chosen = next((m for m in PREFERRED_MODELS if m in slugs), slugs[0] if slugs else PREFERRED_MODELS[0])
        self.set_model(chosen)
        return chosen

    def cancel_sign_in(self) -> None:
        """Abandon an open sign-in. Approving its page later has no effect."""
        with self._lock:
            if self._pending:
                self._pending["callback"].cancelled = True
                self._pending = None

    def sign_out(self) -> bool:
        """Revoke the session at OpenAI and forget the tokens. Returns whether revocation was confirmed."""
        self.cancel_sign_in()
        with self._refresh_lock:  # a refresh in flight would replace the token being revoked
            data = self._read()
            self._last_error = ""
            revoked = not data.get("refresh_token")
            for wait in (*REVOKE_RETRY_WAITS, None):
                if revoked:
                    break
                try:
                    status = self._revoke(data)
                except (httpx.HTTPError, ValueError):
                    status = 0  # no usable answer
                revoked = status == 200
                if revoked or wait is None or 400 <= status < 500:
                    break
                time.sleep(wait)
            self._drop_tokens()
            return revoked

    @staticmethod
    def _revoke(data: dict[str, Any]) -> int:
        meta = httpx.get(f"{ISSUER}/.well-known/openid-configuration", timeout=5)
        meta.raise_for_status()
        endpoint = str(meta.json().get("revocation_endpoint") or "")
        if not endpoint.startswith(f"{ISSUER}/"):
            raise ValueError("unexpected revocation endpoint")
        body = {"token": data["refresh_token"], "token_type_hint": "refresh_token", "client_id": data["client_id"]}
        return httpx.post(endpoint, data=body, timeout=5).status_code

    # ------------------------------------------------------------ sign-in
    def start(self, *, account: str = "", new_account: bool = False) -> str:
        """Open the approval page for the current account, a saved one, or a new one.

        The returned URL can carry an ID token as a hint. Never log it or send it to a client.
        """
        with self._lock:
            saved = self._read()
            issued_client_id = "" if new_account else (account or str(saved.get("client_id") or ""))
            registration = saved
            if issued_client_id and issued_client_id != saved.get("client_id"):
                registration = (saved.get("other_accounts") or {})[issued_client_id]
            if self._pending and self._pending["client_id"] == issued_client_id:
                self._open_browser(self._pending["url"])
                return str(self._pending["url"])
            if self._pending:
                self._pending["callback"].cancelled = True
            self._last_error = ""
            if not saved.get("ext_agent_host_id"):
                # OpenAI requires one stable UUIDv4 per computer, saved before the first sign-in.
                saved["ext_agent_host_id"] = f"urn:uuid:{uuid.uuid4()}"
                self._write(saved)
            state = _b64(secrets.token_bytes(24))
            nonce = _b64(secrets.token_bytes(24))
            verifier, challenge = _pkce()
            callback = _CallbackServer(state)
            redirect = f"http://127.0.0.1:{callback.server_port}/auth/callback"
            params = {
                "client_id": issued_client_id or DYNAMIC_CLIENT_ID,
                "response_type": "code",
                "redirect_uri": redirect,
                "scope": SCOPES,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
                "nonce": nonce,
                "resource": RESOURCE,
                "ext_agent_host_id": saved["ext_agent_host_id"],
            }
            if issued_client_id:
                if registration.get("id_token"):
                    params["id_token_hint"] = str(registration["id_token"])
                if registration.get("email"):
                    params["login_hint"] = str(registration["email"])
            else:
                params["agent_name_hint"] = APP_NAME
            url = AUTHORIZATION_ENDPOINT + "?" + urllib.parse.urlencode(params)
            pending = {
                "verifier": verifier, "nonce": nonce, "redirect": redirect, "url": url,
                "client_id": issued_client_id, "callback": callback,
                "subject": str(registration.get("subject") or "") if issued_client_id else "",
            }
            self._pending = pending
        threading.Thread(
            target=self._wait_for_callback, args=(callback, pending), name="miniskydive-chatgpt-oauth", daemon=True
        ).start()
        self._open_browser(url)
        return url

    def _open_browser(self, url: str) -> None:
        try:
            opened = webbrowser.open(url)
        except Exception:
            opened = False
        if not opened:
            self._last_error = "Could not open your browser. Set a default browser and try again."

    def _wait_for_callback(self, callback: _CallbackServer, pending: dict[str, Any]) -> None:
        connected = False
        try:
            deadline = time.time() + SIGN_IN_TIMEOUT_S
            while not callback.event.is_set() and not callback.cancelled and time.time() < deadline:
                callback.handle_request()
            if callback.cancelled:
                return
            if callback.result is None:
                raise SignInError("Sign-in timed out. Please try again.")
            connected = self._finish(callback.result, pending)
        except Exception as exc:
            if not isinstance(exc, SignInError):
                print(f"[OAuth] sign-in failed: {type(exc).__name__}", flush=True)
            with self._lock:
                if not callback.cancelled:  # an abandoned attempt must not report over a newer one
                    known = isinstance(exc, SignInError)
                    self._last_error = str(exc) if known else "Sign-in could not be completed. Please try again."
        finally:
            callback.server_close()
        model = self.choose_model() if connected else ""
        with self._lock:
            if connected and not callback.cancelled and self.on_connected is not None:
                self.on_connected(model)
            if self._pending is pending:
                self._pending = None

    def _finish(self, result: dict[str, str], pending: dict[str, Any]) -> bool:
        if result.get("error") == "access_denied":
            raise SignInError("Permission was not given, so your ChatGPT plan is not connected.")
        if result.get("error") or not result.get("code"):
            raise SignInError("ChatGPT returned a sign-in error. Please try again.")
        supplied = result.get("client_id", "")
        client_id = pending["client_id"] or supplied
        if not client_id or client_id == DYNAMIC_CLIENT_ID or (supplied and supplied != client_id):
            raise SignInError("ChatGPT returned an unexpected registration. Please try again.")
        response = httpx.post(
            TOKEN_ENDPOINT,
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": result["code"],
                "code_verifier": pending["verifier"],
                "redirect_uri": pending["redirect"],
                "resource": RESOURCE,
            },
            timeout=20,
        )
        if response.status_code >= 400:
            raise SignInError(f"ChatGPT did not accept the sign-in (HTTP {response.status_code}). Please try again.")
        token = response.json()
        id_token = str(token.get("id_token") or "")
        jwks = httpx.get(f"{ISSUER}/.well-known/jwks.json", timeout=15)
        jwks.raise_for_status()
        claims = _verify_rs256(id_token, jwks.json())
        audience = claims.get("aud")
        if claims.get("iss") != ISSUER or client_id not in (audience if isinstance(audience, list) else [audience]):
            raise ValueError("id_token issuer or audience invalid")
        if claims.get("nonce") != pending["nonce"] or float(claims.get("exp", 0)) <= time.time():
            raise ValueError("id_token nonce or expiry invalid")
        if not claims.get("sub") or (pending["subject"] and claims["sub"] != pending["subject"]):
            raise SignInError("That is a different ChatGPT account from the one connected before.")
        scope = str(token.get("scope") or "")
        if REQUIRED_SCOPES - set(scope.split()):
            raise SignInError("Permission to use your ChatGPT plan was not given.")
        with self._refresh_lock, self._lock:
            if pending["callback"].cancelled:
                return False  # signed out, or another sign-in was started, in the meantime
            saved = self._read()
            others = dict(saved.get("other_accounts") or {})
            if saved.get("client_id") and saved["client_id"] != client_id:
                # Keep the previous account's record apart so it can be chosen again.
                shared = ("ext_agent_host_id", "other_accounts")
                others[saved["client_id"]] = {k: v for k, v in saved.items() if k not in shared}
            known = others.pop(client_id, {})
            self._write({
                "ext_agent_host_id": saved["ext_agent_host_id"],
                "other_accounts": others,
                "model": known.get("model") or saved.get("model") or "",
                "client_id": client_id,
                "access_token": token["access_token"],
                "refresh_token": token.get("refresh_token", ""),
                "id_token": id_token,
                "scope": scope,
                "expires_at": time.time() + float(token.get("expires_in", 3600)),
                "email": claims.get("email", ""),
                "subject": claims["sub"],
            })
            return True


def _error_code(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    err = body.get("error") if isinstance(body, dict) else None
    return str(err.get("code") or "") if isinstance(err, dict) else str(err or "")


_STORE: ChatGPTOAuthStore | None = None


def get_chatgpt_oauth_store() -> ChatGPTOAuthStore:
    global _STORE
    if _STORE is None:
        _STORE = ChatGPTOAuthStore()
    return _STORE
