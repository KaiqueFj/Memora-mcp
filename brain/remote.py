"""Loopback entry point. OAuth resource server only, never an authorization server."""

import logging
import os
import re
import secrets
import time
from asyncio import timeout, to_thread
from contextlib import asynccontextmanager
from hashlib import sha256

import jwt
import psycopg
import uvicorn
from fastapi import FastAPI, Request, Response
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import ValidationError
from starlette.middleware.exceptions import ExceptionMiddleware

from .publisher import MAX_BATCH, UUID_PATTERN, endpoint, tls_context
from .reader import Reader
from .replica import Conflict, Denied, Limited, apply_batch, authorized, connect, manifest
from .tools import INSTRUCTIONS, register


class Verifier:
    def __init__(self, issuer, jwks, resource):
        endpoint(issuer)
        endpoint(jwks)
        self.issuer = issuer
        self.resource = resource
        self.keys = jwt.PyJWKClient(
            jwks, timeout=3, lifespan=60, cooldown_duration=2, ssl_context=tls_context()
        )

    def verify(self, token, scope):
        try:
            header = jwt.get_unverified_header(token)
            if (
                header.get("typ") != "at+jwt"
                or header.get("alg") != "RS256"
                or not header.get("kid")
            ):
                return None
            key = self.keys.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                issuer=self.issuer,
                audience=self.resource,
                options={
                    "strict_aud": True,
                    "require": ["exp", "iat", "sub", "client_id", "jti", "scope", "vault_id"],
                },
            )
            if (
                not all(
                    isinstance(claims[k], str) and 0 < len(claims[k]) <= 512
                    for k in ("sub", "client_id", "jti", "scope", "vault_id")
                )
                or not re.fullmatch(UUID_PATTERN, claims["vault_id"])
                or type(claims["exp"]) is not int
                or type(claims["iat"]) is not int
                or claims["exp"] - claims["iat"] > 3600
            ):
                return None
            access = AccessToken(
                token=token,
                subject=claims["sub"],
                client_id=claims["client_id"],
                expires_at=claims["exp"],
                scopes=claims["scope"].split(),
                resource=self.resource,
                claims=claims,
            )
            if scope in access.scopes:
                with authorized(claims["vault_id"], access=access, scope=scope, verifying=True):
                    pass
            return access  # SDK enforces required scopes even on tools/list and initialize.
        except Limited:
            raise
        except Exception:
            return None

    async def verify_token(self, token):
        return await to_thread(self.verify, token, "notes:read")


class Limits:
    """Single-process development budget. Bound actual bytes even with chunked uploads."""

    def __init__(self, app, base):
        self.app = app
        self.base = base
        self.host = endpoint(base).netloc
        self.reset = self.count = self.active = 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        headers = request.headers
        if (
            headers.getlist("host") != [self.host]
            or headers.getlist("origin") not in ([], [self.base])
            or len(headers.getlist("authorization")) > 1
            or scope["query_string"]
            or len(headers.get("authorization", "")) > 8192
        ):
            return await Response(status_code=400)(scope, receive, send)
        if time.monotonic() >= self.reset:
            self.reset, self.count = time.monotonic() + 60, 0
        self.count += 1
        if self.count > 240 or self.active >= 8:
            return await Response(status_code=429, headers={"Retry-After": "60"})(
                scope, receive, send
            )
        self.active += 1
        started = False

        async def safe_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message["headers"].append((b"cache-control", b"no-store"))
            await send(message)

        try:
            async with timeout(15):
                body = bytearray()
                cap = MAX_BATCH if scope["path"].endswith("/sync") else 16384
                async for chunk in request.stream():
                    if len(body) + len(chunk) > cap:
                        return await Response(status_code=413)(scope, receive, send)
                    body.extend(chunk)
                sent = False

                async def replay():
                    nonlocal sent
                    if sent:
                        return await receive()
                    sent = True
                    return {"type": "http.request", "body": bytes(body)}

                await self.app(scope, replay, safe_send)
        except Exception:
            if not started:
                await Response(status_code=503)(scope, receive, send)
        finally:
            self.active -= 1


def bearer(request):
    value = request.headers.get("authorization", "")
    if not value.startswith("Bearer ") or len(value) <= 7:
        raise Denied
    return value[7:]


