---
name: switch-agent-model
description: Switch the model an agent runs on — for BOTH agent kinds (Hermes engineer and Letta planner) — and do a fleet-scale provider migration. Use when you must change which model/provider a fleet agent uses ("put X on <model>", "switch everything off OpenAI", "get those agents back on DeepSeek"), check whether a handle is even available on this backend, verify for real that a switch took effect, or chase a fleet that is still billing the old provider. Read the whole skill before touching any config: the two kinds store their model in different places, and the #1 silent failure is writing the config but never rolling the pod.
version: 1.0.0
---

# switch-agent-model

Switching the model an agent runs on is two different procedures depending on the agent KIND. A fleet-scale provider migration is a third thing on top (three layers, audit first). This skill covers all of it: the Hermes engineer (`sudo-agent`) path, the Letta planner (`sudo-letta`) path, fleet migration + incident forensics, and the verification that is actually real.

## Step 0 — determine the agent kind BEFORE you change anything

The two kinds store their model in completely different places. Change the wrong store and you have silently changed nothing.

- **Hermes engineer** (`sudo-agent`) → per-agent YAML config on the host, mounted into the pod. Model is `model.default` + `model.provider`. **Requires a pod roll to take effect.**
- **Letta planner** (`sudo-letta`) → per-agent JSON record in the local backend inside the pod. Model is the `model` + `model_settings` fields. **Takes effect on the next turn with NO restart.**

Deploy names disambiguate: `sudo-<name>-h` / `-hermes` / `-hN` are Hermes engineers; `sudo-<name>-l` / `-letta` / `-letta1` are Letta planners. When unsure, `kubectl get deploy` and check the image/labels (Hermes = the `sudo-agent` factory image whose main process is `gateway run`; Letta = the `sudo-letta` image running the letta CLI / MCP server).

Everything below is host-level (kubectl, file edits, rollouts). Reach the host from any pod via the docker + nsenter bridge (see the `cross-host-execution` skill):

    docker run --rm --privileged --pid=host --net=host -v /:/host alpine:latest sh -c "nsenter -t 1 -m -u -i -n -p -- <cmd>"

with `KUBECONFIG=/etc/rancher/k3s/k3s.yaml` exported on the host for kubectl.

## Hermes engineer (sudo-agent) — the model lives in the per-agent config

> **Repo drift note (read first).** The live lima cluster and the current `origin/main` differ on TWO Hermes details: (1) where the provider key lives — the live cluster still uses `model.provider` (nested under `model:`), while `origin/main` moved it to a **top-level `provider`** key; (2) how the config is written — the live cluster has tracked, hand-edited `config/<name>.yaml` files, while `origin/main` made `config/` UNTRACKED and generated it at deploy time from `.env` (`LLM_MODEL` / `LLM_PROVIDER` / `LLM_BASE_URL`) plus the tracked `config.yaml` template. Also the factory scripts moved from `kube-scripts/` to `bin/`. Both forms are covered below — check which one the agent you are touching actually uses before you edit.

**Where it lives:** the host file `/opt/0-0/sudo-fleet/factories/sudo-agent/config/<name>.yaml`, mounted into the pod at `/opt/data/config.yaml` as a hostPath `File` (not a ConfigMap, not the shared `config.yaml`). Do NOT edit the shared `/opt/0-0/sudo-fleet/factories/sudo-agent/config.yaml` — every agent has its own `config/<name>.yaml`.

**The keys that matter:**

```yaml
# live cluster (legacy): provider nested under model:
model:
  default: deepseek-v4-pro     # the model handle
  provider: deepseek           # the provider backend that serves it

# origin/main (current): provider at TOP LEVEL, model.default nested:
provider: deepseek
model:
  default: deepseek-v4-pro
```

