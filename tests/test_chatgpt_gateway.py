"""Synthetic issuer/reader HTTP contract. No external services or Owner profile."""

import base64
import json
import time
from dataclasses import replace
from urllib.parse import parse_qs, unquote_plus
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from healthcheck import assistant_period_read as runner
from healthcheck import chat_evidence_mcp as mcp
from healthcheck import chatgpt_gateway as gateway
from healthcheck.chat_evidence import _json
from test_assistant_period_read import bound as bound
from test_assistant_period_read import profile as profile
from test_assistant_period_read import sleep_profile as sleep_profile
from test_chat_evidence_mcp import HEADERS, TOKEN
from test_sleep_evidence import DAY

ISSUER = "https://identity.example/realms/test"
RESOURCE = "https://example.org/health/mcp"
CFG = gateway.GatewayConfig(
    issuer=ISSUER, introspection_endpoint=ISSUER + "/protocol/openid-connect/token/introspect",
    resource=RESOURCE, owner_subject="test-owner", chatgpt_client_id="test-chatgpt",
    introspection_client_id=RESOURCE, reader_port=8787,
)
EXT = "synthetic.external.access"
SECRET = "synthetic-introspection-only"
AUTH = {"Authorization": "Bearer " + EXT, **HEADERS}
LIST = {"id": 1, "jsonrpc": "2.0", "method": "tools/list", "params": {}}


def grant():
    return {"active": True, "iss": ISSUER, "aud": RESOURCE, "sub": CFG.owner_subject,
            "client_id": CFG.chatgpt_client_id, "scope": mcp.READ_SCOPE,
            "token_type": "Bearer", "exp": int(time.time()) + 300}


def client(issuer, reader, **kwargs):
    app = gateway.create_gateway(
        CFG, SecretStr(TOKEN), SecretStr(SECRET), issuer_transport=httpx.MockTransport(issuer),
        reader_transport=reader, **kwargs,
    )
    return TestClient(app, base_url="http://127.0.0.1:8788")


def forbidden(*_args, **_kwargs):
    pytest.fail("request crossed the access boundary")


def test_metadata_challenge_and_closed_routes():
    with client(forbidden, httpx.MockTransport(forbidden)) as http:
        for path in ("/.well-known/oauth-protected-resource",
                     "/.well-known/oauth-protected-resource/mcp"):
            response = http.get(path)
            assert response.json() == {
                "resource": RESOURCE, "authorization_servers": [ISSUER],
                "scopes_supported": [mcp.READ_SCOPE], "bearer_methods_supported": ["header"],
            }
            assert response.headers["cache-control"] == "no-store"
        assert http.get("/portal").status_code == 404
        assert http.post("/mcp?token=x").status_code == 400
        for headers in ({}, {"Authorization": "Bearer " + TOKEN},
                        {"Authorization": "Basic x"},
                        [("Authorization", "Bearer x"), ("Authorization", "Bearer y")]):
            response = http.post("/mcp", json=LIST, headers=headers)
            assert response.status_code == 401
            assert 'resource_metadata="http://127.0.0.1:8788/.well-known/' in (
                response.headers["www-authenticate"])
            assert mcp.READ_SCOPE in response.headers["www-authenticate"]
        assert http.post("/mcp", json=LIST, headers={**AUTH, "Host": "foreign.example"}
                         ).status_code == 400


@pytest.mark.parametrize(("changes", "status"), [
    ({"active": False}, 401), ({"active": 1}, 401), ({"iss": ISSUER + "/"}, 401),
    ({"sub": "someone-else"}, 401), ({"client_id": "other-client"}, 401),
    ({"aud": [RESOURCE, "another-resource"]}, 401), ({"aud": None}, 401),
    ({"token_type": "Refresh"}, 401), ({"act": {"sub": "other"}}, 401),
    ({"cnf": {}}, 401), ({"exp": 0}, 401), ({"exp": True}, 401),
    ({"nbf": 10**12}, 401), ({"scope": "health.evidence:read-all"}, 403),
])
def test_grant_failures_never_reach_reader(changes, status):
    def issuer(_):
        return httpx.Response(200, json={**grant(), **changes})

    with client(issuer, httpx.MockTransport(forbidden)) as http:
        result = http.post("/mcp", json=LIST, headers=AUTH)
        assert result.status_code == status and "www-authenticate" in result.headers


