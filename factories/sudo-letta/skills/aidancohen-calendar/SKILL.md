---
name: aidancohen-calendar
description: Read and write Aidan's real calendar — the open-source Radicale CalDAV calendar at cal.aidancohen.com that is also on his phone — through the aidancohen-calendar MCP. Use for anything about his schedule, availability, booking/moving/cancelling events, or "what's on my calendar". Load this skill before calling calendar_tools / calendar_call (Letta agents) — they are blocked until it is loaded this conversation.
---

# aidancohen-calendar

Aidan's calendar is an open-source CalDAV server (Radicale) at
`https://cal.aidancohen.com`. His iPhone/Mac Calendar app is subscribed to the
same store, so anything you create here shows up on his phone within a minute,
and anything he adds on his phone shows up here. **This is his real calendar —
not a sandbox.**

## How you reach it

| Who | How |
|---|---|
| Letta agents (psnvc, etc.) | mod tools `calendar_tools()` and `calendar_call(tool, arguments)` |
| Claude Code | MCP server `aidancohen-calendar` → tools `mcp__aidancohen-calendar__<tool>` |
| Anything else | streamable-HTTP MCP at `http://127.0.0.1:30871/mcp` (lima-ubuntu NodePort) or `http://calendar-mcp.calendar.svc:8080/mcp` (in-cluster, non-hostNetwork pods) |

## The tools (verified live)

| Tool | Args | Notes |
|---|---|---|
| `now` | — | Current time + weekday in America/Los_Angeles. **Call first** before booking anything relative ("tomorrow", "next Fri"). |
| `list_calendars` | — | `{count, calendars:[{name,url,default}]}`. Default calendar is `Aidan`. |
| `create_calendar` | `name` | New calendar (e.g. `SBACO`). Shows up on his phone. |
| `list_events` | `start?`, `end?`, `calendar?` | Default window: today → +7 days, all calendars. Recurring events expanded. Returns `{window, count, events}`. |
| `search_events` | `query`, `start?`, `end?` | Text match on title/location/description. Default window −30d → +365d. |
| `get_event` | `uid` | One event. |
| `create_event` | `title`, `start`, `end?`, `all_day?`, `location?`, `description?`, `calendar?`, `rrule?` | Timed events default to 1h. All-day: dates, `end` exclusive. `rrule` like `FREQ=WEEKLY;BYDAY=MO;COUNT=10`. Returns the event incl. `uid`. |
| `update_event` | `uid`, + any of `title`, `start`, `end`, `location`, `description` | Moving `start` alone keeps duration. Edits the whole series if recurring. |
| `delete_event` | `uid` | Deletes the whole series if recurring. |

Times are ISO 8601. **No offset = Aidan's local time (America/Los_Angeles).**
`"2026-12-03T14:00"` means 2pm Pacific. Date-only (`"2026-12-03"`) is a day.

## Examples (Letta form; Claude Code calls the same tool names directly)

```text
calendar_call("now", {})
calendar_call("list_events", {"start": "2026-12-01", "end": "2026-12-08"})
calendar_call("create_event", {"title": "Call w/ American Outdoors", "start": "2026-12-03T14:00", "end": "2026-12-03T14:30", "location": "Zoom"})
calendar_call("update_event", {"uid": "<uid from create/list>", "start": "2026-12-03T15:00"})
calendar_call("delete_event", {"uid": "<uid>"})
```

**If `calendar_call` is not in your tool schema (the mod isn't registered in
this session), the mod does not exist to call — use the MCP endpoint the mod
itself uses, directly.** Streamable-HTTP MCP, no auth header:

```
http://127.0.0.1:30871/mcp                 # lima-ubuntu NodePort (hostNetwork pods: this is the one that works)
http://calendar-mcp.calendar.svc:8080/mcp   # normal (non-hostNetwork) pods — cluster DNS
```

Same wire as the mod: `initialize` → capture `mcp-session-id` → `notifications/initialized`
→ `tools/list` → `tools/call` with the tool names in the table above. Reach it with
`curl` over the host bridge (`cross-host-execution`) or `node fetch` inside the pod. A raw
JSON-RPC body should be written to a file and base64-ed over — not inlined through a nested
`sh -c` (quoting rules: `cross-host-execution`).

## Rules

- Read before you write: `list_events` the slot before booking so you don't double-book him.
- Never invent an event or a uid. If a call errors, report the error text.
- Deleting or moving something Aidan created himself: only when he asked for it.
- After creating/updating, report the title + start time back in his local time.
- If the MCP is unreachable: the pod is `calendar-mcp` in namespace `calendar` on
  lima-ubuntu; redeploy with `services/aidancohen-calendar/deploy.sh` in sudo-fleet.
