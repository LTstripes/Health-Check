"""Single-owner OAuth resource server in front of the separately bound local MCP reader."""

from __future__ import annotations

import argparse
import hmac
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote_plus, urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse, Response

from healthcheck.assistant_period_read import _load_json
from healthcheck.chat_evidence_mcp import MAX_OUTPUT_BYTES, MAX_REQUEST_BYTES, READ_SCOPE, _error

_METADATA = "/.well-known/oauth-protected-resource"
_READ = "read_assistant_period"
_RPC = {"initialize", "notifications/initialized", "ping", "tools/list", "tools/call"}
_NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_BEARER = re.compile(r"Bearer ([A-Za-z0-9._~+/\-]+=*)", re.IGNORECASE | re.ASCII)


class GatewayConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    issuer: str
    resource: str
    introspection_endpoint: str
    introspection_client_id: str = Field(min_length=1)
    chatgpt_client_id: str = Field(min_length=1)
    owner_subject: str = Field(min_length=1)
    reader_port: int = Field(ge=1, le=65535)
    listen_port: int = Field(default=8788, ge=1, le=65535)

    @model_validator(mode="after")
    def validate_endpoints(self):
        for value in (self.issuer, self.resource, self.introspection_endpoint):
            url = urlsplit(value)
            if (url.scheme != "https" or not url.hostname or url.username is not None
                    or url.query or url.fragment or not value.isascii()
                    or any(ord(char) < 33 or ord(char) == 127 for char in value)
                    or "\\" in value):
                raise ValueError("expected a pinned HTTPS URL")
        if (httpx.URL(self.issuer).netloc != httpx.URL(self.introspection_endpoint).netloc
                or self.reader_port == self.listen_port):
            raise ValueError("invalid introspection origin or loopback ports")
        return self


class _TooLarge(ValueError):
    pass


async def _bounded(chunks, limit: int) -> bytes:
    data = bytearray()
    async for chunk in chunks:
        if len(data) + len(chunk) > limit:
            raise _TooLarge
        data.extend(chunk)
    return bytes(data)


def _grant_status(claims: object, config: GatewayConfig) -> int:
    if not isinstance(claims, dict):
        return 401
    now = time.time()
    nbf = claims.get("nbf", 0)
    expiry = claims.get("exp")
    token_type = claims.get("token_type")
    if (claims.get("active") is not True
            or not isinstance(token_type, str) or token_type.lower() != "bearer"
            or claims.get("iss") != config.issuer or claims.get("sub") != config.owner_subject
            or claims.get("client_id") != config.chatgpt_client_id
            or claims.get("aud") not in (config.resource, [config.resource])
            or type(expiry) is not int or expiry <= now or type(nbf) is not int or nbf > now
            or "act" in claims or "cnf" in claims):
        return 401
    scopes = claims.get("scope")
    return 200 if isinstance(scopes, str) and READ_SCOPE in scopes.split(" ") else 403


async def _introspect(
    config: GatewayConfig, secret: SecretStr, token: str,
    transport: httpx.AsyncBaseTransport | None,
) -> int:
    # The pinned issuer verifies the presented token's signature and live grant.
    # Only the token goes to the issuer. Reader bodies and credentials stay local.
    # RFC 6749 §2.3.1 permits URL-shaped client IDs and reserved characters.
    auth = (quote_plus(config.introspection_client_id), quote_plus(secret.get_secret_value()))
    async with httpx.AsyncClient(transport=transport, trust_env=False, timeout=5) as http:
        async with http.stream(
            "POST", config.introspection_endpoint,
            auth=auth,
            data={"token": token, "token_type_hint": "access_token"},
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        ) as result:
            if (result.status_code != 200
                    or result.headers.get("content-type", "").split(";")[0] != "application/json"
                    or result.headers.get("content-encoding", "identity") != "identity"):
                return 503
            raw = await _bounded(result.aiter_bytes(), 64 * 1024)
    return _grant_status(_load_json(raw.decode("utf-8")), config)


def _oauth_catalog(body: bytes) -> JSONResponse:
    data = _load_json(body.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("result"), dict):
        raise ValueError("invalid tool catalog")
    tools = data["result"].get("tools")
    if not isinstance(tools, list) or len(tools) != 1 or not isinstance(tools[0], dict):
        raise ValueError("invalid tool catalog")
    tool = tools[0]
    hints = tool.get("annotations")
    if (tool.get("name") != _READ or not isinstance(hints, dict)
            or hints.get("readOnlyHint") is not True or hints.get("destructiveHint") is not False
            or "nextCursor" in data["result"]):
        raise ValueError("unexpected tool in gateway reader")
    # A synthetic facade advertises noauth. The gateway always requires Owner OAuth.
    security = [{"type": "oauth2", "scopes": [READ_SCOPE]}]
    tool["securitySchemes"] = security
    tool["_meta"] = {"securitySchemes": security}
    result = JSONResponse(data)
    if len(result.body) > MAX_OUTPUT_BYTES:
        raise _TooLarge
    return result