@pytest.mark.parametrize("failure", ["redirect", "unavailable", "duplicate", "size", "timeout"])
def test_issuer_failure_never_forwards_or_discloses(failure):
    def issuer(request):
        assert request.url == httpx.URL(CFG.introspection_endpoint)
        if failure == "timeout":
            raise httpx.ReadTimeout("sensitive detail")
        if failure == "redirect":
            return httpx.Response(307, headers={"Location": "https://another.example/"})
        if failure == "unavailable":
            return httpx.Response(503, text="sensitive detail")
        value = b" " * 65537 if failure == "size" else b'{"active":true,"active":false}'
        return httpx.Response(200, content=value, headers={"Content-Type": "application/json"})

    with client(issuer, httpx.MockTransport(forbidden)) as http:
        result = http.post("/mcp", json=LIST, headers=AUTH)
        assert result.status_code == 503 and result.content == b""


def test_forwarding_and_revocation():
    active = True
    issuer_calls, reader_calls = [], []

    def issuer(request):
        assert request.method == "POST" and str(request.url) == CFG.introspection_endpoint
        basic = request.headers["authorization"].removeprefix("Basic ")
        fields = base64.b64decode(basic).decode().split(":")
        assert [unquote_plus(field) for field in fields] == [CFG.introspection_client_id, SECRET]
        assert parse_qs(request.content.decode()) == {
            "token": [EXT], "token_type_hint": ["access_token"],
        }
        assert "origin" not in request.headers and TOKEN not in str(request.headers)
        issuer_calls.append(1)
        return httpx.Response(200, json={**grant(), "active": active})

    def reader(request):
        assert request.url == httpx.URL("http://127.0.0.1:8787/mcp")
        assert request.headers["host"] == "127.0.0.1:8787"
        assert request.headers["authorization"] == "Bearer " + TOKEN
        assert request.headers["origin"] == "https://expected.example"
        assert "x-forwarded-for" not in request.headers and "cookie" not in request.headers
        assert "external" not in str(request.headers) and SECRET not in str(request.headers)
        assert json.loads(request.content)["method"] == "ping"
        reader_calls.append(1)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}},
                              headers={"Set-Cookie": "private=1"})

    headers = {**AUTH, "Origin": "https://expected.example", "X-Forwarded-For": "synthetic",
               "Cookie": "private=1"}
    with client(issuer, httpx.MockTransport(reader)) as http:
        ping = {**LIST, "method": "ping"}
        response = http.post("/mcp", json=ping, headers=headers)
        assert response.status_code == 200 and "set-cookie" not in response.headers
        active = False
        response = http.post("/mcp", json=ping, headers=headers)
        assert response.status_code == 401 and len(issuer_calls) == 2 and len(reader_calls) == 1


