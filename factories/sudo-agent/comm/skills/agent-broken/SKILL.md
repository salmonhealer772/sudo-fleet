---
name: agent-broken
description: Triage an AGENT that has stopped working — a fleet agent (Hermes engineer or Letta planner) that hangs, refuses to answer, answers as the wrong identity, forgets everything, or never starts its turn. The AGENT layer is the pod, the gateway, the conversation state, the memory paths, the model record. If the agent itself is fine but the MODEL behind it errors or 401s, that is the other skill — load `llm-broken` instead. Use when someone says "the agent is broken", "it's not answering", "it forgot everything", "it says it's someone else", "it's stuck", "the gateway is dead".
---

# agent-broken — one agent, or many, has stopped working

Triage the **agent layer**: the pod is up, but the thing that *is* the agent is not doing its job. Work from the outside in — pod → process → gateway → state → identity — and stop at the first thing that is wrong.

**Not this skill:** the agent is being driven fine but every turn errors at the *model* (401, "Connection error", provider down, wrong model being served). That is `llm-broken` — the LLM layer, a different set of causes and a different fix. Check the boundary first: does the agent's *own* log show a completed turn, or does it fail on the way to the model?

## The symptom → layer table (read this first)

| what you see | it is probably | go to |
|---|---|---|
| Pod `0/0`, `CrashLoopBackOff`, `Error`, `Evicted` | the pod is not running | §1 |
| Pod `1/1 Running` but `ps` shows no `hermes`/`letta` process | gateway / process dead | §2 |
| `kubectl exec` works, `get agent` / record read works, but no turns happen | gateway wedged (stale since days ago) | §2 |
| Agent answers but as a different name / the default "Letta Code" identity | persona / MemFS path mismatch | §3 |
| Agent "has no memory", recall fails, every prompt a clean slate | broken Letta persistence | §4 (also [[skills/fixing-broken-letta-persistence/SKILL.md]]) |
| Agent answers, but wrong/forgotten skills or wrong context | MemFS project dir / git state | §5 |
| It *is* getting to the model and the model errors | **not this skill** | `llm-broken` |
| Nothing here fits | read the trail | §6 |

## Before anything: get the agent's own evidence

Do not diagnose from `kubectl get pod`. Read what the agent itself says it did:

```
# a Hermes engineer: its trail is the watch sidecar
kubectl exec deploy/sudo-<name> -- curl -s localhost:8000/events?n=25
# a Letta planner: read its conversation tail
kubectl exec deploy/sudo-<name> -c sudo-letta -- tail -40 /home/node/.letta/lc-local-backend/conversations/*/messages.jsonl 2>/dev/null | tail -20
```

For a sibling agent you can use the fleet read through the comm tools (`check_agent(sibling, mode="full", n=25)`) — that is the fastest "what is it doing right now" answer and needs no exec.

## 1. The pod is the first thing to check

```
kubectl get pods | grep sudo-<name>
kubectl describe pod <pod> | tail -40          # Events: the real reason is usually in the last lines
kubectl logs <pod> -c sudo-agent --tail=50     # Hermes: the main container
kubectl logs <pod> -c sudo-letta --tail=50     # Letta
```

- `0/0` = scaled to zero on purpose (an idle agent) — not broken. `kubectl get deploy` shows the replicas. If it should be up, `kubectl scale deploy/sudo-<name> --replicas=1`.
- `CrashLoopBackOff` → read `describe` Events + the previous log (`--previous`). Common: a config it cannot read (ownership — a root-written `config/<name>.yaml` that uid 10000 cannot read), a missing secret, a bad port.
- `Pending` → no node/resource; check `kubectl get events` for the schedule failure.
- `Evicted` → memory; `kubectl describe` shows the reason (usually OOM from stacked dispatches — see the one-job-in-flight rule).

## 2. Pod is Running but the agent is not working

A running pod only proves the container is up. Check the *agent process*:

```
# Hermes engineer — the gateway is the doorbell (always on), the hermes -z is the worker
kubectl exec deploy/sudo-<name> -- ps aux | grep -E 'hermes|gateway' | grep -v grep
# Letta planner — a fresh process per turn; check the MCP server
kubectl exec deploy/sudo-<name> -c sudo-letta -- ps aux | grep -E 'node|mcp|letta' | grep -v grep
```

- **Hermes: a stale gateway is the common cause** after days of uptime. The minimal fix is `kubectl rollout restart deploy/sudo-<name>`, then ONE plain `hermes -z "say hi"`. Do not reach for forensics first, and do not `nohup`/background anything for a simple "is it alive".
- The gateway (`hermes gateway run --replace`) being alive is NOT proof the agent works — that is only the doorbell. A `hermes -z` call that returns an answer is the proof.
- Catch here: an `hermes -z` that hangs or errors with no result file is a *second* dispatch, not a wait — one job in flight per engineer; a stacked duplicate OOM-kills the pod (exit 137).
- **Letta: there is no long-running agent server to be stale** — every turn spawns a fresh `lette.js` process that reads state off disk. If the turns are not happening, look at state (§3–§5), not the process.

