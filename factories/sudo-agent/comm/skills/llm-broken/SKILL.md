---
name: llm-broken
description: Diagnose the LLM / MODEL layer when turns fail with errors — 401 "authentication_error", "Connection error", "API call failed after 3 retries", provider down, wrong model being served, spend suddenly on the wrong provider. The agent itself is fine (it takes its turn, its trail is there); it is the model behind it that errors or is wrong. If the agent is not answering at all, never starts its turn, or forgot everything, that is the other skill — load `agent-broken` instead. Use when someone says "the llm shit the bed", "it's 401ing", "the model is down", "every turn errors", "is v4 pro down", "it's still charging".
---

# llm-broken — the model layer is failing or is the wrong model

The agent is fine. Its turn is being taken — and then the call to the model fails, or succeeds on the wrong model/provider. This skill is the model layer: keys, providers, the catalog, routing, billing.

**Not this skill:** the agent does not answer at all / never starts / forgot everything / wrong identity. That is the agent layer — `agent-broken`. Boundary check: does the agent's own trail show it *trying* the turn (its text/tool-calls before the failure)? Yes → LLM layer. No → agent layer.

## First move: the real API call, BEFORE any config

Never conclude "the model is down" from a failed turn. A failed turn can be: bad key, wrong provider, a catalog entry routed somewhere the key is not accepted, an end-of-quota, or an outage. The only thing that distinguishes them is a **direct call to the provider with a key**:

```
curl -s -X POST https://api.deepseek.com/v1/chat/completions \
  -H "Authorization: Bearer $DEEPSEEK_API_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-flash","messages":[{"role":"user","content":"ping"}],"max_tokens":5}'
```

- 200 + a completion → **the provider and the key are healthy**. The fault is on the agent's side of the call (catalog routing, auth.json, provider name) → §2–§4.
- 401 `authentication_error` ("Your api key: ****abcd is invalid") → **the key is dead or stale** → §1.
- 5xx / timeout → provider is actually down; say so plainly (that one is not yours to fix, it waits).

This is also the answer to "is v4 pro down on the deepseek api?" — run the curl, don't reason about it.

## 1. 401 / authentication_error — a DEAD KEY, usually a per-pod stale copy (2026-12-07)

The most common "the LLM shit the bed" is not the model. A per-pod `providers/auth.json` can hold a **stale copy of the key** while the cluster's env/secret is current — that pod 401s while its neighbours work, and every env-level check reads clean.

1. Pull the key **out of the pod's own** `providers/auth.json` and call the provider's `/v1/models` with it. A real `authentication_error` is the diagnosis; a 200 means the key is fine — look elsewhere.
2. If dead: get a live key from a known-good pod (env var, print only its **last 6 chars**) and verify it the same way **before** wiring it anywhere.
3. Write it back into **every** provider entry in `auth.json` (`deepseek` *and* `openai-compatible` both carry copies), then re-test.
4. Then say which other pods could carry the same stale copy — the key is per pod, so one dead key is rarely one pod. Do not sweep without asking; name the exposure and let the operator authorise.

**Writing a key into `auth.json`: don't pipe it.** `kubectl exec -i … sh -c 'cat > /tmp/k.b64'` fed from the outer shell landed an **empty** file (`"key": ""`), visible only by reading the tails back. Use one `kubectl exec … python3 -c` that loads the JSON, sets `['providers'][<name>]['auth']['key']` for each provider, and dumps it — then read the tails back to prove it.

Where the key lives for each kind: a Hermes engineer reads its provider key from the pod env (`hermes status` shows which keys are set); a Letta planner reads `providers/auth.json` under `/home/node/.letta/lc-local-backend/`. A missing key for the NEW provider is its own case — see `switch-agent-model`.

## 2. "Connection error" / API call failed after 3 retries — check the bridge vars, then the provider

- **On a `hermes -z` bridge**: if `hermes -z` returns `Connection error`, the cause is usually the three `inf` env vars that older docs said to set (`HERMES_STREAM_READ_TIMEOUT=inf` etc.). Since 2026-10-11 setting them makes every dispatch fail instantly. **Re-run the exact same command with the env vars stripped** before touching anything — it is a 30-second test that settles it. (See [[skills/talk-to-my-engineer/SKILL.md]].)
- **Not on a bridge**: a real `Connection error after 3 retries` with no such vars → the provider/network is the suspect; go back to the direct curl above and see whether it reproduces. If the curl is 200 and the agent still fails, it is §3–§4 (the agent is calling something other than what you tested).

## 3. The model is UP at the provider but every turn 401s — catalog routing (the Featherless route trap, V4 Pro)