@pytest.mark.anyio
async def test_grant_checked_after_body_receipt(anyio_backend):
    active = True

    class CompletedUpload(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal active
            yield json.dumps(LIST).encode()
            active = False

    def issuer(_):
        return httpx.Response(200, json={**grant(), "active": active})

    app = gateway.create_gateway(
        CFG, SecretStr(TOKEN), SecretStr(SECRET), issuer_transport=httpx.MockTransport(issuer),
        reader_transport=httpx.MockTransport(forbidden),
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http:
        response = await http.post("http://127.0.0.1:8788/mcp", content=CompletedUpload(),
                                   headers=AUTH)
        assert response.status_code == 401


@pytest.mark.parametrize("days", [7, 30])
def test_complete_bound_period_from_gateway(bound, days):
    config = mcp.MCPConfig(
        bound.profile, bound.profile_kind, ZoneInfo(bound.evaluation_zone),
        assistant_period=bound, gateway_token=TOKEN,
    )
    def issuer(_):
        return httpx.Response(200, json={**grant(), "aud": [RESOURCE]})

    with client(issuer, httpx.ASGITransport(app=mcp.create_app(config))) as http:
        init = http.post("/mcp", json={**LIST, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}}}, headers=AUTH)
        assert init.json()["result"]["instructions"] == mcp.ASSISTANT_INSTRUCTIONS
        tools = http.post("/mcp", json=LIST, headers=AUTH).json()["result"]["tools"]
        assert [tool["name"] for tool in tools] == ["read_assistant_period"]
        assert tools[0]["securitySchemes"] == [{"type": "oauth2", "scopes": [mcp.READ_SCOPE]}]
        assert tools[0]["_meta"]["securitySchemes"] == tools[0]["securitySchemes"]
        malformed = http.post("/mcp", json={**LIST, "jsonrpc": "1.0"}, headers=AUTH)
        assert malformed.status_code == 400
        assert malformed.json() == {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32600, "message": "invalid_request"}}
        args = {"days": days, "end_date": str(DAY)}
        call = {**LIST, "method": "tools/call",
                "params": {"name": "read_assistant_period", "arguments": args}}
        response = http.post("/mcp", json=call, headers=AUTH).json()["result"]
        assert response["isError"] is False
        payload = response["structuredContent"]
        assert payload == json.loads(response["content"][0]["text"])
        digest = runner.validate_complete_output(_json(payload["frame"]))
        assert digest["evidence"]["envelope_hash"] == payload["packet"]["envelope_hash"]
        assert digest["request"] == payload["packet"]["request"]
        assert digest["request"]["days"] == days
        assert http.post("/mcp", json=call, headers={**AUTH, "Origin": "https://foreign.example"}
                         ).status_code == 403
    legacy = mcp.create_app(replace(config, assistant_period=None))
    with client(issuer, httpx.ASGITransport(app=legacy)) as http:
        assert http.post("/mcp", json=LIST, headers=AUTH).status_code == 502


def test_bounded_requests_and_reader_failures():
    def issuer(_):
        return httpx.Response(200, json=grant())

    with client(issuer, httpx.MockTransport(forbidden)) as http:
        assert http.post("/mcp", content=b" " * 8200, headers=AUTH).status_code == 413
        assert http.post("/mcp", content=b'{"method":"ping","method":"ping"}',
                         headers=AUTH).status_code == 400
        message = {**LIST, "method": "tools/call", "params": {"name": "other"}}
        assert http.post("/mcp", json=message, headers=AUTH).json()["error"]["code"] == -32601
    for upstream in (httpx.Response(307, headers={"Location": "https://unexpected.example"}),
                     httpx.Response(401, text="internal detail"),
                     httpx.Response(200, content=b" " * (mcp.MAX_OUTPUT_BYTES + 1),
                                    headers={"Content-Type": "application/json"})):
        with client(issuer, httpx.MockTransport(lambda _, response=upstream: response)) as http:
            result = http.post("/mcp", json=LIST, headers=AUTH)
            assert result.status_code == 502 and result.content == b""


@pytest.mark.parametrize("values", [
    {"issuer": "http://identity.example"}, {"introspection_endpoint": "https://other.example/i"},
    {"resource": "https://user@secret.example/mcp"}, {"resource": "https://example.org/mcp?k=x"},
    {"reader_port": 8788}, {"owner_subject": ""}, {"chatgpt_client_id": ""},
])
def test_invalid_operator_settings(values):
    with pytest.raises(ValueError):
        gateway.GatewayConfig.model_validate({**CFG.model_dump(), **values})