- `model.default` — the model handle. Observed forms on this fleet: a bare name (`deepseek-v4-pro`, `deepseek-flash`) or a namespaced handle (`deepseek/deepseek-flash`, `inclusionai/ling-3.0-flash`, `z-ai/glm-5.3`).
- the provider key — `model.provider` (nested) on the live cluster, or top-level `provider` on `origin/main`. It is the Hermes provider backend (`deepseek`, `openrouter`, `anthropic`, `openai`, …) and decides which API key and base URL are used. NOTE: the prefix in `model.default` is NOT the provider — `inclusionai/ling-3.0-flash` is served with `provider: openrouter`. On `origin/main` a custom (non-DeepSeek) endpoint also carries a top-level `base_url` and a `custom_providers:` entry whose key is referenced by env-var name (`key_env:`), never embedded.

**Switch it:**

There are two paths. Both end in a roll.

- **Direct edit (works on both):** edit `config/<name>.yaml` on the host; set `model.default` and the provider key (`model.provider` or top-level `provider`, whichever the file uses) to the new values.
- **Env-driven (the `origin/main` way):** set `LLM_MODEL` (and `LLM_PROVIDER` / `LLM_BASE_URL` when changing endpoint) in `/opt/0-0/sudo-fleet/factories/sudo-agent/.env`, then re-run `bin/up.sh --<name>` — the deploy-time convergence step rewrites `model.default` (and provider/base_url for a custom endpoint) into `config/<name>.yaml` and recreates the pod.

1. Capture the current value first (for revert) — see "Before/after + revert" below.
2. Edit (or re-generate via `.env` + up.sh) the config to the new model/provider.
3. Fix ownership so the pod can read it (the config files are owned by uid 10000 = the hermes user; a root-written file breaks the pod read — see the adversarial checklist).
4. **ROLL THE POD** — this is the load-bearing step, see below (the `.env` + up.sh path recreates the pod as part of its run).
5. Verify (see "Verification that is actually real").

**Read it back:**

```sh
HERMES_HOME=/opt/data hermes config get model
# default: <handle>
# (also prints "provider: <backend>" when provider is NESTED under model: — the live cluster form)

HERMES_HOME=/opt/data hermes status      # shows Model + Provider + which API keys are set — format-agnostic
```

`hermes status` is the most reliable read-back: it prints `Model:` and `Provider:` regardless of whether the provider key is nested (`model.provider`) or top-level (`provider`). `hermes config get model` reads the mounted file, so it shows the NEW value the moment you edit it — BEFORE the roll. That is exactly why it is NOT, by itself, proof the switch took effect (see the roll requirement).

