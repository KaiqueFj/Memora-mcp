"""Opt-in loopback OAuth test. No existing database, credentials, or notes required."""

import asyncio
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import unescape
from ipaddress import ip_address
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
from cryptography import x509
from cryptography.hazmat.primitives import serialization as pem
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.hashes import SHA256
from mcp.client.auth.oauth2 import PKCEParameters
from psycopg import sql

from brain.replica import connect, migrate
from tests.remote_fixtures import CHECKPOINT, grant_runtime, headers, tools, uid

HOST = "127.0.0.1"
REDIRECT = "https://127.0.0.1:49152/callback"  # Capture Location, never follow the code.
READ = "notes:read"
MANAGE = "publisher:manage"


def certificates(root):
    now = datetime.now(timezone.utc)
    ca = rsa.generate_private_key(65537, 2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Temporary Memora CA")])
    cert = (
        x509.CertificateBuilder()
        .issuer_name(name)
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
    )
    authority = (
        cert.subject_name(name)
        .public_key(ca.public_key())
        .serial_number(x509.random_serial_number())
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca, SHA256())
    )
    (root / "ca.pem").write_bytes(authority.public_bytes(pem.Encoding.PEM))
    for folder in (root, root / "idp"):
        key = rsa.generate_private_key(65537, 2048)
        subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, folder.name)])
        leaf = (
            cert.subject_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ip_address(HOST))]), critical=False
            )
            .sign(ca, SHA256())
        )
        (folder / "server.pem").write_bytes(leaf.public_bytes(pem.Encoding.PEM))
        (folder / "server.key").write_bytes(
            key.private_bytes(pem.Encoding.PEM, pem.PrivateFormat.PKCS8, pem.NoEncryption())
        )


def realm(resource, users):
    def client(name, scope, target, lifetime=300):
        def mapper(kind, claim, **config):
            return dict(
                name=claim,
                protocol="openid-connect",
                protocolMapper="oidc-" + kind + "-mapper",
                config={
                    "access.token.claim": "true",
                    "claim.name": claim,
                    "jsonType.label": "String",
                    **config,
                },
            )

        return dict(
            clientId=name,
            protocol="openid-connect",
            publicClient=True,
            standardFlowEnabled=True,
            directAccessGrantsEnabled=False,
            redirectUris=[REDIRECT],
            optionalClientScopes=[scope],
            defaultClientScopes=[],
            attributes={
                "pkce.code.challenge.method": "S256",
                "access.token.header.type.rfc9068": "true",
                "access.token.lifespan": str(lifetime),
            },
            protocolMappers=[
                mapper("sub", "sub"),
                mapper("hardcoded-claim", "client_id", **{"claim.value": name}),
                mapper("usermodel-attribute", "vault_id", **{"user.attribute": "vault_id"}),
                mapper("audience", "aud", **{"included.custom.audience": target}),
            ],
        )

    return dict(
        realm="memora",
        enabled=True,
        registrationAllowed=False,
        clientScopes=[
            dict(name=s, protocol="openid-connect", attributes={"include.in.token.scope": "true"})
            for s in (READ, MANAGE)
        ],
        clients=[
            client("reader", READ, resource),
            client("manager", MANAGE, resource),
            client("short", READ, resource, 15),
            client("other", READ, resource + "-other"),
        ],
        users=[
            dict(
                id=sub,
                username=name,
                enabled=True,
                firstName=name,
                lastName="Test",
                email=f"{name}@example.invalid",
                emailVerified=True,
                attributes={"vault_id": [vault]},
                credentials=[dict(type="password", value=password, temporary=False)],
            )
            for name, (sub, vault, password) in users.items()
        ],
    )


def ports():
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(3)]
        for sock in sockets:
            sock.bind((HOST, 0))
        return [str(sock.getsockname()[1]) for sock in sockets]