Symptom: an agent set to a DeepSeek **V4 Pro** handle answers nothing; every turn returns `401 "You must be signed in to access this resource"` (`local_backend_error`), while `deepseek/deepseek-flash` on the same pod, same `auth.json`, works. A raw curl to `api.deepseek.com` with `deepseek-v4-pro` returns **200** — the key and provider are healthy, "the model is down" is the wrong answer.

- **Cause:** the harness's V4 Pro catalog entries are pinned to **`api.featherless.ai`** and the router sends the DeepSeek key there; Featherless rejects it. Flash routes to `api.deepseek.com`.
- **Diagnose by watching outbound sockets, not by grepping the bundle.** The dist is minified. Run a turn while a tiny Python process records `connect()` destinations: compare `deepseek-flash` → `api.deepseek.com:443` vs V4 Pro → `api.featherless.ai:443`. Hostname is the whole diagnosis.
- **Fix:** register DeepSeek directly as an OpenAI-compatible provider — `letta connect openai-compatible --base-url https://api.deepseek.com/v1 --api-key <key>` → `openai-compatible/deepseek-v4-pro`, confirm in `letta model list`, write into the agent record, send one real prompt.
- Full procedure: [[skills/switch-agent-model/SKILL.md]] → "Incident forensics — the Featherless route trap".

## 4. It is not erroring — it is the wrong model / wrong provider (and money is moving)

"Still charging OpenAI" / "it's answering on the wrong model" is a **layer** problem: a Letta agent's billed model is NOT decided by the deployment env alone.

1. **Deployment env** — `LLM_PROVIDER`, `LLM_MODEL`, `LLM_BASE_URL`, the key.
2. **The agent record** — `~/.letta/lc-local-backend/agents/<b64-id>.json` → `model` + `model_settings.provider_type`. **This is what a conversation actually bills, and it survives an env-level change.**
3. **Per-agent secrets** — the key the pod reads.

Most "still charging" incidents live entirely in layer 2 (an `openai/gpt-*` handle left inside a pod that already says `provider=deepseek`). Audit **per pod** — a deploy-level grep is not enough — then repoint. Full audit/repoint/verify procedure and the "close the wallet" step: [[skills/switch-agent-model/SKILL.md]] → "Fleet-scale provider migration".

- Do NOT start with a fleet-wide mutation. Settle the one named agent first.
- A "grep hit" on `openai` in `conversations/*/system-prompt.json` is memory *prose*, not a leak — read the context.

## 5. "Model is not available on this backend" — a catalog gate, not a bad name

```
$ letta model set anthropic/claude-sonnet-5-5 --agent <id>
Model is not available on this backend: anthropic/claude-sonnet-5-5
```

The handle is real upstream but NOT in this backend's bundled catalog → the gate refuses it, mutates nothing. `letta model list` is the authority on what this backend will serve. This is a *model-switch* problem, not a fault — go to `switch-agent-model`.

## 6. A LOCAL ollama backend: the context window is not what the agent thinks

If the "model" is an ollama server (a host-level ollama on the same box, e.g.
huihui-hermes on fabian), the window is set by **the ollama process**, not by the
agent's config:

- Check what is actually loaded: `curl -s localhost:11434/api/ps` → `context_length`.
  A default ollama serves **32768** no matter what `ollama_num_ctx: 131072` says in
  the agent's `config.yaml` — the agent sends `num_ctx` via `extra_body`, which
  Ollama's `/v1/chat/completions` **ignores** (only the native `/api/chat` honours
  `options.num_ctx`).
- Symptom: past ~31k tokens Ollama **truncates the prompt from the FRONT** — the
  system prompt and the only user message vanish → the model raises
  `No user query found in messages` → HTTP 500 → 3 retries → turn dead. Looks like
  "breaks on long tasks"; the compressor never fired because its 50% threshold was
  computed off the agent's assumed 131072.
- Fix at the source: `OLLAMA_CONTEXT_LENGTH=131072` in an ollama systemd drop-in
  (`/etc/systemd/system/ollama.service.d/zz-context.conf`), restart ollama, confirm
  `/api/ps` shows the new `context_length` and the agent's status bar shows
  `0/131.1K`. A pod restart alone does NOT fix it.
- Reproduce before fixing: take the dumped request body and replay it — full body →
  500, body with the huge tool result truncated → 200. That pins it to truncation.

A plugin-induced memory loss (history=0 after a 500) is `agent-broken`: a
`**kw`-wrapped hook loses its signature to Hermes's introspection. Details in
[[reference/ollama-hermes-2026-12-22]].

## What this skill is NOT (the boundary)

- **The agent is not answering at all / never starts its turn / forgot everything / wrong identity** → `agent-broken`.
- **Which model an agent should run on, and how to switch it** → [[skills/switch-agent-model/SKILL.md]].
- **The agent's own code / a bad brief** → `agent-broken` §6.