def create_app():
    base = os.environ["MEMORA_BASE"]
    origin = endpoint(base)
    if origin.path:
        raise ValueError("Configure a service origin without a path")
    resource = base + "/mcp"
    verifier = Verifier(os.environ["MEMORA_ISSUER"], os.environ["MEMORA_JWKS"], resource)
    mcp = FastMCP(
        "Memora",
        instructions=INSTRUCTIONS + " Results reflect only the last published snapshot.",
        stateless_http=True,
        json_response=True,
        token_verifier=verifier,
        auth=AuthSettings(
            issuer_url=verifier.issuer,
            resource_server_url=resource,
            required_scopes=["notes:read"],
            validate_token_resource=True,
        ),
        transport_security=TransportSecuritySettings(
            allowed_hosts=[origin.netloc], allowed_origins=[base]
        ),
    )
    register(mcp, Reader())
    transport = mcp.streamable_http_app()

    @asynccontextmanager
    async def lifespan(app):
        with connect() as db:
            if db.execute("SELECT version FROM memora_schema").fetchall() != [{"version": 1}]:
                raise RuntimeError("Run migration first")
        async with mcp.session_manager.run():
            yield

    app = FastAPI(
        lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False
    )
    app.add_middleware(Limits, base=base)

    @app.exception_handler(Denied)
    def denied(request, exc):
        return Response(status_code=403)

    @app.exception_handler(Limited)
    def limited(request, exc):
        return Response(status_code=429, headers={"Retry-After": "60"})

    # SDK authentication runs outside the mounted app's route exception handlers.
    transport.add_middleware(ExceptionMiddleware, handlers={Limited: limited})

    @app.exception_handler(Conflict)
    @app.exception_handler(psycopg.IntegrityError)
    def conflict(request, exc):
        return Response(status_code=409)

    route = "/mcp/vaults/{vault}/"

    @app.api_route(route + "publisher", methods=["POST", "DELETE"])
    def enroll(vault: str, request: Request):
        access = verifier.verify(bearer(request), "publisher:manage")
        with authorized(vault, access=access, scope="publisher:manage", write=True) as (db, row):
            if request.method == "DELETE":
                if not row["enrolled"]:
                    return Response(status_code=204)
                db.execute("DELETE FROM sections WHERE vault_id=%s", (vault,))
                db.execute(
                    """UPDATE documents SET revision=revision+1,path=NULL,version=NULL,body=NULL,
                              modified=NULL,project=NULL,kind=NULL,tags=NULL,links=NULL,checkpoint=NULL,
                              chunk_count=0 WHERE vault_id=%s AND path IS NOT NULL""",
                    (vault,),
                )
                db.execute(
                    "UPDATE vaults SET publisher=NULL,synced=NULL,snapshot=snapshot+1 WHERE vault_id=%s",
                    (vault,),
                )
                return Response(status_code=204)
            if row["enrolled"]:
                raise Conflict
            token = secrets.token_urlsafe(32)
            db.execute(
                "UPDATE vaults SET publisher=%s WHERE vault_id=%s",
                (sha256(token.encode()).digest(), vault),
            )
            return {"device": token}

    @app.get(route + "manifest")
    def state(vault: str, request: Request):
        with authorized(vault, device=bearer(request), scope="publish") as (db, row):
            return dict(
                sequence=row["snapshot"], last_batch=row["last_batch"], **manifest(db, vault)
            )

    @app.post(route + "sync")
    async def sync(vault: str, request: Request):
        device = bearer(request)
        raw = await request.body()

        try:
            return await to_thread(apply_batch, vault, device, raw)
        except ValidationError:
            return Response(status_code=422)

    app.mount("/", transport)
    return app


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)  # SDK validation and access traces may contain payloads.
    origin = endpoint(os.environ["MEMORA_BASE"])
    tls = {}
    if origin.scheme == "https":
        tls = dict(
            ssl_certfile=os.environ["MEMORA_TLS_CERT"], ssl_keyfile=os.environ["MEMORA_TLS_KEY"]
        )
        if not all(tls.values()):
            raise SystemExit("HTTPS requires a certificate and private key")
    uvicorn.run(
        create_app(),
        host="127.0.0.1",
        port=origin.port or (443 if tls else 8000),
        **tls,
        access_log=False,
        proxy_headers=False,
        timeout_keep_alive=5,
        ws="none",
    )