class LocalOAuth(unittest.TestCase):
    def compose(self, *args):
        subprocess.run(
            [
                *self.docker,
                "compose",
                "-p",
                self.project,
                "-f",
                "compose.yaml",
                "-f",
                "compose.oauth.yaml",
                "--profile",
                "oauth",
                *args,
            ],
            check=True,
            timeout=240,
        )

    def ready(self, url):
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            if hasattr(self, "service") and self.service.poll() is not None:
                self.fail("Memora stopped before readiness")
            try:
                reply = self.http.get(url, timeout=2)
                if reply.status_code == 200:
                    return reply.json()
            except httpx.TransportError:
                pass
            time.sleep(0.5)
        self.fail("Loopback service unavailable")

    def setUp(self):
        self.start = time.monotonic()
        context = subprocess.check_output(["docker", "context", "show"], text=True).strip()
        endpoint = subprocess.check_output(
            ["docker", "context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}"],
            text=True,
        ).strip()
        if not endpoint.startswith(("unix://", "npipe://")):
            self.fail("Use a local Docker engine")
        self.docker = ["docker", "--context", context]
        self.project = "memora-oauth-" + secrets.token_hex(6)
        print("Disposable project", self.project, flush=True)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        (root / "idp").mkdir()
        certificates(root)
        self.users = {
            name: (uid(), uid(), secrets.token_urlsafe(32)) for name in ("amber", "indigo")
        }
        app, pg, kc = ports()
        self.base = "https://127.0.0.1:" + app
        self.resource = self.base + "/mcp"
        self.issuer = f"https://127.0.0.1:{kc}/realms/memora"
        (root / "idp/memora-realm.json").write_text(json.dumps(realm(self.resource, self.users)))
        password = secrets.token_hex(24)
        self.ca = ssl.create_default_context(cafile=str(root / "ca.pem"))
        self.http = httpx.Client(verify=self.ca, trust_env=False, timeout=15)
        self.addCleanup(self.http.close)
        env = patch.dict(
            os.environ,
            MEMORA_TEST_PASSWORD=password,
            MEMORA_TEST_PORT=pg,
            MEMORA_IDP_PORT=kc,
            MEMORA_REALM_DIR=str(root / "idp"),
            MEMORA_CA_FILE=str(root / "ca.pem"),
            MEMORA_DSN=f"postgresql://postgres:{password}@{HOST}:{pg}/memora_test",
            MEMORA_TLS_CERT=str(root / "server.pem"),
            MEMORA_TLS_KEY=str(root / "server.key"),
            MEMORA_BASE=self.base,
            MEMORA_ISSUER=self.issuer,
        )
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.compose, "down", "-v")
        self.compose("up", "-d", "--wait", "--wait-timeout", "90")
        migrate()
        runtime = secrets.token_hex(24)
        with connect() as db:
            db.execute(sql.SQL("CREATE ROLE reader LOGIN PASSWORD {}").format(sql.Literal(runtime)))
            grant_runtime(db, "reader")
            for sub, vault, _ in self.users.values():
                workspace = uid()
                db.execute(
                    "INSERT INTO workspaces VALUES (%s,%s,%s)", (workspace, self.issuer, sub)
                )
                db.execute(
                    "INSERT INTO vaults(vault_id,workspace_id) VALUES (%s,%s)", (vault, workspace)
                )
        self.discovery = self.issuer + "/.well-known/openid-configuration"
        self.oidc = self.ready(self.discovery)
        self.assertEqual(self.oidc["issuer"], self.issuer)
        self.assertTrue(self.oidc["authorization_response_iss_parameter_supported"])
        self.assertIn("S256", self.oidc["code_challenge_methods_supported"])
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri", "revocation_endpoint"):
            self.assertTrue(self.oidc[key].startswith(self.issuer + "/protocol/openid-connect/"))
        service = dict(
            os.environ,
            MEMORA_JWKS=self.oidc["jwks_uri"],
            MEMORA_DSN=f"postgresql://reader:{runtime}@{HOST}:{pg}/memora_test",
        )
        for key in ("MEMORA_TEST_PASSWORD", "MEMORA_REALM_DIR", "MEMORA_DEVICE"):
            service.pop(key, None)
        self.service = subprocess.Popen([sys.executable, "-m", "brain.remote"], env=service)
        self.addCleanup(self.service.wait, timeout=15)
        self.addCleanup(self.service.terminate)
        url = self.base + "/.well-known/oauth-protected-resource/mcp"
        metadata = self.ready(url)
        missing = self.http.post(self.resource)
        self.assertEqual(missing.status_code, 401)
        self.assertIn(url, missing.headers["www-authenticate"])
        self.assertEqual(metadata["resource"], self.resource)
        self.assertEqual(metadata["authorization_servers"], [self.issuer])
        self.assertIn(READ, metadata["scopes_supported"])
        print(f"Discovery ready {time.monotonic() - self.start:.2f}s", flush=True)

    def login(self, user, client="reader", *, bad_pkce=False, bad_target=False):
        sub, vault, password = self.users[user]
        target = self.resource + ("-other" if client == "other" else "")
        scope = MANAGE if client == "manager" else READ
        state, pkce = secrets.token_urlsafe(24), PKCEParameters.generate()
        common = dict(client_id=client, redirect_uri=REDIRECT, resource=target)
        self.http.cookies.clear()
        form = self.http.get(
            self.oidc["authorization_endpoint"],
            params=dict(
                common,
                response_type="code",
                scope=scope,
                state=state,
                code_challenge=pkce.code_challenge,
                code_challenge_method="S256",
            ),
        )
        action = re.search(r'<form[^>]* action="([^"]+)"', form.text)
        self.assertIsNotNone(action, f"Keycloak login form missing ({form.status_code})")
        url = unescape(action[1])
        self.assertTrue(url.startswith(self.issuer + "/login-actions/"))
        reply = self.http.post(url, data=dict(username=user, password=password))
        self.assertIn(reply.status_code, (302, 303))
        location = urlsplit(reply.headers["location"])
        self.assertTrue(location._replace(query="").geturl() == REDIRECT)
        values = parse_qs(location.query)
        self.assertTrue(values.get("state") == [state] and values.get("iss") == [self.issuer])
        self.assertTrue(len(values.get("code", [])) == 1)
        if bad_target:
            common["resource"] += "-unknown"
        exchange = self.http.post(
            self.oidc["token_endpoint"],
            data=dict(
                common,
                grant_type="authorization_code",
                code=values["code"][0],
                code_verifier=secrets.token_urlsafe(48) if bad_pkce else pkce.code_verifier,
            ),
        )
        if bad_pkce or bad_target:
            self.assertEqual(exchange.status_code, 400)
            self.assertEqual(
                exchange.json()["error"], "invalid_target" if bad_target else "invalid_grant"
            )
            return
        self.assertEqual(exchange.status_code, 200, exchange.json().get("error"))
        tokens = exchange.json()
        token = tokens["access_token"]
        header = jwt.get_unverified_header(token)
        self.assertEqual(header["typ"], "at+jwt")
        keys = jwt.PyJWKSet.from_dict(self.http.get(self.oidc["jwks_uri"]).json())
        claims = jwt.decode(
            token,
            keys[header["kid"]].key,
            algorithms=["RS256"],
            issuer=self.issuer,
            audience=target,
            options={"strict_aud": True, "require": ["exp", "iat", "jti"]},
        )
        self.assertEqual(
            (claims["sub"], claims["vault_id"], claims["client_id"]), (sub, vault, client)
        )
        self.assertEqual(claims["scope"].split(), [scope])
        return token, claims, tokens["refresh_token"]

    def publish(self, user, device, marker):
        folder = self.root / user
        path = folder / "vault" / CHECKPOINT
        path.parent.mkdir(parents=True, exist_ok=True)
        body = (
            "---\nschema: memora-checkpoint/v1\ntype: checkpoint\nproject: Demo\n"
            f"status: current\ntimestamp: 2026-01-01T00:00:00Z\n---\n# Decision\nshared {marker}\n"
        )
        if marker:
            path.write_bytes(body.encode())
        allow = folder / "allow.json"
        allow.write_text(json.dumps([CHECKPOINT] if marker else []))
        env = dict(os.environ, MEMORA_VAULT=self.users[user][1], MEMORA_DEVICE=device)
        for key in ("MEMORA_DSN", "MEMORA_TLS_KEY", "MEMORA_TEST_PASSWORD", "MEMORA_REALM_DIR"):
            env.pop(key, None)
        result = subprocess.run(
            [sys.executable, "-m", "brain.publisher", folder / "vault", allow, folder / "state"],
            env=env,
            timeout=40,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, "Publisher did not acknowledge")
        return sha256(body.encode()).hexdigest()

    def call(self, token, *calls):
        return asyncio.run(tools(self.base, token, calls, verify=self.ca))

    def test_flow(self):
        with httpx.Client(trust_env=False) as untrusted:
            for url in (self.resource, self.discovery):
                with self.assertRaisesRegex(httpx.ConnectError, "CERTIFICATE_VERIFY_FAILED"):
                    untrusted.get(url)
        self.login("amber", bad_pkce=True)
        self.login("amber", bad_target=True)
        wrong, _, _ = self.login("amber", "other")
        self.assertEqual(self.http.post(self.resource, headers=headers(wrong)).status_code, 401)
        short, claims, _ = self.login("amber", "short")
        self.assertEqual(claims["exp"] - claims["iat"], 15)
        self.assertEqual(self.call(short, ("list_notes", {}))[0]["paths"], [])
        readers, managers, devices, versions = {}, {}, {}, {}
        routes = {u: f"{self.resource}/vaults/{v}/" for u, (_, v, _) in self.users.items()}
        for user in self.users:
            readers[user], _, _ = self.login(user)
            managers[user], _, _ = self.login(user, "manager")
            enroll = routes[user] + "publisher"
            self.assertEqual(
                self.http.post(enroll, headers=headers(readers[user])).status_code, 403
            )
            self.assertEqual(
                self.http.post(self.resource, headers=headers(managers[user])).status_code, 403
            )
            devices[user] = self.http.post(enroll, headers=headers(managers[user])).json()["device"]
            versions[user] = self.publish(user, devices[user], user)

        time.sleep(max(0, claims["exp"] + 0.1 - time.time()))
        self.assertEqual(self.http.post(self.resource, headers=headers(short)).status_code, 401)
        with connect() as db:
            db.execute("UPDATE vaults SET synced=synced-interval '6 minutes'")
        for user, foreign in (("amber", "indigo"), ("indigo", "amber")):
            for route, method, token in (
                ("manifest", "GET", devices[user]),
                ("publisher", "DELETE", managers[user]),
            ):
                response = self.http.request(
                    method, routes[foreign] + route, headers=headers(token)
                )
                self.assertEqual(response.status_code, 403)
            start = time.monotonic()
            listing, hidden, note, context = self.call(
                readers[user],
                ("list_notes", {}),
                ("search_notes", {"query": foreign}),
                ("read_note", {"path": CHECKPOINT}),
                ("get_project_context", {"project": "Demo", "query": user}),
            )
            self.assertEqual(listing["paths"], [CHECKPOINT])
            self.assertEqual(hidden["results"], [])
            self.assertNotIn(foreign, str((listing, note, context)))
            self.assertIn(user, note["text"])
            hit = context["results"][0]
            self.assertEqual(
                (hit["vault_id"], hit["path"], hit["start_line"], hit["end_line"]),
                (self.users[user][1], CHECKPOINT, 8, 9),
            )
            self.assertEqual((hit["version"], note["version"]), (versions[user], versions[user]))
            self.assertTrue(context["last_sync_utc"])
            self.assertEqual((context["snapshot_version"], context["freshness"]), (1, "stale"))
            print(
                f"Publisher exited, MCP {time.monotonic() - start:.3f}s, snapshot 1, {CHECKPOINT}:8-9 stale",
                flush=True,
            )

        self.publish("amber", devices["amber"], "coral")
        search = ("search_notes", {"query": "coral"})
        read = ("read_note", {"path": CHECKPOINT})
        (result,) = self.call(readers["amber"], search)
        self.assertEqual(
            (result["snapshot_version"], result["freshness"], result["results"][0]["revision"]),
            (2, "recent", 2),
        )
        self.publish("amber", devices["amber"], "")
        result, note = self.call(readers["amber"], search, read)
        self.assertEqual((result["snapshot_version"], result["results"], note), (3, [], None))
        route = routes["indigo"]
        self.assertEqual(
            self.http.delete(route + "publisher", headers=headers(managers["indigo"])).status_code,
            204,
        )
        self.assertEqual(
            self.http.get(route + "manifest", headers=headers(devices["indigo"])).status_code, 403
        )
        self.assertEqual(self.call(readers["indigo"], read), [None])

        token, claims, refresh = self.login("amber")
        self.assertEqual(self.call(token, ("list_notes", {}))[0]["paths"], [])
        revoked = self.http.post(
            self.oidc["revocation_endpoint"],
            data=dict(client_id="reader", token_type_hint="refresh_token", token=refresh),
        )
        self.assertEqual(revoked.status_code, 200)
        retry = self.http.post(
            self.oidc["token_endpoint"],
            data=dict(
                grant_type="refresh_token",
                client_id="reader",
                refresh_token=refresh,
                resource=self.resource,
            ),
        )
        self.assertEqual(retry.json().get("error"), "invalid_grant")
        with connect() as db:
            db.execute("INSERT INTO revoked_tokens VALUES (%s,%s)", (self.issuer, claims["jti"]))
        self.assertEqual(self.http.post(self.resource, headers=headers(token)).status_code, 401)

        # Restart only the in-memory issuer. Leave the MCP verifier and its cached key set alive.
        self.compose("restart", "keycloak")
        self.ready(self.discovery)
        rotated, _, _ = self.login("amber")
        self.assertNotEqual(
            jwt.get_unverified_header(token)["kid"], jwt.get_unverified_header(rotated)["kid"]
        )
        self.assertEqual(self.call(rotated, ("list_notes", {}))[0]["snapshot_version"], 3)
        with connect() as db:
            db.execute(
                "UPDATE workspaces SET subject=%s WHERE subject=%s",
                (self.users["indigo"][0], self.users["amber"][0]),
            )
        self.assertEqual(self.http.post(self.resource, headers=headers(rotated)).status_code, 401)
