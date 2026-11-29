# aidancohen calendar — progress (2026-11-28)
Source: services/aidancohen-calendar/ (mcp/, k8s/, radicale/, deploy.sh, box.sh)
- [x] MCP server (FastMCP streamable-HTTP, caldav) — smoke-tested vs local Radicale (create/move/all-day/rrule/list/search/delete)
- [x] k3s: ns calendar, deploy calendar-mcp (pinned lima-ubuntu, probes, pinned image), NodePort 30871 — pod-kill recovery verified
- [x] Letta mod @letta-ai/aidancohen-calendar@0.1.0 + skill — in up.sh COMM_MODS; installed + MemFS-committed on psnvc; psnvc e2e verified (skill -> calendar_tools -> calendar_call now)
- [x] Claude Code: user-scope MCP `aidancohen-calendar` + ~/.claude/skills/aidancohen-calendar
- [x] CALDAV_URL/USER/PASSWORD added to .env
- [ ] box.sh: Hetzner cpx11 aidancohen-cal + Radicale/Caddy + DNS cal.aidancohen.com  (blocked: needs Aidan's OK to spend ~EUR 5.99/mo)
Note: hostNetwork agent pods can't resolve *.svc — regulations-mcp/statutes-mcp mods (svc DNS URLs) fail on psnvc.