def create_gateway(
    config: GatewayConfig, reader_token: SecretStr, introspection_secret: SecretStr, *,
    issuer_transport: httpx.AsyncBaseTransport | None = None,
    reader_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    internal = reader_token.get_secret_value()
    if (len(internal) < 32 or not internal.isascii() or any(ch.isspace() for ch in internal)
            or not introspection_secret.get_secret_value()
            or internal == introspection_secret.get_secret_value()):
        raise ValueError("invalid gateway credentials")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    reader_url = f"http://127.0.0.1:{config.reader_port}/mcp"
    metadata_url = f"http://127.0.0.1:{config.listen_port}{_METADATA}/mcp"

    @app.middleware("http")
    async def no_store(request, call_next):
        response = await call_next(request)
        response.headers.update(_NO_STORE)
        return response

    @app.get(_METADATA)
    @app.get(_METADATA + "/mcp")
    async def metadata():
        return {"resource": config.resource, "authorization_servers": [config.issuer],
                "scopes_supported": [READ_SCOPE], "bearer_methods_supported": ["header"]}

    def denied(status: int, error: str | None = None):
        challenge = f'Bearer resource_metadata="{metadata_url}", scope="{READ_SCOPE}"'
        if error:
            challenge += f', error="{error}"'
        return Response(status_code=status, headers={"WWW-Authenticate": challenge})

    @app.api_route("/mcp", methods=["POST", "GET", "DELETE"])
    async def mcp(request: Request):
        if request.url.query:
            return Response(status_code=400)
        credentials = request.headers.getlist("authorization")
        match = (_BEARER.fullmatch(credentials[0]) if len(credentials) == 1
                 and len(credentials[0]) <= 8192 else None)
        if not match:
            return denied(401)
        token = match[1]
        if hmac.compare_digest(token, internal):
            return denied(401, "invalid_token")
        # Receive the bounded POST before checking the live grant. A slow body must
        # not extend an earlier authorization decision into a later reader call.
        raw = b""
        if request.method == "POST":
            try:
                raw = await _bounded(request.stream(), MAX_REQUEST_BYTES)
            except _TooLarge:
                return Response(status_code=413)
        try:
            status = await _introspect(config, introspection_secret, token, issuer_transport)
        except (httpx.HTTPError, ValueError, RecursionError):
            status = 503
        if status == 401:
            return denied(401, "invalid_token")
        if status == 403:
            return denied(403, "insufficient_scope")
        if status != 200:
            return Response(status_code=503)
        if request.method != "POST":
            return Response(status_code=405, headers={"Allow": "POST"})
        try:
            message = _load_json(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            return _error(None, -32700, "invalid_json", 400)
        if not isinstance(message, dict):
            return _error(None, -32600, "invalid_request", 400)
        method, params = message.get("method"), message.get("params", {})
        if (not isinstance(method, str) or method not in _RPC or not isinstance(params, dict)
                or (method == "tools/call" and params.get("name") != _READ)):
            if "id" not in message:
                return Response(status_code=202)
            request_id = message["id"]
            if isinstance(request_id, str):
                try:
                    request_id.encode("utf-8")
                except UnicodeError:
                    return _error(None, -32600, "invalid_request", 400)
            return _error(request_id if type(request_id) in (int, str) else None,
                          -32601, "unsupported_method")
        # Forward the original bytes, a fresh internal bearer and only protocol headers.
        # In particular preserve Origin for the reader's exact allowlist.
        forwarded = {}
        for name in ("origin", "accept", "content-type", "mcp-protocol-version"):
            values = request.headers.getlist(name)
            if len(values) > 1:
                return Response(status_code=400)
            if values:
                forwarded[name] = values[0]
        forwarded.update({"Authorization": "Bearer " + internal, "Accept-Encoding": "identity"})
        try:
            async with httpx.AsyncClient(
                transport=reader_transport, trust_env=False, timeout=60,
            ) as http:
                async with http.stream("POST", reader_url, headers=forwarded, content=raw) as read:
                    media = read.headers.get("content-type", "").split(";")[0]
                    if read.status_code not in (200, 429) and not (
                        read.status_code == 400 and media == "application/json"
                    ):
                        if read.status_code in (202, 400, 403, 406, 413, 415):
                            return Response(status_code=read.status_code)
                        return Response(status_code=502)
                    if (media != "application/json"
                            or read.headers.get("content-encoding", "identity") != "identity"):
                        return Response(status_code=502)
                    body = await _bounded(read.aiter_bytes(), MAX_OUTPUT_BYTES)
                    if method == "tools/list" and read.status_code == 200:
                        return _oauth_catalog(body)
                    return Response(
                        body, status_code=read.status_code, media_type="application/json",
                    )
        except (httpx.HTTPError, ValueError, RecursionError):
            return Response(status_code=502)

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        config = GatewayConfig.model_validate(_load_json(args.config.read_text(encoding="utf-8")))
        app = create_gateway(
            config, SecretStr(os.environ["HEALTHCHECK_MCP_GATEWAY_TOKEN"]),
            SecretStr(os.environ["HEALTHCHECK_OAUTH_INTROSPECTION_SECRET"]),
        )
    except (OSError, ValueError, KeyError, RecursionError):
        print("Check gateway configuration and required environment variables.", file=sys.stderr)
        return 2
    uvicorn.run(app, host="127.0.0.1", port=config.listen_port, proxy_headers=False,
                access_log=False, log_level="critical", limit_concurrency=8)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
