"""Smoke test: drive the MCP over streamable HTTP the same way the Letta mod does."""
import json, sys, urllib.request
URL = sys.argv[1]
def rpc(method, params=None, sid=None):
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if sid: h["Mcp-Session-Id"] = sid
    req = urllib.request.Request(URL, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode(), h)
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read().decode(); sid = r.headers.get("mcp-session-id") or sid
    for line in body.splitlines():
        if line.startswith("data:") and line[5:].strip():
            return json.loads(line[5:]), sid
    return None, sid
def call(name, args=None):
    m, _ = rpc("tools/call", {"name": name, "arguments": args or {}}, sid)
    r = m["result"]; txt = "\n".join(c["text"] for c in r["content"] if c["type"] == "text")
    print(f"--- {name}{' ERROR' if r.get('isError') else ''}: {txt[:400]}"); return txt
m, sid = rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "1"}})
rpc("notifications/initialized", sid=sid)
m, _ = rpc("tools/list", sid=sid); print("tools:", [t["name"] for t in m["result"]["tools"]])
if len(sys.argv) > 2 and sys.argv[2] == "full":
    call("now"); call("list_calendars")
    ev = json.loads(call("create_event", {"title": "SMOKE TEST", "start": "2026-12-03T10:00", "location": "SB"}))
    call("update_event", {"uid": ev["uid"], "start": "2026-12-03T11:30", "title": "SMOKE TEST moved"})
    call("create_event", {"title": "SMOKE allday", "start": "2026-12-04", "all_day": True})
    call("create_event", {"title": "SMOKE weekly", "start": "2026-12-01T08:00", "rrule": "FREQ=WEEKLY;COUNT=3"})
    call("list_events", {"start": "2026-12-01", "end": "2026-12-20"})
    hits = json.loads(call("search_events", {"query": "smoke"}))["events"]
    for h in {h["uid"] for h in hits}: call("delete_event", {"uid": h})
    call("list_events", {"start": "2026-12-01", "end": "2026-12-20"})
