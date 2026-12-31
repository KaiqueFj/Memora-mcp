"""Shared synthetic fixtures for loopback HTTP and OAuth integration tests."""

import json
from uuid import uuid4

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

CHECKPOINT = "01-Projects/Demo/Current-State.md"


def uid():
    return str(uuid4())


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