**The roll requirement (the #1 silent failure):**

The gateway process reads `config.yaml` once at startup. Editing the host file changes what a FRESH `hermes config get` sees, but the running gateway keeps the old model in memory until it restarts. A wrote-config-but-never-rolled pod keeps silently running the old model. Roll it:

```sh
kubectl rollout restart deploy/sudo-<name>
```

(or `up.sh --<name>`, which recreates the pod). After the roll, confirm the pod is Ready again (`kubectl get pods`).

**Provider keys — each provider needs its own key:**

`model.provider` determines which API-key env var the gateway must have. Switching provider without that provider's key set means the switch "succeeds" in config but fails on the first real turn. Check which keys are set with `hermes status` (the "API Keys" section). Common ones:

| provider | env var |
|---|---|
| deepseek | `DEEPSEEK_API_KEY` |
| openrouter | `OPENROUTER_API_KEY` |
| anthropic | `ANTHROPIC_API_KEY` |
| openai | `OPENAI_API_KEY` |

Keys are injected as pod env vars. `up.sh` seeds `DEEPSEEK_API_KEY` by default; any other provider key you add to the live deployment by hand (`kubectl set env deploy/sudo-<name> ANTHROPIC_API_KEY=...`) is PRESERVED across `up.sh` re-deploys (the factory carries forward operator-added env), but you must add it yourself before the new provider will work. `hermes status` is the authority on what is actually set.

## Letta planner (sudo-letta) — the model lives in the local backend

**Where it lives:** per-agent JSON in the local backend, inside the pod:

    /home/node/.letta/lc-local-backend/agents/<base64(agent_id)>.json

The filename is the base64 of the agent id (`agent-local-<uuid>`), and the model is the `model` + `model_settings` fields in that JSON. Find the agent id first — do not guess:

```sh
# inside the pod, HOME=/home/node
letta --info                      # "Will resume: <agent-id>"
# or read it from settings:
cat /home/node/.letta/settings.json    # lastAgent / sessionsByServer[].agentId
```

**Switch it:**

```sh
# inside the pod: kubectl exec deploy/sudo-<name> -- bash -c "HOME=/home/node letta model set <handle> --agent <agent-id>"
letta model set <handle> --agent <agent-id>
```

The handle is the catalog id form, e.g. `deepseek/deepseek-flash`, `deepseek/deepseek-v4-pro` (run `letta model list` to see the exact handles this backend serves). Optional: `--reasoning <level>` to set a reasoning level advertised by `model list`; `--conversation <id>` to set one conversation's override instead of the agent default.

> Note: at INITIAL deploy time the factory also wires the model from `.env` (`LLM_MODEL`, via `letta connect` + a model pin in `bin/up.sh`; a custom OpenAI-compatible endpoint is connected as provider `openai-compatible`). That is the deploy-time default. The RUNTIME switch — the one this skill is about — is `letta model set` above, which works regardless of how the agent was first deployed.

**Read it back:**

```sh
letta model get --agent <agent-id>              # that agent's default model
letta model get --conversation <conversation-id> # a specific conversation's override
```

`model get` returns JSON: `model`, `context_window_limit`, and the full `model_settings`. There are three scopes — agent default vs per-conversation override (`--default` forces agent-default scope even when a conversation is current). A persisted conversation override SHADOWS the agent default, and **agent-default changes do NOT remove conversation overrides** (stated in `letta model --help`). So if the agent still answers on the old model after a switch, check for a stale conversation override with `letta model get --conversation <id>`.

**NO restart needed — and why (state this clearly):**

The local backend is FILE-backed with no resident model cache. There is no long-running letta server that loads the agent record once: every turn spawns a fresh `node …/letta-code/letta.js` process (this is how `letta-p.py` and the per-pod MCP server both invoke it — a fresh CLI per prompt), and that fresh process reads the agent JSON off disk. So `letta model set` writes the file, and the very next turn picks it up. Do NOT `kubectl rollout restart` the Letta pod for a model change — it is not needed. The one caveat: the CLI notes it "does not interrupt or restart an in-flight inference", so a turn already running when you set the model finishes on the old model.

**Check availability BEFORE switching (`letta model list`):**

`letta model list` lists what THIS backend can actually serve — its catalog. Run it first and confirm the handle you want is in it:

```sh
letta model list          # full catalog: id, handle, label, context_window_limit, reasoning_levels
letta model list --byok   # only BYOK / user-configured models
letta model list --hosted # only hosted models
```

**"The model exists upstream" is NOT "this backend can serve it":**

The catalog is INLINED in the letta-code CLI bundle (`/usr/local/lib/node_modules/@letta-ai/letta-code/letta.js`), and the model gate rejects any handle not in it — even when the provider's real API serves that model. Concrete case from this fleet:

    $ letta model set anthropic/claude-sonnet-5-5 --agent <id>
    Model is not available on this backend: anthropic/claude-sonnet-5-5

`claude-sonnet-5-5` is a real, released Anthropic model (their API serves it), but the bundled catalog carries `claude-sonnet-5` and `claude-opus-5-5` and NOT `claude-sonnet-5-5` — so the backend refuses it. Two distinct failure modes, both look like "bad model name":

1. Handle absent from the catalog → `Model is not available on this backend: <handle>` (the claude-sonnet-5-5 case). Fails fast, mutates nothing.
2. Handle present in the catalog but no provider auth → a provider/"not configured" error on the turn (the backend also needs the provider's key in `providers/auth.json` — see the ownership gotcha).

Don't confuse "it exists at the provider" with "this backend will serve it" — `letta model list` is the authority on the latter.

## Verification that is actually real

This section is what keeps an engineer from reporting a switch as done when it isn't. There is a verification that DOES NOT EXIST, and you must not invent it.

**What does NOT exist:** a live Hermes prompt returns ONLY the assistant's text answer. There is no `model` field in the prompt-response metadata, and the `/events` trail that `check-agent` reads carries no model field either. So "I saw the model come back in the response" is not a thing — do not claim it, do not document it. (The `sudo-watch-stream` token tap writes a separate `stream.jsonl` served at `/stream` that tags `model`/`response_model` per event, but that is an observer feed populated from plugin hook kwargs — not the prompt reply, not the `/events` trail, and not the authoritative check.)

**Hermes — what "switched" actually means (all three, not any one):**

1. Persisted config shows the new model: `hermes config get model` returns the new `default` + `provider`. (Reads the file — shows the new value immediately, even before the roll.)
2. The pod was rolled AFTER the config write: the rollout happened after the file edit (`kubectl rollout status deploy/sudo-<name>` / restart timestamp). Config edited but pod never rolled = still on the old model.
3. A real LLM turn completes: send a live prompt and confirm the agent answers (not an error, not a fallback). This proves the new provider/key path actually works end-to-end.

`hermes config get model` alone is a trap: it reads the file fresh and shows the new value while the running gateway is still on the old model.

**Letta — resolution is not the same as an exercised turn:**

`letta model get --agent <id>` proves the file now says the new model — that is the RESOLUTION check. It does NOT prove an inference actually ran on it. The real proof is a completed turn: send a prompt (`letta-p.py --<name> "..."` on the host, or a live `letta -p` inside the pod) and confirm the reply comes back. Resolution + one exercised turn together = switched.

## Adversarial checklist — the specific ways this fails silently

Run through this list before you declare a switch done. Several of these bit us in the last 24h.

- **Wrong file / wrong place (tmpfs vs real config).** Hermes: edit the real host file `/opt/0-0/sudo-fleet/factories/sudo-agent/config/<name>.yaml`, not a copy under `/tmp`, not the shared `config.yaml`. (Editing the in-pod `/opt/data/config.yaml` IS editing the host file — it's a hostPath bind — but editing any other path is a no-op.) Letta: edit via `letta model set` (or the agent record JSON in the pod), not a hand-edit of `settings.json`.
- **Wrote config, never rolled (Hermes).** The #1 silent failure. `hermes config get model` shows the new value (fresh file read) while the gateway still runs the old model. Always roll after the write.
- **fallback / moa preset shadowing the primary model (Hermes).** Check `hermes config get fallback` (unset on most pods → "Config key not set") and `hermes config get moa` (a `moa` preset with `enabled: true` + `reference_models` can override the primary `model.default`). If a fallback is set or a preset is active, `model.default` is not what the agent actually runs.
- **Stale conversation-level override (Letta).** `letta model get --conversation <id>` — a persisted override shadows the agent default, and `model set --agent` does NOT clear it.
- **Wrong agent kind.** Hermes model lives in `config/<name>.yaml` on the host; Letta model lives in the agent record JSON in the pod. Check the kind (Step 0) before editing, or you edit the wrong store and change nothing.
- **File ownership (both kinds).** A root-written file the pod user can't read/write fails with EACCES/EPERM even though the value "reads fine today" as root.
  - Hermes config files are owned by uid **10000** (the hermes user), mode 640 — after a root edit, `chown 10000:10000 config/<name>.yaml`.
  - Letta agent records are owned by uid **1000** (node); `/home/node/.letta/lc-local-backend/providers/auth.json` on `sudo-lb-glm-l` is currently ROOT-owned (uid 0, mode 644) — readable but not writable by node, so the next write there fails. `chown 1000:1000` before writing.
- **Provider key not present for the new provider.** Switching `model.provider` to anthropic/openrouter/openai without that provider's `*_API_KEY` env var set → the turn fails. `hermes status` shows which keys are set; add the missing one.

## Before/after capture + revert

Always record the prior value so the switch is reversible.

- **Hermes:** before editing, `hermes config get model` (or `cat config/<name>.yaml`) and save the old `model.default` + `model.provider`. To revert: write the old values back and roll the pod again.
- **Letta:** `letta model get --agent <id>` before switching; save the old `model` + `model_settings`. To revert: `letta model set <old-handle> --agent <id>` (and re-apply any `--reasoning` level). If you changed a conversation override, revert with `--conversation <id>`.

(The sudo-agent factory already keeps timestamped rollback copies of prior configs under `config/rollback-<ts>-<tag>/` when switches are done in bulk — follow that convention if you are switching several agents.)

## Fleet-scale provider migration — three layers, audit first

A Letta agent's billed model is **not** decided by its deployment's env alone. Three independent layers each hold a model or a key, and a provider switch only holds when all three agree:

1. **Deployment env** — `LLM_PROVIDER`, `LLM_MODEL`, `LLM_BASE_URL`, and the key (`secretKeyRef` or, badly, an inline `value:`).
2. **The agent record** — `~/.letta/lc-local-backend/agents/<b64-id>.json` → `model` + `model_settings.provider_type`. This is what a conversation actually bills, and it **survives** an env-level provider change.
3. **Per-agent secrets** — the key material the pod reads.

Most "it's still charging" incidents live entirely in layer 2 (`openai/gpt-*` handles left inside a pod that already says `provider=deepseek`).

### 1. Pick a known-good reference agent, then prove its key live

Find an existing agent already on the target provider and copy its exact wiring rather than inventing one. Typical good shape: `LLM_PROVIDER=deepseek`, key via `secretKeyRef` on a per-agent secret `sudo-<name>-api-key` with keys `deepseek-api-key` + `llm-api-key`.

Prove the key before wiring anything (never trust that the secret is valid):

```
curl -s -X POST https://api.deepseek.com/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-flash","messages":[{"role":"user","content":"ping"}],"max_tokens":5}'
```

Expect HTTP 200 with a real completion. (Same rule as any "does the key still work" claim — config is not proof.)

### 2. Audit before changing anything

- **Deploy-level:** `kubectl get deploy -o yaml | grep -ci <old-provider>` — expect 0 when clean. Same for `get secrets`, ConfigMaps, and `deploy,statefulset,daemonset,job,cronjob -o yaml`.
- **Agent-level, per pod (the one that matters):** `kubectl cp` does **not** land reliably into these pods. Base64 a python script, write it *inside* the pod, run it there:

```
B64=$(base64 -w0 /tmp/count_models.py)
kubectl exec $POD -c sudo-letta -- sh -c "echo $B64 | base64 -d > /tmp/c.py; python3 /tmp/c.py"
```

  Script shape: iterate `glob("/home/node/.letta/lc-local-backend/agents/*.json")`, `collections.Counter(json.load(f).get("model"))`, and also print any record whose model starts with the provider you are leaving (with `name` and `id`) so you know what breaks.

- **Conversations** hold their own `model` field; scan those too.
- **Raw string hits are false positives by default.** A `grep openai` inside `conversations/*/system-prompt.json` is usually memory *prose* ("was fixed by switching openai/cheap → lmstudio/cheap"). Always print surrounding context before calling it a leak.

### 3. Repoint

- **Env:** ensure `LLM_PROVIDER` / `LLM_MODEL` / `LLM_BASE_URL` match the reference agent, key as a `secretKeyRef` (never a literal `value:`).
- **Agent records:** rewrite `model` for every mismatched record, keeping a `.bak` copy, then `kubectl rollout restart deploy/<name>` (or scale 0 → 1) so the agent reloads it. No restart is needed for the raw file edit itself, but in-memory sessions keep the old handle.
- **`letta model set` requires a target.** Bare `letta model` errors with "Set AGENT_ID or pass --agent/--conversation"; the pod rarely has `AGENT_ID` set, so pass `--agent agent-local-…` explicitly. Direct record edits are the more reliable path.

### 4. Verify honestly, per pod

- Pods `2/2 Running`, then read `provider=<x>` and the key prefix from **inside** the pod (not from the deployment spec).
- Re-run the agent-record counter: expect `OLD_PROVIDER_PINNED: 0` on **every** Letta pod, not just the four you meant to touch. Report the pod count scanned.
- Send one real message through an agent (`talk.sh --name <agent>`, or `letta -p`) and confirm a reply — a running pod is not a working model.

### 5. Close the wallet, not just the cluster

Cluster-side cleanup makes the fleet blind to a key; it does not stop spend from a laptop, another box, or a `.env`. Say plainly which step only the operator can do (revoke at the provider console) and leave that as the single named open door.

## Incident forensics — "the LLM shit the bed"

### "The LLM shit the bed" is usually a DEAD KEY in layer 3, not the model (2026-12-07)

Symptom: turns start failing fleet-wide-ish, and the ask arrives as "the llm shit the bed! put BOTH onto <model>!". The model is often fine. A per-pod `providers/auth.json` can hold a **stale copy of the key** while the cluster's env/secret is current — that pod 401s while its neighbours work, and every layer-1/layer-2 check reads clean.

1. Pull the key **out of the pod's own** `providers/auth.json` and call the provider's `/v1/models` with it. A real `authentication_error` ("Your api key: ****3c46 is invalid") is the diagnosis; a 200 means the key is fine and you look elsewhere.
2. If dead, get a live key from a known-good pod (env var, print only its **last 6 chars**) and verify it the same way **before** wiring it anywhere.
3. Write it back into **every** provider entry in `auth.json` (`deepseek` *and* `openai-compatible` both carry copies), then do the model switch as usual.
4. Then say which other pods could carry the same stale copy — the key is per pod, so one dead key is rarely one pod. Do not sweep without asking; name the exposure and let the operator authorise.

**Writing a key into `auth.json`: don't pipe it.** `kubectl exec -i … sh -c 'cat > /tmp/k.b64'` fed from the outer shell landed an **empty** file (providers ended up with `"key": ""`), and the mistake was only visible by reading the tails back. What works is one `kubectl exec … python3 -c` that loads the JSON, sets `['providers'][<name>]['auth']['key']` for each provider, and dumps it — then read the tails back to prove it.

**The two-kind switch, as executed end-to-end (same session):**

- **Letta half:** `letta model set deepseek/deepseek-flash --agent <id>` inside the pod (`HOME=/home/node`). Read back `"model"`, then send a real `letta -p 'Reply with exactly: flash ok'` turn.
- **Hermes half:** set `default: "deepseek-flash"` in `config/<name>.yaml` (leave `provider: "deepseek"`), **`chown 10000:10000`** the file after a root `sed -i`, then `kubectl rollout restart deploy/sudo-<name>`. Read back with `hermes status` (Model + Provider), then one live `hermes chat -q '…'` turn.
- Live turn forms that actually returned a reply: `hermes chat -q "<prompt>"` (NOT `--query-file -` fed from a heredoc — it errors "`--query-file -` is empty"), and `letta -p "<prompt>"` with a `timeout`.

### Model is UP at the provider but every turn 401s — the Featherless route trap (V4 Pro)

Symptom: an agent set to a DeepSeek **V4 Pro** handle answers nothing; every turn returns
`401 "You must be signed in to access this resource"` (`error_type: local_backend_error`), while
`deepseek/deepseek-flash` on the same pod, same `auth.json`, works fine. A raw curl to
`https://api.deepseek.com/v1/chat/completions` with `deepseek-v4-pro` returns **200** — so the key and
the provider are healthy and "the model is down" is the wrong conclusion. The first user-facing
question in this class ("is v4 pro down on the deepseek api?") must be answered with that real curl,
before any config is touched.

**Cause:** the harness's V4 Pro catalog entries are pinned to **`api.featherless.ai`**, and the router
sends the DeepSeek key there; Featherless rejects it. Flash routes to `api.deepseek.com`.

**Diagnose by watching outbound sockets, not by grepping the bundle.** The dist is minified and
`grep` finds nothing useful. The pod is privileged, so run a turn (the model must be the target, then a
real prompt) while a tiny Python process records `connect()` destinations:

```
kubectl exec deploy/sudo-<name> -c sudo-letta -- python3 - <<'EOF'
# patch socket.socket.connect to log (ip, port); run the letta turn in a thread; print unique hosts
EOF
```

Compare two turns: `deepseek-flash` → `api.deepseek.com:443`; V4 Pro → `api.featherless.ai:443`.
Hostname is the whole diagnosis. (`tcpdump` is not installed; `/etc/hosts` shows nothing — DNS is the
Tailscale resolver, so read the resolved address, don't trust the hostname in a request log.)

**Fix — register DeepSeek directly as an OpenAI-compatible provider:**

```
letta connect openai-compatible --base-url https://api.deepseek.com/v1 --api-key <deepseek key>
```

That mints `openai-compatible/deepseek-v4-pro` (and `openai-compatible/deepseek-flash`), which bypasses
the Featherless-pinned catalog entries. Confirm it is in `letta model list`, write it into the agent
record (`model` = `openai-compatible/deepseek-v4-pro`, `model_settings.provider_type`
`openai-compatible`), send one real prompt, and confirm the actual reply. That is the verified V4 Pro
path on this backend.

**Related dead end:** `letta model set deepseek/deepseek-v4-pro` returns "Unknown model" because that
catalog entry is malformed (`context_window_limit: null`, `reasoning_levels: []`). Models are set by
editing the agent record JSON directly; don't chase `model set` variants.

## Common Pitfalls

- **A fleet-wide model mutation is never the diagnosis step.** Settle the one named agent first; a
  bulk repoint "to fix" thousands of records is an unapproved write and corrupts state that has to be
  undone. If the operator says "the agents on X stay on X", the sweep is already wrong.
- **Don't over-speculate with counts.** "621 agents" from a record scan vs "87 running pods" from
  `kubectl get pods` are different populations — report the command's actual output, don't derive a
  number and then announce it.
- **Deploy env says `deepseek` while the agents still bill `openai/*`.** Always audit the agent record field, per pod.
- **Inline `value: sk-…` in deployment specs.** Deleting the secret does not remove the key from the spec, and the factory template regrows it on every deploy. Grep the specs; prefer `secretKeyRef`; patch the template.
- **A "grep hit" is not a leak.** Distinguish live config from prose in prompts/memory.
- **`kubectl cp` silently no-ops into these pods.** Push scripts via base64 + `kubectl exec`.
- **Nested heredoc/quoting into the host `sh -c` breaks.** Base64 the script, write it on the host under a non-colliding name, then run it.
- **Backgrounded sweeps return empty logs.** Re-run verification in the foreground; a broad `grep -r` over `/var`, `/opt` can hang — scope it with `timeout` and `grep -rIl --binary-files=without-match`.
- **A "fresh charge must be agent X" guess is usually wrong.** Check conversation-activity mtimes on the PVC before blaming an agent.
- **Backups can carry the credential.** Delete any pre-scrub copy that still holds a key once the change is confirmed.
- **Don't quote spend from config.** A normal provider project key often cannot read its own usage; never invent a dollar figure.
- `letta --info` may print "Pinned agents: (none)" and "Will resume: <id> (not found)" when the pod is missing `LETTA_LOCAL_BACKEND_EXPERIMENTAL=1` — that is a session-resume/pinning issue, not the model. `letta model get/set --agent <id>` with an explicit id works regardless.
- `letta model set` runs its availability gate up front: an out-of-catalog handle fails fast with "Model is not available on this backend" and mutates nothing — safe to try a candidate handle.

## See Also

- [[reference/agents-ledger.md]] → "the LLM shit the bed = a DEAD per-pod key" (2026-12-07, the ms-glm pair), plus "OpenAI key bleed" and "Where the $1,400 actually came from"
- [[skills/standing-up-agent-pairs/SKILL.md]] — provider wiring for a brand-new agent
- [[reference/environment.md]] — the docker-socket host bridge
