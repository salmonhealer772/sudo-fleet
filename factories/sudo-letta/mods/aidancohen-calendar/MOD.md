---
name: "@letta-ai/aidancohen-calendar"
description: "Agent-callable tools to read and write Aidan's calendar (Radicale CalDAV at cal.aidancohen.com) through the aidancohen-calendar MCP."
---

# aidancohen-calendar mod semantics

## Tools

- `calendar_tools()` — list the calendar MCP's tools as `[{name, description}]`.
- `calendar_call(tool, arguments)` — call one MCP tool by name with a JSON-object
  `arguments`. Returns the tool's JSON text result.

## How it reaches the service

Streamable-HTTP MCP session (initialize -> notifications/initialized -> tools/*),
trying in order:

1. `$AIDANCOHEN_CALENDAR_MCP_URL` if set
2. `http://127.0.0.1:30871/mcp` — the NodePort on lima-ubuntu. Agent pods run
   `hostNetwork: true`, where cluster DNS (`*.svc`) does NOT resolve, so this is
   the address that actually works for them.
3. `http://calendar-mcp.calendar.svc:8080/mcp` — for normal (non-hostNetwork) pods.

## Prerequisite gate

Both tools refuse to run until the `aidancohen-calendar` skill has been loaded in
the current conversation (same in-memory per-conversation gate as the comm mods).

`requiresApproval: false`, `parallelSafe: true`. The tools never throw; errors come
back as text.
