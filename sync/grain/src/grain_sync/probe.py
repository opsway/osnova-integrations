"""Ask the API what it can do, and print the answers verbatim.

Written because the identity question kept turning on capabilities nobody had
tested. Grain's MCP holds a **person** id that is stable across recordings and
covers participants with no address; the REST API this sync uses appears to hold
no such thing. "Appears to" is the problem — the documented field list is not the
same as the served schema, and the served schema is unusually easy to interrogate
here, because the request body is **closed**: an unknown key comes back as

    400 Schema does not allow additional properties. At path: #/limit.

which names the offending path. So a refusal is information, and this probe
collects refusals on purpose.

It prints status codes and response prefixes. It writes nothing, and it asks for
no recording's content beyond one participant list.
"""

from __future__ import annotations

from typing import Any

import httpx

from .config import Settings

API = "/_/public-api/v2"


async def run(settings: Settings, sample_recording: str = "") -> int:
    settings.require_credentials()
    headers = {
        "authorization": f"Bearer {settings.grain_token}",
        "public-api-version": settings.grain_api_version,
        "content-type": "application/json",
    }

    # Each probe is a question. The interesting answers are the 400s that name a
    # path, and any 200 carrying an id we have not seen before.
    probes: list[tuple[str, str, str, dict[str, Any] | None]] = [
        ("workspace users — do they carry the MCP's person id?",
         "POST", f"{API}/users", {}),
        ("is there a persons collection at all?",
         "POST", f"{API}/persons", {}),
        ("…or as a GET?",
         "GET", f"{API}/persons", None),
        ("does a recording listing accept include.persons?",
         "POST", f"{API}/recordings", {"include": {"participants": True, "persons": True}}),
        ("does it accept include.person_id?",
         "POST", f"{API}/recordings", {"include": {"participants": True, "person_id": True}}),
        ("what does include reject — probe with a nonsense key to see the schema talk",
         "POST", f"{API}/recordings", {"include": {"definitely_not_a_field": True}}),
        ("does the filter accept persons, as the MCP's does?",
         "POST", f"{API}/recordings",
         {"filter": {"persons": ["00000000-0000-0000-0000-000000000000"]}}),
        ("companies, which the MCP exposes",
         "POST", f"{API}/companies", {}),
        ("meeting types, which the docs do list",
         "POST", f"{API}/meeting_types", {}),
    ]
    if sample_recording:
        probes.append((
            "one recording with every include the docs name",
            "POST", f"{API}/recordings/{sample_recording}",
            {"include": {"participants": True, "calendar_event": True}}))

    async with httpx.AsyncClient(base_url=settings.grain_base_url.rstrip("/"),
                                 headers=headers, timeout=60.0) as client:
        for question, method, path, body in probes:
            print(f"\n--- {question}\n    {method} {path}")
            try:
                r = await client.request(method, path, json=body)
            except httpx.HTTPError as exc:
                print(f"    transport error: {exc}")
                continue
            text = r.text or ""
            print(f"    {r.status_code}  {len(text)} bytes")
            # A 400 here is the schema talking; print it whole. A 200 gets a
            # prefix, because a listing can be enormous and only its shape
            # matters.
            print("    " + (text if r.status_code >= 400 else text[:700]).replace("\n", "\n    "))
            if r.status_code == 200 and path.endswith("/users"):
                try:
                    users = (r.json() or {}).get("users") or []
                    print(f"    -> {len(users)} users; keys per user: "
                          f"{sorted(users[0].keys()) if users else '—'}")
                except (ValueError, AttributeError, IndexError):
                    pass
    # The question the documentation answers "no" to, asked anyway.
    #
    # Grain's MCP holds the one identifier that identifies a human: a person id
    # that is stable across recordings and covers participants with no address.
    # Its docs describe OAuth only — a browser approval — which a Cloud Run job
    # cannot perform. But undocumented is not the same as unsupported, and the
    # cost of asking is one request.
    #
    # If the workspace token works as a bearer here, the job can read the person
    # layer with the credential it already holds and the whole identity problem
    # has a deterministic key. If it does not, the person layer is reachable only
    # as a person, and the mirror cannot use it at all.
    print("\n=== can the MCP be reached with the workspace token?")
    mcp_headers = dict(headers)
    mcp_headers["accept"] = "application/json, text/event-stream"
    calls = [
        ("initialize", {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-06-18",
                                   "capabilities": {},
                                   "clientInfo": {"name": "grain-sync", "version": "0.1.0"}}}),
        ("tools/list", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
    ]
    async with httpx.AsyncClient(base_url=settings.grain_base_url.rstrip("/"),
                                 headers=mcp_headers, timeout=60.0) as client:
        for label, payload in calls:
            print(f"\n--- {label}  POST /_/mcp")
            try:
                r = await client.post("/_/mcp", json=payload)
            except httpx.HTTPError as exc:
                print(f"    transport error: {exc}")
                continue
            body = (r.text or "")[:600]
            print(f"    {r.status_code}  {len(r.text or '')} bytes")
            print("    " + body.replace("\n", " | "))
            if r.status_code == 401:
                print("    -> the workspace token is not accepted here; OAuth only")
                break

    print("\nprobe complete — nothing was written")
    return 0
