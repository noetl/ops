# Self-troubleshoot agent

NoETL-as-AI-OS Gap 4 — composes Gaps 1+2+3+5 into a self-troubleshoot
playbook that diagnoses failed executions cheap-first via local
Ollama, escalating to OpenAI only when the local model's confidence
is below a configurable threshold.

## Layout

```
automation/agents/troubleshoot/
  diagnose_execution.yaml   # main flow (fetch → triage → escalate → persist)
  runtime.yaml              # terminal-facing wrapper (calls diagnose_execution as agent)
```

## Flow

```
fetch_events ──→ extract_failure_signal ──→ ollama_triage
                                                   │
                                          parse_ollama_response
                                                   │
                          ┌────────── high confidence ──────────┐
                          │                                      │
                  persist_diagnosis                              │
                          │                                      │
                       (end)                                     │
                                                                 │
                          ┌──── low confidence ─────────────────┘
                          │
                   escalate_openai
                          │
                  parse_openai_response
                          │
                  persist_diagnosis
                          │
                       (end)
```

## Workload knobs

| key                    | default                                            | what it controls                       |
|------------------------|----------------------------------------------------|----------------------------------------|
| `execution_id`         | `""` (required)                                    | which failed execution to diagnose     |
| `noetl_url`            | `http://noetl-server.noetl.svc.cluster.local:8080` | NoETL API base (for fetching events)   |
| `triage_model`         | `gemma3:4b`                                        | triage model for first-pass diagnosis  |
| `triage_mcp_server`    | `mcp/ollama`                                       | catalog path of the triage MCP backend |
| `triage_mcp_endpoint`  | Ollama: `http://ollama.noetl.svc.cluster.local:11434/api/chat` | Ollama `/api/chat` URL, or the MCP endpoint of a non-Ollama backend |
| `triage_mcp_tool`      | `chat_completion` (MCP backends)                   | MCP tool name on a non-Ollama backend  |
| `triage_vertex_project`| `""` (falls back to the worker's `GOOGLE_CLOUD_PROJECT`) | GCP project for `mcp/vertex-ai` only |
| `confidence_threshold` | `0.7`                                              | escalate when local confidence < this  |
| `escalate_to`          | `openai`                                           | `openai` / `claude` / `none`           |
| `openai_credential`    | `openai_token`                                     | keychain entry for OpenAI API key      |
| `openai_model`         | `gpt-4o-mini`                                      | OpenAI model for escalation            |

Migration history: workload backend knobs were simplified in v2.36.0
after noetl#418 made canonical `triage_*` forwarding generic. Use
`triage_model` and `triage_mcp_server` for both local Ollama and cloud
MCP backends; the real Vertex backend (`mcp/vertex-ai`) also takes
`triage_vertex_project` (see "Prerequisites" below).

## Output shape

The playbook returns a structured envelope that the GUI's run-dialog
extractor + MCP clients both understand:

```json
{
  "status": "ok",
  "diagnosis": {
    "execution_id": "619156384600293663",
    "category": "transient_5xx",
    "confidence": 0.82,
    "root_cause": "Amadeus sandbox returned HTTP 500 on a well-formed query",
    "suggested_action": "Retry; if persistent, check api.amadeus.com status page",
    "source": "ollama",
    "escalated": false
  },
  "summary": "Amadeus sandbox is temporarily unavailable; retry shortly.",
  "text": "Amadeus sandbox is temporarily unavailable; retry shortly.",
  "user_message": "Amadeus sandbox is temporarily unavailable; retry shortly."
}
```

## Cost / latency profile

```
most failures (HTTP 5xx, timeouts, known patterns):
  Ollama only — ~200ms, $0.00

novel / interesting failures:
  Ollama + OpenAI escalation — ~3s, ~$0.01
```

vs. "OpenAI for every failure" which is ~3s and ~$0.01 *per call*
regardless of whether the failure is novel. At fleet error volumes
(O(thousands) per day) this is the difference between $0/day and
~$30/day in inference spend.

## How to register

```bash
noetl catalog register --type playbook \
  repos/ops/automation/agents/troubleshoot/diagnose_execution.yaml

noetl catalog register --type playbook \
  repos/ops/automation/agents/troubleshoot/runtime.yaml
```

After both register, the runtime agent is callable from the GUI's
terminal as:

```
troubleshoot diagnose <execution_id>
```

Or programmatically as `tool: agent framework=noetl entrypoint:
automation/agents/troubleshoot/runtime` from any peer playbook.

The usual way to run it is still the runtime agent or
`noetl execute playbook automation/agents/troubleshoot/diagnose_execution`.
Playbook-as-MCP is `POST /api/mcp` (JSON-RPC 2.0, one body), mounted only
when the server has `NOETL_MCP_SERVER=true`, and only for playbooks that
opt in with `metadata.expose.mcp`. The Vertex triage backends
(`vertex-ai`, `vertex-ai-stub`) do that; this diagnose playbook does not,
so Cursor / Claude Desktop should not be pointed at a `/api/mcp/playbook/...`
URL — that route was removed.

## Prerequisites

- The default backend (`triage_mcp_server: mcp/ollama`) is called directly:
  step `ollama_triage` POSTs to Ollama's native `/api/chat`
  (`http://ollama.noetl.svc.cluster.local:11434/api/chat` by default). No MCP
  hop and no catalog registration is needed for it.
- Non-Ollama backends go through `kind: mcp` steps, which need the `kind: mcp`
  tool enabled on the worker: `mcp/vertex-ai` through step `vertex_triage`, and
  `mcp/vertex-ai-stub` or a custom server with an explicit
  `triage_mcp_endpoint` through step `mcp_triage`.
- Vertex project and model. `vertex_triage` sends `vertex_project` from
  `triage_vertex_project` (workload, also forwarded by `runtime.yaml`), else the
  worker's `GOOGLE_CLOUD_PROJECT`; with neither, the Vertex playbook returns its
  explicit "missing vertex project" diagnosis. The Ollama default
  `triage_model: gemma3:4b` is never sent to Vertex (the model is left empty so
  the Vertex playbook uses its own `vertex_model`); set `triage_model` to a
  Gemini model to override. An explicit `triage_model: gemma3:4b` on a Vertex
  backend is treated the same as the default (blanked), since it is never a
  valid Vertex model. Setting `GOOGLE_CLOUD_PROJECT` on the worker needs
  a deployment change outside this repo; the workload field does not.
- An Ollama server in the cluster: `automation/agents/ai_os/lifecycle/deploy.yaml`
  deploys it with kubectl.
- The old ollama-bridge JSON-RPC sidecar (`ollama-bridge:8765/jsonrpc`, tool
  `chat`) is retired (product-fix plan #3). If you override `triage_mcp_endpoint` for
  Ollama, point it at `<ollama>/api/chat`. A `/jsonrpc` URL is rejected without
  a request (empty triage, so the run escalates or reports `unknown`).
- A model pulled locally when using the Ollama backend (`ollama pull gemma3:4b`)
- For escalation: `openai_token` in the keychain
