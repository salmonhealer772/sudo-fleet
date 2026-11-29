// @letta-ai/aidancohen-calendar
//
// Two agent-callable tools that drive Aidan's calendar (Radicale CalDAV at
// cal.aidancohen.com — the same calendar on his phone) through the
// aidancohen-calendar MCP (k3s ns `calendar`, deploy `calendar-mcp`):
//
//   calendar_tools()            -> list the MCP's tools [{name, description}]
//   calendar_call(tool, args)   -> call one MCP tool by name
//
// Source of the MCP: sudo-fleet/services/aidancohen-calendar/.

import { blockedMessage, gateContextKey, installSkillGate } from "./gate.mjs";

const SKILL_NAME = "aidancohen-calendar";

// hostNetwork agent pods cannot resolve *.svc, so the NodePort on 127.0.0.1 is
// tried first; the Service DNS name is the fallback for ordinary pods.
const URLS = [
  process.env.AIDANCOHEN_CALENDAR_MCP_URL,
  "http://127.0.0.1:30871/mcp",
  "http://calendar-mcp.calendar.svc:8080/mcp",
].filter(Boolean);

async function mcpRpc(url, sid, method, params) {
  const headers = {
    "Content-Type": "application/json",
    Accept: "application/json, text/event-stream",
  };
  if (sid) headers["Mcp-Session-Id"] = sid;
  const res = await fetch(url, {
    method: "POST",
    headers,
    body: JSON.stringify({ jsonrpc: "2.0", id: method, method, params }),
    signal: AbortSignal.timeout(60000),
  });
  const nextSid = res.headers.get("mcp-session-id") || sid;
  const body = await res.text();
  let msg = null;
  const ct = res.headers.get("content-type") || "";
  if (ct.includes("application/json")) {
    try { msg = JSON.parse(body); } catch { /* fall through */ }
  }
  if (!msg) {
    for (const line of body.split(/\r?\n/)) {
      if (!line.startsWith("data:")) continue;
      const chunk = line.slice(5).trim();
      if (!chunk) continue;
      try { msg = JSON.parse(chunk); } catch { /* keep scanning */ }
    }
  }
  return { sid: nextSid, msg };
}

/** Open a session on the first reachable URL. Returns { url, sid }. */
async function connect() {
  const errors = [];
  for (const url of URLS) {
    try {
      const r = await mcpRpc(url, null, "initialize", {
        protocolVersion: "2024-11-05",
        capabilities: {},
        clientInfo: { name: "sudo-fleet-aidancohen-calendar", version: "0.1.0" },
      });
      if (!r.msg || r.msg.error) {
        errors.push(`${url}: initialize failed ${JSON.stringify(r.msg && r.msg.error)}`);
        continue;
      }
      await mcpRpc(url, r.sid, "notifications/initialized", {});
      return { url, sid: r.sid };
    } catch (error) {
      errors.push(`${url}: ${error.cause?.code || error.message}`);
    }
  }
  throw new Error(`calendar MCP unreachable — ${errors.join(" | ")}`);
}

function textOf(result) {
  return ((result && result.content) || [])
    .filter((c) => c && c.type === "text")
    .map((c) => c.text)
    .join("\n");
}

export default function activate(letta) {
  if (!letta.capabilities.tools) return;
  const disposers = [];
  const gate = installSkillGate(letta, SKILL_NAME);
  disposers.push(gate.dispose);

  disposers.push(letta.tools.register({
    name: "calendar_tools",
    description:
      `REQUIRES: load the ${SKILL_NAME} skill first. ` +
      "List the tools on Aidan's calendar MCP (his real calendar at cal.aidancohen.com — the one on his phone). Returns [{name, description}]. Then act with calendar_call(tool, arguments).",
    parameters: { type: "object", properties: {}, required: [], additionalProperties: false },
    requiresApproval: false,
    parallelSafe: true,
    async run(ctx) {
      if (!gate.isLoaded(gateContextKey(ctx))) return blockedMessage(SKILL_NAME);
      try {
        const { url, sid } = await connect();
        const r = await mcpRpc(url, sid, "tools/list", {});
        const tools = (r.msg && r.msg.result && r.msg.result.tools) || [];
        return JSON.stringify(tools.map((t) => ({ name: t.name, description: t.description })), null, 2);
      } catch (error) {
        return `calendar_tools failed: ${error.message}`;
      }
    },
  }));

  disposers.push(letta.tools.register({
    name: "calendar_call",
    description:
      `REQUIRES: load the ${SKILL_NAME} skill first. ` +
      "Call one tool on Aidan's calendar MCP: now, list_calendars, create_calendar, list_events, search_events, get_event, create_event, update_event, delete_event. `arguments` is a JSON object per that tool's schema (times are ISO 8601; no offset = America/Los_Angeles). Returns the tool's JSON result.",
    parameters: {
      type: "object",
      properties: {
        tool: { type: "string", description: "Exact MCP tool name, e.g. list_events or create_event." },
        arguments: { type: "object", description: "The tool's arguments as a JSON object." },
      },
      required: ["tool"],
      additionalProperties: false,
    },
    requiresApproval: false,
    parallelSafe: false,
    async run(ctx) {
      if (!gate.isLoaded(gateContextKey(ctx))) return blockedMessage(SKILL_NAME);
      const args = (ctx && ctx.args) || {};
      if (!args.tool) return "calendar_call requires a `tool` name (see calendar_tools).";
      try {
        const { url, sid } = await connect();
        const r = await mcpRpc(url, sid, "tools/call", { name: args.tool, arguments: args.arguments || {} });
        if (r.msg && r.msg.error) return `calendar_call(${args.tool}) failed: ${JSON.stringify(r.msg.error)}`;
        const text = textOf(r.msg && r.msg.result);
        if (r.msg && r.msg.result && r.msg.result.isError) return `calendar_call(${args.tool}) error: ${text}`;
        return text;
      } catch (error) {
        return `calendar_call(${args.tool}) failed: ${error.message}`;
      }
    },
  }));

  return () => disposers.reverse().forEach((d) => d());
}

export const __test = { URLS, mcpRpc, connect };