## 3. Wrong identity — it answers as "Letta Code" or a different agent

The agent's identity is its MemFS **persona** (`system/persona.md` inside its memory dir) and the agent record. If it answers as the default identity after a deploy, the persona file was not read from the path it actually uses.

- A **Letta planner's** persona lives in its LIVE MemFS: `/home/node/.letta/lc-local-backend/memfs/<agent-id>/memory/system/persona.md`.
- A **Hermes engineer's** identity is `/opt/data/SOUL.md` (host: `factories/sudo-agent/config/<name>.yaml`'s sibling on the lima host).
- Check the agent has exactly ONE agent dir in its MemFS and the persona is in the one whose id matches the record. A stray second agent dir on the same pod (from a clone/copy) is a known trap.
- A persona committed from OUTSIDE does not inject — the agent must self-write it, or the compiled profile stays stale (see [[skills/standing-up-agent-pairs/SKILL.md]]).
- **The fallback "who are you"** — if a `letta -p "who are you"` comes back as the default "Letta Code" identity, go to §4 (the persistence path) before touching persona text.

## 4. It forgot everything / recall fails / every prompt is a clean slate

This is the classic broken-persistent-state bug. The one-line diagnosis from the operator: **"the spot Letta saves its persistent state to is mismatched, so it is saving but never grabs from where it is saving."** Go straight to [[skills/fixing-broken-letta-persistence/SKILL.md]] — the root cause is a `settings.json` conversation-slot mismatch or stale foreign `conversation.json` dirs, NOT a deep bug. Do not reach for MCP servers, watch sidecars, or persona theory first.

Signs: `memfs_search` → "No matches"; a recall subagent fails; "what have we been talking about?" → empty.

**A Hermes engineer that forgets *within* a session (history=0 every turn) is a
different thing — a monkey-patched hook.** A PVC plugin that patches a Hermes hook
with `def f(agent, **kw)` breaks Hermes's `inspect.signature` introspection: it sees
`('kw',)` and does `getattr(_LoopState, 'kw')` → `AttributeError` → escapes
`run_conversation` → CLI sets `conversation_history = []`. Fix: `@functools.wraps(
handler)` on the wrapper so the real 20-param signature is visible. Look for the
plugin in `/opt/data/plugins/`; a restart is needed to reload it. Worked example:
[[reference/ollama-hermes-2026-12-22]]. (The *other* half of the same incident — 500s
on long prompts from an under-sized local ollama window — is `llm-broken`.)

## 5. It is answering but on the wrong context / skills

The MemFS is a git repo — if it is dirty or has one squashed commit, a skill/persona edit may not be what the running agent reads.

```
kubectl exec deploy/sudo-<name> -c sudo-letta -- sh -c 'cd /home/node/.letta/lc-local-backend/memfs/<agent-id>/memory && git status --short && git log --oneline -3'
```

- Check the agent dir id matches the record. Check the skill is in `memory/skills/<name>/SKILL.md` (folder, with `SKILL.md` inside — a bare file is rejected by the pre-commit hook and the commit silently aborts).
- A skill added to the repo but never re-deployed is not on the pod: **the repo is the source of truth, the deploy ships it** — if it is not in the pod's MemFS, the deploy did not run or did not copy it.
- Owner of MemFS files must be `node` (uid 1000) for Letta, `hermes` (uid 10000) for Hermes — a root-written file the agent cannot read is invisible to it.

## 6. Nothing fits — read the trail, don't guess

Read the agent's own last turns (`check_agent`, or the conversation tail, or `/events`) and let it say what happened. A "broken" agent usually narrates its own failure in its last turn — the error text is the diagnosis. Report what the trail says, not a theory.

- **Do not over-escalate to "the agent is broken" when the real fault is a bad brief.** A dispatch that stalls (live PID, no events, no result) is usually the brief aimed at the wrong host or a path the engineer cannot see — not a broken engineer. Verify the agent with one plain `say hi` before building a "it's down" story.
- **Verify with a real turn, not a readiness probe.** Resolution / a running pod / a config line is not "it works". One real `hermes -z "say hi"` or `letta -p "say hi"` that comes back IS.

## Fix / recover commands (the ones that actually get used)

```
kubectl rollout restart deploy/sudo-<name>      # Hermes: stale gateway. Letta: only if config/owner broke
kubectl scale deploy/sudo-<name> --replicas=1   # bring an idle 0/0 agent back
kubectl rollout status deploy/sudo-<name>       # wait for Ready after a change
kubectl exec deploy/sudo-<name> -- tail -50 /var/log/...   # the log path depends on the agent — describe first
```

After any recovery: prove it with a REAL turn and say what you ran. A `1/1 Running` pod is not proof an agent answers.

## What this skill is NOT (the boundary)

- **LLM / model errors** — 401, "Connection error", provider down, wrong model. → `llm-broken`.
- **Model switching** — which model an agent runs on. → [[skills/switch-agent-model/SKILL.md]].
- **The comm tools** — a sibling cannot be reached, roster empty. → [[skills/list-siblings/SKILL.md]], [[skills/check-agent/SKILL.md]].
