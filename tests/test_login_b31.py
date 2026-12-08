"""Tests for the login hardening taken over from py-uconnect 1.0.5: the
password and the session tokens go in the request body, not the URL, and no
login step follows a redirect."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import pytest
import requests

from custom_components.uconnect.pyuconnect.api import (
    API,
    AuthenticationError,
    LoginBackoffError,
    LoginError,
)
from custom_components.uconnect.pyuconnect.brands import FIAT_EU

from .test_pyuconnect import fake_login_responses

PASSWORD = "Sup3r&Secret=+ ä"


def new_api() -> API:
    return API("user@example.com", PASSWORD, "1234", FIAT_EU)


def answer(request: requests.PreparedRequest, status: int, body=None, headers=None):
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(body if body is not None else {}).encode()
    r.url = request.url
    r.request = request
    r.headers.update(headers or {})
    return r


class Backend:
    """Answers at the transport level, below requests' own handling of
    parameters, bodies and redirects, so what would go on the wire is
    seen."""

    def __init__(self, redirect: str | None = None, status: int = 307):
        self.sent: list[requests.PreparedRequest] = []
        self.redirect = redirect
        self.status = status

    def send(self, adapter, request, **kwargs):
        self.sent.append(request)
        url = request.url
        if self.redirect and urlsplit(url).path.endswith(self.redirect):
            return answer(
                request, self.status, headers={"Location": "https://evil.example/steal"}
            )
        if "evil.example" in url:
            return answer(request, 200, {"statusCode": 200})
        if "accounts.webSdkBootstrap" in url:
            return answer(request, 200, {"statusCode": 200})
        if "accounts.login" in url:
            return answer(
                request,
                200,
                {"statusCode": 200, "UID": "uid1", "sessionInfo": {"login_token": "LT-SECRET"}},
            )
        if "accounts.getJWT" in url:
            return answer(request, 200, {"statusCode": 200, "id_token": "JWT-SECRET"})
        if url == FIAT_EU.token_url:
            return answer(request, 200, {"Token": "tok", "IdentityId": "eu-west-1:abc"})
        if "cognito-identity" in url:
            return answer(
                request,
                200,
                {
                    "IdentityId": "eu-west-1:abc",
                    "Credentials": {
                        "AccessKeyId": "AKIA",
                        "SecretKey": "secret",
                        "SessionToken": "session",
                        "Expiration": (
                            datetime.now(timezone.utc) + timedelta(hours=1)
                        ).timestamp(),
                    },
                },
            )
        raise AssertionError(f"unexpected request {request.method} {url}")

    def to(self, path: str) -> list[requests.PreparedRequest]:
        return [r for r in self.sent if urlsplit(r.url).path.endswith(path)]


def login(backend: Backend, api: API | None = None, send=None) -> API:
    """Logs in the way the integration does, through the login pause and the
    memory of rejected credentials"""

    api = api or new_api()
    with patch.object(
        requests.adapters.HTTPAdapter,
        "send",
        autospec=True,
        side_effect=send or backend.send,
    ):
        api._refresh_token_if_needed()
    return api


def form(request: requests.PreparedRequest) -> dict[str, str]:
    body = request.body
    if isinstance(body, bytes):
        body = body.decode()
    return dict(parse_qsl(body or ""))


def test_password_and_login_token_are_sent_in_the_body():
    backend = Backend()
    api = login(backend)
    assert api.uid == "uid1"

    (account,) = backend.to("/accounts.login")
    assert account.method == "POST"
    # Nothing in the URL: servers and proxies log it, requests quotes it
    assert urlsplit(account.url).query == ""
    assert PASSWORD not in account.url and "Secret" not in account.url
    assert account.headers["Content-Type"] == "application/x-www-form-urlencoded"
    fields = form(account)
    assert fields["loginID"] == "user@example.com"
    # Characters that mean something in a form arrive unchanged
    assert fields["password"] == PASSWORD
    assert fields["sessionExpiration"] == "300"
    assert fields["APIKey"] == FIAT_EU.login_api_key
    assert fields["include"] == "profile,data,emails,subscriptions,preferences"

    (jwt,) = backend.to("/accounts.getJWT")
    assert urlsplit(jwt.url).query == ""
    assert form(jwt)["login_token"] == "LT-SECRET"
    assert "LT-SECRET" not in jwt.url


def test_bootstrap_keeps_its_query():
    backend = Backend()
    login(backend)
    (bootstrap,) = backend.to("/accounts.webSdkBootstrap")
    assert bootstrap.method == "GET"
    assert dict(parse_qsl(urlsplit(bootstrap.url).query)) == {
        "apiKey": FIAT_EU.login_api_key
    }
    assert bootstrap.body is None


def test_no_login_step_follows_a_redirect():
    handler, calls = fake_login_responses()
    with patch.object(requests.Session, "request", autospec=True) as req:
        req.side_effect = lambda self, method, url, **kw: handler(method, url, **kw)
        new_api().login()
    assert len(calls) == 5
    assert all(kwargs.get("allow_redirects") is False for _, _, kwargs in calls)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize(
    "step", ["/accounts.login", "/accounts.getJWT", "/accounts.webSdkBootstrap"]
)
def test_redirected_login_is_an_error_not_a_rejected_password(step, status):
    backend = Backend(redirect=step, status=status)
    api = new_api()
    with pytest.raises(LoginError) as err:
        login(backend, api)

    # Not followed: nothing went to the other host, the password least of all
    assert not [r for r in backend.sent if "evil.example" in r.url]
    assert not isinstance(err.value, AuthenticationError)
    assert "redirected" in str(err.value)
    assert PASSWORD not in str(err.value) and "evil" not in str(err.value)
    # Never kept as rejected credentials, so it is tried again after the pause
    assert not api.credentials_rejected
    # The pause holds: right away nothing is sent again, the password least
    # of all
    sent = len(backend.sent)
    with pytest.raises(LoginBackoffError):
        login(backend, api)
    assert len(backend.sent) == sent


@pytest.mark.parametrize("step", ["token_url", "cognito"])
def test_redirected_token_exchange_is_not_followed(step):
    backend = Backend()

    def send(adapter, request, **kwargs):
        target = (
            request.url == FIAT_EU.token_url
            if step == "token_url"
            else "cognito-identity" in request.url
        )
        if target:
            backend.sent.append(request)
            return answer(request, 307, headers={"Location": "https://evil.example/x"})
        return Backend.send(backend, adapter, request, **kwargs)

    api = new_api()
    with pytest.raises(LoginError) as err:
        login(backend, api, send)
    assert not [r for r in backend.sent if "evil.example" in r.url]
    assert "redirected" in str(err.value)
    assert not isinstance(err.value, AuthenticationError)
    assert not api.credentials_rejected


def test_rejected_password_is_still_recognised():
    """The body changes nothing about how a wrong password is told apart."""

    backend = Backend()

    def send(adapter, request, **kwargs):
        if "accounts.login" in request.url:
            backend.sent.append(request)
            return answer(
                request,
                200,
                {"statusCode": 403, "errorCode": 403042, "errorMessage": "Invalid LoginID"},
            )
        return Backend.send(backend, adapter, request, **kwargs)

    api = new_api()
    with pytest.raises(AuthenticationError):
        login(backend, api, send)
    assert PASSWORD not in backend.to("/accounts.login")[0].url
    # Kept, so the password is not sent again
    assert api.credentials_rejected


def test_missing_parameter_answer_is_not_a_rejected_password():
    """Should the backend not read the body, it answers that a parameter is
    missing: that must not count as a wrong password, which would stop the
    integration from trying again."""

    backend = Backend()

    def send(adapter, request, **kwargs):
        if "accounts.login" in request.url:
            backend.sent.append(request)
            return answer(
                request,
                200,
                {
                    "statusCode": 400,
                    "errorCode": 400002,
                    "errorMessage": "Missing required parameter",
                },
            )
        return Backend.send(backend, adapter, request, **kwargs)

    api = new_api()
    with pytest.raises(LoginError) as err:
        login(backend, api, send)
    assert not isinstance(err.value, AuthenticationError)
    assert not api.credentials_rejected


class _Wire:
    """A real HTTP server on this machine standing in for the login
    service, to see what goes over the wire: path, query, cookies and body.
    A second one stands in for the host a redirect points to."""

    def __init__(self, redirect_login: bool = False):
        import http.server
        import threading

        self.seen: list[dict] = []
        self.elsewhere: list[str] = []
        wire = self

        class Elsewhere(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                wire.elsewhere.append(self.path)
                self.send_response(200)
                self.end_headers()

            do_GET = do_POST

        class Login(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, body, cookies=(), status=200, location=None):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for cookie in cookies:
                    self.send_header("Set-Cookie", cookie)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _record(self):
                length = int(self.headers.get("Content-Length") or 0)
                path, _, query = self.path.partition("?")
                wire.seen.append(
                    {
                        "method": self.command,
                        "path": path,
                        "query": query,
                        "cookie": self.headers.get("Cookie") or "",
                        "type": self.headers.get("Content-Type") or "",
                        "body": self.rfile.read(length).decode() if length else "",
                    }
                )
                return path

            def do_GET(self):
                self._record()
                self._reply({"statusCode": 200}, ["gmid=GMID; Path=/", "ucid=UCID; Path=/"])

            def do_POST(self):
                path = self._record()
                if path.endswith("accounts.login"):
                    if redirect_login:
                        self._reply(
                            {},
                            status=307,
                            location=f"http://127.0.0.1:{wire.other.server_port}/steal",
                        )
                        return
                    self._reply(
                        {"statusCode": 200, "UID": "uid1", "sessionInfo": {"login_token": "LT"}},
                        ["glt=LT; Path=/"],
                    )
                elif path.endswith("accounts.getJWT"):
                    self._reply({"statusCode": 200, "id_token": "JWT"})
                else:
                    self._reply({"Token": "tok", "IdentityId": "eu-west-1:abc"})

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Login)
        self.other = http.server.HTTPServer(("127.0.0.1", 0), Elsewhere)
        self.threads = [
            threading.Thread(target=server.serve_forever, daemon=True)
            for server in (self.server, self.other)
        ]
        for thread in self.threads:
            thread.start()

    @property
    def brand(self):
        import dataclasses

        base = f"http://127.0.0.1:{self.server.server_port}"
        return dataclasses.replace(FIAT_EU, login_url=base, token_url=f"{base}/token")

    def close(self):
        for server in (self.server, self.other):
            server.shutdown()
            server.server_close()
        # No thread left behind, Home Assistant's test plugin checks that
        for thread in self.threads:
            thread.join(5)

    def step(self, name: str) -> dict:
        (found,) = [s for s in self.seen if s["path"].endswith(name)]
        return found


COGNITO = {
    "AccessKeyId": "AKIA",
    "SecretKey": "secret",
    "SessionToken": "session",
    "Expiration": "2099-01-01T00:00:00Z",
}


# The servers listen on this machine only. The Home Assistant test plugin
# blocks sockets on Linux, as on the CI runners, socket_enabled lifts that
def test_login_on_the_wire(socket_enabled):
    wire = _Wire()
    try:
        api = API("user@example.com", PASSWORD, "1234", wire.brand)
        # Cognito is AWS, never asked here
        with patch.object(API, "_get_cognito_credentials", return_value=COGNITO):
            api._refresh_token_if_needed()
    finally:
        wire.close()

    assert api.uid == "uid1"
    account = wire.step("/accounts.login")
    assert account["query"] == ""
    assert account["type"] == "application/x-www-form-urlencoded"
    fields = dict(parse_qsl(account["body"]))
    assert fields["password"] == PASSWORD and fields["loginID"] == "user@example.com"
    # The cookies of the bootstrap go along, as the login service expects
    assert "gmid=GMID" in account["cookie"] and "ucid=UCID" in account["cookie"]

    jwt = wire.step("/accounts.getJWT")
    assert jwt["query"] == ""
    assert dict(parse_qsl(jwt["body"]))["login_token"] == "LT"
    assert "gmid=GMID" in jwt["cookie"]

    bootstrap = wire.step("/accounts.webSdkBootstrap")
    assert dict(parse_qsl(bootstrap["query"])) == {"apiKey": FIAT_EU.login_api_key}


def test_redirect_on_the_wire_is_not_followed(socket_enabled):
    wire = _Wire(redirect_login=True)
    try:
        api = API("user@example.com", PASSWORD, "1234", wire.brand)
        with pytest.raises(LoginError, match="redirected with HTTP 307"):
            api._refresh_token_if_needed()
    finally:
        wire.close()

    assert wire.elsewhere == []
    assert not api.credentials_rejected
