# AI-OS lifecycle agent

NoETL playbooks that deploy + manage the AI infrastructure for the
NoETL-as-AI-OS spike — Ollama backend + catalog hooks. Agents call
Ollama's native `/api/chat` through the `automation/agents/mcp/ollama`
playbook (`chat_completion`).

**kubectl is the only owner of the Ollama resources** (Deployment,
Service, PVC `ollama-data`). Nothing here uses Helm.

**Disabled by default.** A noetl deployment without these playbooks
running keeps working unchanged (the optional-dependency contract).
Operators run `lifecycle/deploy` to opt the cluster into AI features.

## Layout

```
automation/agents/ai_os/
  README.md                  # this file
  runtime.yaml               # terminal wrapper (`ai-os deploy|undeploy|status`)
  lifecycle/
    deploy.yaml              # bring up Ollama (kubectl)
    undeploy.yaml            # tear down (preserves PVC by default)
    status.yaml              # read-only state report
```

## Workflow

```
$ noetl run automation/agents/ai_os/lifecycle/deploy --runtime local --json

  apply_ollama_manifests    → kubectl apply (Deployment + Service + PVC)
        │
        ▼
  wait_ollama_ready         → kubectl wait --for=condition=ready
        │
        ▼
  pull_model                → ollama pull gemma3:4b (skip if present)
        │
        ▼
  verify_reachability       → kubectl exec <ollama pod> -- ollama list
                              (+ one-shot `ollama run` if ollama.smoke_chat)
        │
        ▼
  end
```

## Once-time registration

```bash
noetl catalog register repos/ops/automation/agents/ai_os/lifecycle/deploy.yaml
noetl catalog register repos/ops/automation/agents/ai_os/lifecycle/undeploy.yaml
noetl catalog register repos/ops/automation/agents/ai_os/lifecycle/status.yaml
noetl catalog register repos/ops/automation/agents/ai_os/runtime.yaml
```

## Bring up the AI subsystem

The lifecycle playbooks are `profile: local`: they shell out to `kubectl`
and `helm` with the operator's kube context, so run them with
`--runtime local` from a terminal, not on the server (`--runtime
distributed`). Progress streams to the terminal as each step runs.
The `runtime.yaml` wrapper is `profile: local` too (it dispatches these
lifecycle playbooks), so it is deliberately not in
`ci/checks/server_playbooks.txt`.

```bash
# Deploy
noetl run automation/agents/ai_os/lifecycle/deploy \
  --runtime local --json

# Verify
noetl run automation/agents/ai_os/lifecycle/status \
  --runtime local --json
```

`verify_reachability` is the post-deploy smoke: it fails unless
`ollama list` inside the Ollama pod lists `ollama.model`. To also run a
one-shot generation against the model in the same step:

```bash
noetl run automation/agents/ai_os/lifecycle/deploy \
  --runtime distributed \
  --payload '{"ollama":{"smoke_chat":true}}' \
  --json
```

### Verify `/api/chat` by hand

Agents call Ollama's native `/api/chat`; this hits the same endpoint
from your terminal:

```bash
kubectl -n noetl port-forward svc/ollama 11434:11434 &
curl -s http://localhost:11434/api/chat -d '{
  "model": "gemma3:4b",
  "stream": false,
  "messages": [{"role": "user", "content": "Reply with OK."}]
}' | jq -r '.message.content'
```

A reply proves the model is pulled and serving. A
`model "..." not found` error means the pulled model and the callers'
model differ (see "Default model" below).

The spike e2e fixture `tests/spike/spike_e2e_test` lives in the e2e repo
and is currently quarantined (known-skip), so it is not a post-deploy check.

## Tear it down

```bash
noetl run automation/agents/ai_os/lifecycle/undeploy \
  --runtime local \
  --payload '{"ollama":{"preserve_data":true}}' \
  --json
```

`preserve_data: true` (default) keeps the PVC so a re-deploy
doesn't have to re-pull multi-GB model files. Set to `false` to
also drop the PVC.

## Workload knobs

### `lifecycle/deploy`

