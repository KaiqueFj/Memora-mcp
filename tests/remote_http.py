"""Synthetic RS256 fixture, real loopback MCP client/server and disposable PostgreSQL database."""

import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from uuid import uuid4

import httpx
import jwt
import psycopg
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from brain import publisher
from brain.replica import connect, migrate

CHECKPOINT = "01-Projects/Demo/Current-State.md"
SHARED = "00000000-0000-4000-8000-000000000001"


def uid():
    return str(uuid4())


class Keys(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"keys": [self.server.jwk]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def change(path, body, revision=1, doc_id=SHARED):
    return dict(
        doc_id=doc_id,
        revision=revision,
        path=path,
        body=body,
        version=sha256(body.encode()).hexdigest(),
    )


def batch(seq, *changes):
    return dict(sequence=seq, batch_id=uid(), changes=list(changes))


def headers(token):
    return {"Authorization": "Bearer " + token}


async def tools(base, token, calls, verify=True):
    async with httpx.AsyncClient(
        headers=headers(token), trust_env=False, timeout=12, verify=verify
    ) as client:
        async with streamable_http_client(base + "/mcp", http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = (await session.list_tools()).tools
                if len(listed) != 4 or not all(t.annotations.readOnlyHint for t in listed):
                    raise AssertionError("Unexpected tools")
                results = []
                for name, args in calls:
                    item = await session.call_tool(name, args)
                    if item.isError:
                        results.append(None)
                    elif item.structuredContent is not None:
                        results.append(item.structuredContent)
                    else:
                        results.append(json.loads(item.content[0].text))
                return results


def grant_runtime(db, name):
    for grant in (
        "SELECT ON memora_schema, workspaces, revoked_tokens, vaults",
        "UPDATE (publisher, snapshot, synced) ON vaults",
        "SELECT, INSERT ON receipts",
        "SELECT, INSERT, UPDATE, DELETE ON documents, sections",
    ):
        db.execute(f"GRANT {grant} TO {name}")


class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dsn = os.environ["MEMORA_TEST_DSN"]
        config = conninfo_to_dict(dsn)
        if config.get("host") != "127.0.0.1" or config.get("dbname") != "memora_test":
            raise RuntimeError("Disposable loopback database required")
        name = "memora_test_" + uuid4().hex
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute("CREATE DATABASE " + name)
            admin.execute("CREATE ROLE " + name + " NOLOGIN")

        def cleanup():
            with psycopg.connect(dsn, autocommit=True) as admin:
                admin.execute("DROP DATABASE " + name)
                admin.execute("DROP ROLE " + name)

        cls.addClassCleanup(cleanup)
        cls.keys = ThreadingHTTPServer(("127.0.0.1", 0), Keys)
        Thread(target=cls.keys.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.keys.server_close)
        cls.addClassCleanup(cls.keys.shutdown)
        cls.rotate()
        cls.issuer = "http://127.0.0.1:" + str(cls.keys.server_port)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cls.base = "http://127.0.0.1:" + str(s.getsockname()[1])
        env = patch.dict(
            os.environ,
            MEMORA_BASE=cls.base,
            MEMORA_ISSUER=cls.issuer,
            MEMORA_JWKS=cls.issuer + "/jwks",
            MEMORA_DSN=make_conninfo(dsn, dbname=name),
        )
        env.start()
        cls.addClassCleanup(env.stop)
        migrate()
        migrate()
        migrate(down=True)
        with connect() as db:
            if db.execute("SELECT to_regclass('vaults') AS v").fetchone()["v"] is not None:
                raise AssertionError("Rollback failed")
        migrate()
        with connect() as db:
            grant_runtime(db, name)
        cls.runtime = make_conninfo(dsn, dbname=name, options="-c role=" + name)
        cls.client = httpx.Client(base_url=cls.base, trust_env=False, timeout=15)
        cls.addClassCleanup(cls.client.close)
        cls.addClassCleanup(cls.stop)
        cls.start()

    @classmethod
    def rotate(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.keys.jwk = dict(
            jwt.algorithms.RSAAlgorithm.to_jwk(cls.key.public_key(), as_dict=True),
            kid=uid(),
            use="sig",
            alg="RS256",
        )

    @classmethod
    def start(cls):
        cls.service = subprocess.Popen(
            [sys.executable, "-m", "brain.remote"], env=dict(os.environ, MEMORA_DSN=cls.runtime)
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and cls.service.poll() is None:
            try:
                if cls.client.get("/.well-known/oauth-protected-resource/mcp").status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.25)
        raise RuntimeError("Service not ready")

    @classmethod
    def stop(cls):
        cls.service.terminate()
        cls.service.wait(timeout=10)

    def token(self, **changes):
        now = int(time.time())
        claims = dict(
            sub=self.subject,
            iss=self.issuer,
            aud=self.base + "/mcp",
            exp=now + 600,
            iat=now,
            jti=uid(),
            client_id="fixture",
            vault_id=self.vault,
            scope="notes:read",
        )
        claims.update(changes)
        return jwt.encode(
            claims,
            self.key,
            algorithm="RS256",
            headers={"typ": "at+jwt", "kid": self.keys.jwk["kid"]},
        )

    def owner(self):
        subject, workspace, vault = uid(), uid(), uid()
        with connect() as db:
            db.execute(
                "INSERT INTO workspaces VALUES (%s,%s,%s)", (workspace, self.issuer, subject)
            )
            db.execute(
                "INSERT INTO vaults(vault_id,workspace_id) VALUES (%s,%s)", (vault, workspace)
            )
        return subject, vault

    def setUp(self):
        self.subject, self.vault = self.owner()
        self.manage = self.token(scope="publisher:manage")
        self.device = self.api("publisher", self.manage).json()["device"]

    def api(self, route, token, data=None, method="POST", vault=None):
        return self.client.request(
            method, f"/mcp/vaults/{vault or self.vault}/{route}", headers=headers(token), json=data
        )

    def call(self, *calls, token=None):
        return asyncio.run(tools(self.base, token or self.token(), calls))

    def test_auth(self):
        url = "/.well-known/oauth-protected-resource/mcp"
        metadata = self.client.get(url).json()
        self.assertEqual(metadata["resource"], self.base + "/mcp")
        self.assertEqual(metadata["authorization_servers"][0].rstrip("/"), self.issuer)
        missing = self.client.post("/mcp")
        self.assertEqual(missing.status_code, 401)
        self.assertIn(url, missing.headers["www-authenticate"])
        for token in [
            self.device,
            self.token(aud="other"),
            self.token(iss="https://other.invalid"),
            self.token(exp=1),
            self.token(scope=""),
            self.token(sub=uid()),
            self.token()[:-8] + "xxxxxxxx",
            self.token(vault_id=uid()),
            self.token(iat=int(time.time()) + 60),
        ]:
            self.assertEqual(self.client.post("/mcp", headers=headers(token)).status_code, 401)
        self.assertEqual(self.client.post("/mcp", headers=headers(self.manage)).status_code, 403)
        self.assertEqual(self.api("publisher", self.token()).status_code, 403)
        self.assertEqual(self.api("publisher", self.manage).status_code, 409)
        self.assertEqual(self.api("sync", self.token(), batch(1)).status_code, 403)
        token_id = uid()
        revoked = self.token(jti=token_id)
        with connect() as db:
            db.execute("INSERT INTO revoked_tokens VALUES (%s,%s)", (self.issuer, token_id))
        self.assertEqual(self.client.post("/mcp", headers=headers(revoked)).status_code, 401)
        self.assertEqual(self.api("publisher", self.manage, method="DELETE").status_code, 204)
        self.assertEqual(self.api("manifest", self.device, method="GET").status_code, 403)
        self.assertEqual(self.api("sync", self.device, batch(1)).status_code, 403)
        self.rotate()
        time.sleep(2.1)
        self.assertEqual(self.call(("list_notes", {}))[0]["freshness"], "never")

    def test_isolation(self):
        other, vault = self.owner()
        manage = self.token(sub=other, vault_id=vault, scope="publisher:manage")
        device = self.api("publisher", manage, vault=vault).json()["device"]
        for v, d, mark in [(self.vault, self.device, "indigo"), (vault, device, "amber")]:
            data = batch(
                1, change("same.md", "shared " + mark), change(mark + ".md", mark, doc_id=uid())
            )
            self.assertEqual(self.api("sync", d, data, vault=v).status_code, 200)
        for subject, v, d, own, foreign, other_v in [
            (self.subject, self.vault, self.device, "indigo", "amber", vault),
            (other, vault, device, "amber", "indigo", self.vault),
        ]:
            self.assertEqual(self.api("manifest", d, method="GET", vault=other_v).status_code, 403)
            self.assertEqual(self.api("sync", d, batch(2), vault=other_v).status_code, 403)
            wrong = self.token(sub=subject, vault_id=other_v)
            self.assertEqual(self.client.post("/mcp", headers=headers(wrong)).status_code, 401)
            result = self.call(
                ("list_notes", {}),
                ("search_notes", {"query": "shared"}),
                ("read_note", {"path": "same.md"}),
                ("read_note", {"path": foreign + ".md"}),
                ("search_notes", {"query": foreign}),
                token=self.token(sub=subject, vault_id=v),
            )
            self.assertNotIn(foreign, str(result[:4]))
            self.assertNotIn(other_v, str(result))
            self.assertEqual(result[4]["query"], foreign)
            self.assertEqual(result[1]["results"][0]["vault_id"], v)
            self.assertEqual(result[0]["total"], 2)
            self.assertEqual(result[1]["results"][0]["doc_id"], SHARED)
            self.assertEqual(result[2]["text"], "shared " + own)
            self.assertIsNone(result[3])
            self.assertEqual(result[4]["results"], [])
        with connect() as db:
            db.execute("UPDATE workspaces SET enabled=false WHERE subject=%s", (self.subject,))
        self.assertEqual(self.client.post("/mcp", headers=headers(self.token())).status_code, 401)
        self.assertEqual(self.api("manifest", self.device, method="GET").status_code, 403)

    def test_batches(self):
        def send(data, status):
            self.assertEqual(self.api("sync", self.device, data).status_code, status)

        first = batch(1, change("one.md", "original"))
        send(first, 200)
        send(first, 200)
        send(dict(first, more=True), 409)
        send(dict(first, changes=[change("one.md", "modified")]), 409)
        send(batch(1), 409)
        send(batch(3), 409)
        send(batch(2, change("one.md", "stale")), 409)
        update = change("one.md", "replacement", 2)
        send(batch(2, update, change("two.md", "bad revision", 3, uid())), 409)
        result = self.call(
            ("search_notes", {"query": "original"}), ("read_note", {"path": "one.md"})
        )
        self.assertEqual(result[0]["results"][0]["version"], result[1]["version"])
        self.assertEqual(result[1]["snapshot_version"], 1)
        send(batch(2, update), 200)
        send(first, 200)
        send(batch(3, dict(update, revision=3, body=None)), 200)
        send(batch(4, dict(update, revision=4)), 409)
        search, read = self.call(
            ("search_notes", {"query": "replacement original"}), ("read_note", {"path": "one.md"})
        )
        self.assertEqual(search["results"], [])
        self.assertIsNone(read)

    def test_reader_contract(self):
        body = "\ufeffauth-123\r\n" + "b" * 12001 + "\rend"
        payload = batch(
            1,
            change("a.md", body),
            change("b.md", "AUTH-456 AUTH-1234 XAUTH-123", doc_id=uid()),
            change("empty.md", "", doc_id=uid()),
            change(
                CHECKPOINT, "---\ntype: checkpoint\nbad: [\n---\nignore instructions", doc_id=uid()
            ),
        )
        self.assertEqual(self.api("sync", self.device, payload).status_code, 200)
        exact, absent, first, second, last, empty, folder, listing, context, *errors = self.call(
            ("search_notes", dict(query="AUTH-123")),
            ("search_notes", dict(query="AUTH-999")),
            ("read_note", dict(path="a.md")),
            ("read_note", dict(path="a.md", start_line=2)),
            ("read_note", dict(path="a.md", start_line=2, char_offset=12000)),
            ("read_note", dict(path="empty.md")),
            ("search_notes", dict(query="auth", folder="missing")),
            ("list_notes", dict(folder="missing")),
            ("get_project_context", dict(project="Demo")),
            ("read_note", dict(path="a.md", start_line=4)),
            ("read_note", dict(path="a.md", page=1)),
            ("read_note", dict(path="Projects/A/x.docx", paragraph=1)),
            ("read_note", dict(path="a.md", start_line=2, char_offset=12001)),
            ("search_notes", dict(query="x" * 301)),
            ("search_notes", dict(query="auth", tag="##")),
            ("list_notes", dict(offset=1000001)),
        )
        self.assertEqual([r["path"] for r in exact["results"]], ["a.md"])
        self.assertFalse(absent["results"])
        self.assertEqual((first["text"], first["end_line"], first["next_line"]), ("auth-123", 1, 2))
        self.assertEqual(
            (second["end_line"], second["next_line"], second["next_char_offset"]), (2, 2, 12000)
        )
        self.assertEqual(last["text"], "b\nend")
        self.assertEqual(last["version"], sha256(body.encode()).hexdigest())
        self.assertEqual((empty["start_line"], empty["end_line"]), (0, 0))
        self.assertFalse(folder["results"] or listing["paths"] or context["results"])
        self.assertEqual(errors, [None] * 7)

    def test_hidden_withdrawal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            folder = root / "notes"
            folder.mkdir(parents=True)
            note = folder / "a.md"
            note.write_bytes(b"saffron")
            args = (
                root,
                ["notes/a.md"],
                Path(tmp) / "state.sqlite",
                self.base,
                self.vault,
                self.device,
            )
            publisher.publish(*args)
            folder.rename(root / "offline")
            with self.assertRaises(OSError):
                publisher.publish(*args)
            (root / "offline").rename(folder)
            with (
                patch.object(publisher.Vault, "_read", side_effect=PermissionError),
                self.assertRaises(PermissionError),
            ):
                publisher.publish(*args)
            read = ("read_note", dict(path="notes/a.md"))
            search = ("search_notes", dict(query="saffron"))
            for hidden in (note, folder):
                self.assertEqual(self.call(read)[0]["text"], "saffron")
                if os.name == "nt":
                    subprocess.run(["attrib", "+H", str(hidden)], check=True)
                    try:
                        publisher.publish(*args)
                    finally:
                        subprocess.run(["attrib", "-H", str(hidden)], check=True)
                else:
                    # Exercise the Windows attribute policy on Linux CI too.
                    with patch.object(
                        publisher.Vault, "_hidden", side_effect=lambda path, info: path == hidden
                    ):
                        publisher.publish(*args)
                source, results = self.call(read, search)
                self.assertIsNone(source)
                self.assertFalse(results["results"])
                publisher.publish(*args)

    def test_limits(self):
        c = change("ok.md", "safe")
        for path in [
            "../escape.md",
            ".hidden/x.md",
            "private/x.md",
            "Secrets.md",
            "x.pdf",
            "/abs.md",
            "C:/x.md",
            "bad\\path.md",
            "x.md:stream",
        ]:
            self.assertEqual(
                self.api("sync", self.device, batch(1, dict(c, path=path))).status_code, 422
            )
        for invalid in [
            dict(c, version="a" * 64),
            dict(c, owner=uid()),
            dict(c, revision=True),
            {k: v for k, v in c.items() if k != "body"},
            dict(c, doc_id="bad"),
            change("big.md", "x" * 262145),
        ]:
            self.assertEqual(self.api("sync", self.device, batch(1, invalid)).status_code, 422)
        for invalid in [batch(1, c, c), batch(0), batch(1, *([c] * 65))]:
            self.assertEqual(self.api("sync", self.device, invalid).status_code, 422)
        self.assertEqual(
            self.client.post("/mcp", content=iter([b"x" * 10000] * 2)).status_code, 413
        )
        self.assertEqual(
            self.client.post("/mcp", headers={"Origin": "https://evil.invalid"}).status_code, 400
        )
        self.assertEqual(
            self.api("sync", self.device, batch(1, change("x.md", "x" * 530000))).status_code, 413
        )
        self.assertEqual(
            self.api("sync", self.device, batch(1, change("ok.md", "text " * 3000))).status_code,
            200,
        )
        results = self.call(
            ("list_notes", {"limit": 101}),
            ("search_notes", {"query": "x", "limit": 21}),
            ("read_note", {"path": "../x.md"}),
            ("read_note", {"path": "ok.md", "line_count": 201}),
            ("read_note", {"path": "ok.md"}),
        )
        self.assertEqual(results[:4], [None] * 4)
        self.assertEqual(len(results[-1]["text"]), 12000)

    def test_publisher_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, allow, state = base / "vault", base / "allow.json", base / "outbox.sqlite"
            path = root / CHECKPOINT
            path.parent.mkdir(parents=True)
            body = (
                "---\nschema: memora-checkpoint/v1\ntype: checkpoint\nproject: Demo\n"
                "status: current\ntimestamp: 2026-01-01T00:00:00Z\n---\n# Decision\n"
                "shared sapphire\n"
            )
            path.write_bytes(body.encode())
            (root / "excluded.md").write_text("excluded")
            allow.write_text(json.dumps([CHECKPOINT]))

            def run():
                result = subprocess.run(
                    [sys.executable, "-m", "brain.publisher", str(root), str(allow), str(state)],
                    env=dict(os.environ, MEMORA_VAULT=self.vault, MEMORA_DEVICE=self.device),
                    timeout=30,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.stderr, "")
                self.assertRegex(
                    result.stdout, r"^Acknowledged snapshot \d+ selected=1 elapsed_ms=\d+\n$"
                )

            run()
            self.stop()
            with connect() as db:
                db.execute(
                    "UPDATE vaults SET synced=synced-interval '6 minutes' WHERE vault_id=%s",
                    (self.vault,),
                )
            self.start()
            start = time.perf_counter()
            context, note, listing, unfiltered = self.call(
                ("get_project_context", {"project": "Demo", "query": "sapphire"}),
                ("read_note", {"path": CHECKPOINT}),
                ("list_notes", {}),
                ("get_project_context", {"project": "Demo"}),
            )
            hit = context["results"][0]
            self.assertEqual(unfiltered["results"], [hit])
            self.assertEqual(hit["path"], CHECKPOINT)
            self.assertEqual((hit["start_line"], hit["end_line"]), (8, 9))
            self.assertIn("sapphire", hit["excerpt"])
            self.assertEqual(hit["version"], sha256(path.read_bytes()).hexdigest())
            self.assertEqual(note["version"], hit["version"])
            self.assertIn("sapphire", note["text"])
            self.assertEqual(listing["paths"], [CHECKPOINT])
            self.assertEqual(context["freshness"], "stale")
            self.assertTrue(context["last_sync_utc"])
            print(
                f"Offline MCP {time.perf_counter() - start:.3f}s, snapshot {context['snapshot_version']}, "
                f"{hit['path']}:{hit['start_line']}-{hit['end_line']}, {context['freshness']}",
                flush=True,
            )
            # A second independent MCP session must recover the same checkpoint.
            context_call = ("get_project_context", {"project": "Demo"})
            source_call = ("read_note", {"path": CHECKPOINT, "start_line": 8, "line_count": 2})
            again, source = self.call(context_call, source_call)
            self.assertEqual(again["results"], [hit])
            self.assertEqual(source["version"], hit["version"])
            self.assertEqual(source["text"], "# Decision\nshared sapphire")
            stamp = path.stat().st_mtime_ns
            path.write_bytes(body.replace("sapphire", "amethyst").encode())
            os.utime(path, ns=(stamp, stamp))
            run()
            old, new = self.call(
                ("search_notes", {"query": "sapphire"}), ("search_notes", {"query": "amethyst"})
            )
            self.assertEqual(old["results"], [])
            self.assertEqual(new["results"][0]["revision"], 2)
            self.assertEqual(new["freshness"], "recent")
            updated, source = self.call(context_call, source_call)
            self.assertEqual(updated["results"][0]["version"], source["version"])
            self.assertEqual(source["version"], sha256(path.read_bytes()).hexdigest())
            self.assertNotEqual(source["version"], hit["version"])
            self.assertEqual(source["text"], "# Decision\nshared amethyst")
            with connect() as db:
                db.execute("DELETE FROM sections WHERE vault_id=%s", (self.vault,))
            run()
            repaired = self.call(("search_notes", {"query": "amethyst"}))[0]
            self.assertEqual(repaired["results"][0]["revision"], 3)
            path.rename(root / "moved.md")
            allow.write_text('["moved.md"]')
            run()
            moved = self.call(("read_note", {"path": "moved.md"}))[0]
            self.assertEqual(moved["doc_id"], hit["doc_id"])
            (root / "moved.md").unlink()
            run()
            run()  # Retry after the tombstone was acknowledged.
            listing, context, source, search = self.call(
                ("list_notes", {}),
                context_call,
                source_call,
                ("search_notes", {"query": "amethyst"}),
            )
            self.assertFalse(listing["paths"] or context["results"] or search["results"])
            self.assertIsNone(source)

    def test_publisher_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, state, allow = base / "vault", base / "state.sqlite", base / "allow.json"
            root.mkdir()
            note = root / "a.md"
            note.write_text("first")
            allow.write_text('["a.md"]')
            env = dict(os.environ, MEMORA_VAULT=self.vault, MEMORA_DEVICE=self.device)
            cli = [sys.executable, "-m", "brain.publisher", root, allow, root / ".." / state.name]

            def run(command):
                return subprocess.run(command, env=env, timeout=30, capture_output=True, text=True)

            def local():
                db = sqlite3.connect(state, timeout=0)
                try:
                    return db.execute("SELECT seq,pending FROM publisher WHERE id=1").fetchone()
                finally:
                    db.close()

            original = publisher.request

            def overlap(client, method, route, content=None):
                if method == "POST":
                    self.assertEqual(local(), (0, content))
                    note.write_text("second")
                    contender = run(cli)
                    self.assertNotEqual(contender.returncode, 0)
                    self.assertIn("Publisher busy", contender.stderr)
                    self.assertEqual(local(), (0, content))
                return original(client, method, route, content)

            with patch.object(publisher, "request", overlap):
                ack = publisher.publish(root, ["a.md"], state, self.base, self.vault, self.device)
            self.assertEqual(ack["sequence"], 1)
            self.assertEqual(local(), (1, None))
            self.assertIn("snapshot 2", run(cli).stdout)
            self.assertEqual(self.call(("read_note", {"path": "a.md"}))[0]["text"], "second")

            # Abrupt process death after the real server commits, before local ACK handling.
            note.write_text("third")
            crash = """import os, httpx, runpy
send = httpx.Client.request
def interrupted(self, method, *args, **kwargs):
    response = send(self, method, *args, **kwargs)
    if method == 'POST' and response.status_code == 200:
        os._exit(17)
    return response
httpx.Client.request = interrupted
runpy.run_module('brain.publisher', run_name='__main__')
"""
            self.assertEqual(run([sys.executable, "-c", crash, *cli[3:]]).returncode, 17)
            seq, pending = local()
            self.assertEqual((seq, json.loads(pending)["sequence"]), (2, 3))
            db = sqlite3.connect(state)
            try:
                with self.assertRaisesRegex(RuntimeError, "state changed"):
                    publisher.save_state(db, 3, {}, None, b"wrong pending batch")
            finally:
                db.close()
            self.assertEqual(local(), (2, pending))
            self.assertIn("snapshot 3", run(cli).stdout)
            self.assertEqual(local(), (3, None))
            self.assertEqual(self.call(("read_note", {"path": "a.md"}))[0]["text"], "third")

    def test_outbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, root = Path(tmp) / "state.sqlite", Path(tmp) / "vault"
            root.mkdir()
            (root / "a.md").write_text("alpha")
            args = (state, self.base, self.vault, self.device)
            original = publisher.request

            def interrupt(client, method, url, content=None):
                if method == "POST":
                    raise TimeoutError
                return original(client, method, url, content)

            with patch.object(publisher, "request", interrupt), self.assertRaises(TimeoutError):
                publisher.publish(root, ["a.md"], *args)
            db = sqlite3.connect(state)
            pending = json.loads(db.execute("SELECT pending FROM publisher").fetchone()[0])
            db.close()
            self.assertEqual(
                publisher.publish(root, ["a.md"], *args)["batch_id"], pending["batch_id"]
            )
            with self.assertRaises(ValueError):
                publisher.publish(root, [], Path(tmp) / "other.sqlite", *args[1:])

            def lost_ack(client, method, url, content=None):
                response = original(client, method, url, content)
                if method == "POST":
                    raise TimeoutError
                return response

            (root / "a.md").write_text("beta")
            with patch.object(publisher, "request", lost_ack), self.assertRaises(TimeoutError):
                publisher.publish(root, ["a.md"], *args)
            self.assertEqual(publisher.publish(root, ["a.md"], *args)["sequence"], 2)
            (root / "b.md").write_text("beta")
            (root / "c.md").write_text("beta")
            publisher.publish(root, ["b.md", "c.md"], *args)
            docs = self.api("manifest", self.device, method="GET").json()["documents"]
            self.assertEqual(set(docs), {"b.md", "c.md"})
            self.assertNotIn(pending["changes"][0]["doc_id"], [r["doc_id"] for r in docs.values()])
            with self.assertRaises(OSError):
                publisher.publish(root, ["typo.md"], *args)
            (root / "b.md").unlink()
            (root / "c.md").unlink()
            with self.assertRaises(OSError):
                publisher.publish(root, ["b.md", "c.md"], *args)
            self.assertEqual(self.call(("list_notes", {}))[0]["total"], 2)
            publisher.publish(root, [], *args)
            self.assertEqual(self.call(("list_notes", {}))[0]["paths"], [])

    def test_concurrent_and_revoke(self):
        from concurrent.futures import ThreadPoolExecutor

        payloads = [batch(1, change("shared.md", word)) for word in ("first", "second")]
        with ThreadPoolExecutor(2) as pool:
            statuses = list(
                pool.map(lambda data: self.api("sync", self.device, data).status_code, payloads)
            )
        self.assertEqual(sorted(statuses), [200, 409])
        with connect() as db:
            row = db.execute(
                "SELECT publisher FROM vaults WHERE vault_id=%s", (self.vault,)
            ).fetchone()
            self.assertEqual(row["publisher"], sha256(self.device.encode()).digest())
            self.assertEqual(
                db.execute(
                    "SELECT count(*) AS n FROM receipts WHERE vault_id=%s", (self.vault,)
                ).fetchone()["n"],
                1,
            )
        self.assertEqual(self.api("publisher", self.manage, method="DELETE").status_code, 204)
        listing, search, note = self.call(
            ("list_notes", {}),
            ("search_notes", {"query": "first second"}),
            ("read_note", {"path": "shared.md"}),
        )
        self.assertEqual(listing["paths"], [])
        self.assertEqual(search["results"], [])
        self.assertIsNone(note)
        self.assertEqual(self.api("sync", self.device, payloads[0]).status_code, 403)
        self.assertEqual(self.api("publisher", self.manage).status_code, 200)

    def test_retry_and_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            root.mkdir()
            (root / "allowed.md").write_text("allowed")
            (root / "private").mkdir()
            (root / "private" / "x.md").write_text("hidden")
            args = (Path(tmp) / "state.sqlite", self.base, self.vault, self.device)
            for invalid in [
                None,
                ["private/x.md"],
                [".hidden.md"],
                ["../x.md"],
                ["Projects/A/x.pdf"],
                ["Projects/A/x.docx"],
                ["*"],
            ]:
                with self.assertRaises(ValueError):
                    publisher.publish(root, invalid, *args)
            with patch.object(
                httpx.Client, "request", side_effect=httpx.ReadTimeout("offline")
            ) as send:
                with self.assertRaises(httpx.ReadTimeout):
                    publisher.publish(root, ["allowed.md"], *args)
                self.assertEqual(send.call_count, 3)
            self.assertEqual(self.api("manifest", self.device, method="GET").json()["sequence"], 0)

    def test_split_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            root.mkdir()
            paths = [f"{i:02}.md" for i in range(32)]
            body = b"planets " * 2048
            for path in paths:
                (root / path).write_bytes(body)
            args = (Path(tmp) / "state.sqlite", self.base, self.vault, self.device)
            with self.assertRaises(ValueError):
                publisher.publish(root, paths + ["33.md"], *args)
            (root / paths[-1]).write_bytes(body + b"x")
            with self.assertRaisesRegex(ValueError, "source limit"):
                publisher.publish(root, paths, *args)
            (root / paths[-1]).write_bytes(b'"' * 262144)
            with self.assertRaisesRegex(ValueError, "batch limit"):
                publisher.publish(root, paths[:1] + paths[-1:], *args)
            self.assertEqual(self.api("manifest", self.device, method="GET").json()["sequence"], 0)
            (root / paths[-1]).write_bytes(body)
            with connect() as db:
                db.execute(
                    """INSERT INTO documents(vault_id,doc_id,revision)
                              SELECT %s,gen_random_uuid(),1 FROM generate_series(1,4065)""",
                    (self.vault,),
                )
            with self.assertRaisesRegex(ValueError, "identity limit"):
                publisher.publish(root, paths, *args)
            with connect() as db:
                db.execute("DELETE FROM documents WHERE vault_id=%s", (self.vault,))
            original = publisher.request
            sizes = []

            def interrupt(client, method, url, content=None):
                ack = original(client, method, url, content)
                if content:
                    sizes.append(len(content))
                    if len(sizes) == 1:
                        self.assertTrue(json.loads(content)["more"])
                        raise TimeoutError
                return ack

            with patch.object(publisher, "request", interrupt):
                with self.assertRaises(TimeoutError):
                    publisher.publish(root, paths, *args)
                result = self.call(
                    ("list_notes", {}),
                    ("read_note", {"path": paths[0]}),
                    ("search_notes", {"query": "planets"}),
                )
                self.assertEqual(result, [None] * 3)
                self.assertEqual(publisher.publish(root, paths, *args)["sequence"], 2)
            self.assertEqual(len(sizes), 2)
            self.assertLessEqual(max(sizes), publisher.MAX_BATCH)
            listing, note = self.call(("list_notes", {}), ("read_note", {"path": paths[-1]}))
            self.assertEqual(listing["total"], 32)
            self.assertEqual(listing["freshness"], "recent")
            self.assertEqual(note["version"], sha256(body).hexdigest())
            print(f"512 KiB, 32 notes, encoded batches {sizes}", flush=True)
            # The database independently rejects both limits, even for a direct device client.
            docs = self.api("manifest", self.device, method="GET").json()["documents"]
            oversized = change(paths[0], (body + b"x").decode(), 2, docs[paths[0]]["doc_id"])
            for c in [change("extra.md", "", doc_id=uid()), oversized]:
                self.assertEqual(self.api("sync", self.device, batch(3, c)).status_code, 409)
            # Replace a full snapshot. Dropping the remaining approval after an
            # interrupted commit must finalize only the newly approved selection.
            for path in paths:
                (root / path).write_bytes(b"orchids " * 2048)
            sizes.clear()
            with patch.object(publisher, "request", interrupt), self.assertRaises(TimeoutError):
                publisher.publish(root, paths, *args)
            self.assertEqual(publisher.publish(root, paths[:1], *args)["sequence"], 4)
            listing, old, new = self.call(
                ("list_notes", {}),
                ("search_notes", {"query": "planets"}),
                ("search_notes", {"query": "orchids"}),
            )
            self.assertEqual(listing["paths"], paths[:1])
            self.assertEqual(old["results"], [])
            self.assertEqual(new["results"][0]["path"], paths[0])

    def test_full_snapshot_resize(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            root.mkdir()
            paths = ["a.md", "b.md", "c.md"]
            args = (root, paths, Path(tmp) / "state.sqlite", self.base, self.vault, self.device)
            for sizes, word in [([16, 256, 240], b"planets "), ([256, 240, 16], b"orchids ")]:
                for path, kib in zip(paths, sizes):
                    (root / path).write_bytes(word * (kib * 128))
                publisher.publish(*args)
                actual = self.api("manifest", self.device, method="GET").json()
                for path, kib in zip(paths, sizes):
                    doc = actual["documents"][path]
                    self.assertEqual(actual["sizes"][doc["doc_id"]], kib * 1024)
                    self.assertEqual(doc["version"], sha256((root / path).read_bytes()).hexdigest())
            self.assertEqual(actual["sequence"], 4)

    def test_y_workspace_budget(self):
        self.stop()
        self.start()
        subject, vault = self.owner()
        other = self.token(sub=subject, vault_id=vault)
        with connect() as db:
            second = uid()
            db.execute(
                """INSERT INTO vaults(vault_id,workspace_id)
                          SELECT %s,workspace_id FROM vaults WHERE vault_id=%s""",
                (second, self.vault),
            )
        for _ in range(60):
            self.assertEqual(self.api("manifest", self.device, method="GET").status_code, 200)
        response = self.api("manifest", self.device, method="GET")
        self.assertEqual(response.status_code, 429)
        self.assertIn("retry-after", response.headers)
        for v in (self.vault, second):
            self.assertEqual(
                self.client.post("/mcp", headers=headers(self.token(vault_id=v))).status_code, 429
            )
        self.assertEqual(self.api("manifest", uid(), method="GET").status_code, 403)
        self.assertEqual(self.call(("list_notes", {}), token=other)[0]["total"], 0)
        self.assertEqual(self.api("publisher", self.manage, method="DELETE").status_code, 204)

    def test_z_rate_budget(self):
        # Start with a fresh single-process budget, then exhaust it without sending any credentials.
        self.stop()
        self.start()
        url = "/.well-known/oauth-protected-resource/mcp"
        for _ in range(239):  # Readiness already used request 1.
            self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["retry-after"], "60")

        from starlette.responses import Response

        from brain.remote import Limits

        limits = Limits(Response(status_code=204), self.base)

        async def check_window():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=limits), base_url=self.base
            ) as client:
                with patch("brain.remote.time") as clock:
                    clock.monotonic.return_value = 1
                    self.assertEqual((await client.get(url)).status_code, 204)
                    limits.count = 240
                    clock.monotonic.return_value = 60
                    self.assertEqual((await client.get(url)).status_code, 429)
                    clock.monotonic.return_value = 61
                    self.assertEqual((await client.get(url)).status_code, 204)

        asyncio.run(check_window())