| Path                              | Default                         | What it controls                          |
|-----------------------------------|---------------------------------|-------------------------------------------|
| `namespace`                       | `noetl`                         | namespace for Ollama                      |
| `ollama.image`                    | `ollama/ollama:latest`          | Ollama image tag                          |
| `ollama.storage_size`             | `20Gi`                          | PVC size for the model store              |
| `ollama.storage_class`            | `""` (cluster default)          | StorageClass for the PVC                  |
| `ollama.service_name`             | `ollama`                        | Service name (matches mcp/ollama default) |
| `ollama.service_port`             | `11434`                         | Service port                              |
| `ollama.model`                    | `gemma3:4b`                     | Model to pre-pull (empty to skip)         |
| `ollama.smoke_chat`               | `false`                         | Also run a one-shot generation in smoke   |
| `ollama.cpu_request` / `_limit`   | `500m` / `2`                    | CPU resources                             |
| `ollama.memory_request` / `_limit`| `3Gi` / `5Gi`                   | Memory resources                          |
| `ollama.ready_timeout_seconds`    | `300`                           | wait timeout for pod readiness            |
| `expected_kube_context`           | `kind-noetl`                    | Local-terminal context guard              |

### `runtime` (terminal wrapper)

| Path                    | Default      | What it controls                                  |
|-------------------------|--------------|---------------------------------------------------|
| `verb`                  | `status`     | `deploy` / `undeploy` / `status`                  |
| `namespace`             | `noetl`      | passed through to the lifecycle playbook          |
| `expected_kube_context` | `kind-noetl` | passed through to the lifecycle playbook          |
| `ollama.model`          | `gemma3:4b`  | passed through; overrides `lifecycle/deploy`'s    |

### Default model

`gemma3:4b` is the single default: `lifecycle/deploy`, the `runtime`
wrapper, `mcp/ollama`, troubleshoot (`triage_model`), travel
(`ollama_model`) and `mcp/model_backend.py` (`DEFAULT_MODEL`) all use
it, so the model deploy pulls is the one the callers request.
`automation/agents/mcp/test_default_model.py` fails if they drift. To
change it, change all of them together.

### `lifecycle/undeploy`

| Path                              | Default     | What it controls                                       |
|-----------------------------------|-------------|--------------------------------------------------------|
| `namespace`                       | `noetl`     |                                                        |
| `ollama.preserve_data`            | `true`      | Set to `false` to also delete the model-store PVC      |
| `expected_kube_context`           | `kind-noetl`|                                                        |

### `lifecycle/status`

No knobs beyond `namespace` and `noetl_url`. Read-only.

## Idempotency

All three lifecycle verbs are safe to re-run:

- `deploy` — `kubectl apply` reconciles, `pull_model` skips if the model is already cached.
- `undeploy` — uses `--ignore-not-found` everywhere; running on a
  cluster that's already torn down is a no-op.
- `status` — pure read.

## Optional-dependency contract

The deploy playbook *adds* the AI subsystem to a cluster that didn't
have it. It doesn't change anything about how noetl core runs without
it. If `lifecycle/deploy` fails partway through, noetl core keeps
running — only the AI features won't be available until the deploy
completes successfully.

## See also

- [Self-troubleshoot agent](../troubleshoot/README.md)
- [NoETL-as-AI-OS architecture spike](../../../../ai-meta/sync/issues/2026-05-03-noetl-as-ai-os-architecture-spike.md)

## Migration: ollama-bridge retired (product-fix plan #3)

The ollama-bridge sidecar (`ollama-bridge:8765/jsonrpc`, run by the old
Python Helm chart `automation/helm/noetl` as `python -m
noetl.tools.ollama_bridge`) is gone, and so is that chart. The module it
ran no longer exists, so the bridge could not have been working.

- `lifecycle/deploy` no longer has `enable_bridge`, `wait_bridge_ready`
  or the bridge smoke, and the `bridge.*` workload keys are gone.
- `lifecycle/undeploy` no longer runs a Helm step. `delete_ollama` and
  `preserve_data` behave exactly as before, so the model-store PVC is
  kept by default.
- `automation/agents/mcp/ollama` calls
  `http://ollama.noetl.svc.cluster.local:11434/api/chat` directly. An
  `ollama_endpoint` ending in `/jsonrpc` fails with
  "ollama-bridge retired; set ollama_endpoint to <ollama>/api/chat".
- Troubleshoot (step `ollama_triage`) and `mcp/model_backend.py`
  (transport `ollama_chat`) call Ollama's `/api/chat` directly; there is
  no MCP hop for Ollama.
- Travel: `ollama_bridge_url` is now `ollama_url`. The old key is still
  honoured, but only when it is not a `/jsonrpc` URL.
- If a cluster still has a leftover `ollama-bridge` Deployment/Service
  from the old chart, remove it by hand:
  `kubectl -n noetl delete deployment,service ollama-bridge --ignore-not-found`.
