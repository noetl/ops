"""Tests for the mcp/ollama playbook's python step (native Ollama /api/chat).

Runs the ``code`` block of ``ollama.yaml`` the way the NoETL python tool
does (separate globals/locals, step args injected as locals, ``result`` read
back), against a stub ``/api/chat`` HTTP server on localhost.

Also checks that the troubleshoot playbook's inline backend resolver agrees
with ``model_backend.resolve_model_backend`` for the Ollama default, so the
two copies of that decision can't drift.

    python3 -m unittest discover -s automation/agents/mcp -p 'test_*.py' -v

Needs PyYAML (the repo's ci/checks/validate.py needs it too).
"""

import json
import os
import sys
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, HTTPServer

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from model_backend import resolve_model_backend  # noqa: E402

PLAYBOOK = os.path.join(HERE, "ollama.yaml")
TROUBLESHOOT = os.path.join(HERE, "..", "troubleshoot", "diagnose_execution.yaml")


def _step(path, name):
    with open(path) as fh:
        doc = yaml.safe_load(fh)
    for step in doc["workflow"]:
        if step["step"] == name:
            return doc, step
    raise AssertionError(f"step {name} not found in {path}")


def run_python_step(code, args):
    g = {"__builtins__": __builtins__}
    loc = dict(args)
    exec(compile(code, "<step>", "exec"), g, loc)
    return loc["result"]


class _StubOllama(BaseHTTPRequestHandler):
    # Set per test.
    response_status = 200
    response_body = {}
    received = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).received.append({"path": self.path, "body": body})
        payload = json.dumps(type(self).response_body).encode("utf-8")
        self.send_response(type(self).response_status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):  # silence
        pass


class OllamaPlaybookTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc, step = _step(PLAYBOOK, "ollama_chat_completion")
        cls.code = step["tool"]["code"]
        cls.server = HTTPServer(("127.0.0.1", 0), _StubOllama)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/api/chat"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _StubOllama.response_status = 200
        _StubOllama.response_body = {}
        _StubOllama.received = []

    def _args(self, **over):
        args = {
            "model": "gemma3:4b",
            "messages": [],
            "system": "",
            "temperature": 0.1,
            "method": "tools/call",
            "tool": "chat_completion",
            "arguments": {},
            "ollama_endpoint": self.url,
        }
        args.update(over)
        return args

    def test_default_endpoint_is_native_ollama_chat(self):
        self.assertEqual(
            self.doc["workload"]["ollama_endpoint"],
            "http://ollama.noetl.svc.cluster.local:11434/api/chat",
        )

    def test_payload_shape_and_success_contract(self):
        _StubOllama.response_body = {
            "model": "gemma3:4b",
            "created_at": "2026-12-04T00:00:00Z",
            "message": {"role": "assistant", "content": '  {"category":"auth"}  '},
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 11,
            "eval_count": 7,
            "total_duration": 123456,
        }
        result = run_python_step(self.code, self._args(arguments={
            "model": "gemma2:2b",
            "system": "be terse",
            "temperature": 0.3,
            "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        }))

        self.assertEqual(len(_StubOllama.received), 1)
        sent = _StubOllama.received[0]
        self.assertEqual(sent["path"], "/api/chat")
        self.assertEqual(sent["body"], {
            "model": "gemma2:2b",
            "messages": [
                {"role": "system", "content": "be terse"},
                {"role": "user", "content": "hi"},
            ],
            "stream": False,
            "options": {"temperature": 0.3},
        })

        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["isError"])
        self.assertEqual(result["text"], '{"category":"auth"}')
        self.assertEqual(result["content"], [{"type": "text", "text": '{"category":"auth"}'}])
        usage = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
        self.assertEqual(result["usage"], usage)
        self.assertEqual(
            (result["usage_prompt_tokens"], result["usage_completion_tokens"], result["usage_total_tokens"]),
            (11, 7, 18),
        )
        meta = result["_meta"]
        self.assertEqual(meta["backend"], "ollama")
        self.assertEqual(meta["model"], "gemma2:2b")
        self.assertEqual(meta["endpoint"], self.url)
        self.assertEqual(meta["usage"], usage)
        self.assertEqual(meta["ollama_response"]["prompt_eval_count"], 11)
        self.assertEqual(meta["ollama_response"]["eval_count"], 7)
        self.assertEqual(meta["ollama_response"]["total_duration"], 123456)
        self.assertNotIn("message", meta["ollama_response"])
        # Same top-level keys the bridge-era contract exposed.
        self.assertEqual(
            set(result),
            {"status", "content", "isError", "_meta", "usage", "usage_prompt_tokens",
             "usage_completion_tokens", "usage_total_tokens", "data", "summary", "text"},
        )

    def test_workload_level_inputs_and_default_ping(self):
        _StubOllama.response_body = {"message": {"role": "assistant", "content": "pong"}}
        result = run_python_step(self.code, self._args(temperature="not-a-number"))
        body = _StubOllama.received[0]["body"]
        self.assertEqual(body["messages"], [{"role": "user", "content": "ping"}])
        self.assertEqual(body["options"], {"temperature": 0.1})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["usage"]["total_tokens"], 0)

    def test_empty_assistant_text_yields_unknown_diagnosis(self):
        _StubOllama.response_body = {"message": {"role": "assistant", "content": ""}, "done": True}
        result = run_python_step(self.code, self._args())
        self.assertEqual(json.loads(result["text"])["category"], "unknown")

    def test_ollama_error_body_is_error_envelope(self):
        _StubOllama.response_body = {"error": "model 'nope' not found"}
        result = run_python_step(self.code, self._args(model="nope"))
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["isError"])
        self.assertEqual(result["usage_total_tokens"], 0)
        self.assertIn("not found", result["_meta"]["error"])
        self.assertEqual(json.loads(result["text"])["category"], "tool_error")

    def test_http_error_is_error_envelope(self):
        _StubOllama.response_status = 500
        _StubOllama.response_body = {"error": "boom"}
        result = run_python_step(self.code, self._args())
        self.assertEqual(result["status"], "error")
        self.assertIn("HTTP 500", result["summary"])
        self.assertIn("boom", result["_meta"]["error"])

    def test_unreachable_endpoint_is_error_envelope(self):
        result = run_python_step(self.code, self._args(ollama_endpoint="http://127.0.0.1:1/api/chat"))
        self.assertEqual(result["status"], "error")
        self.assertIn("Ollama MCP call failed", result["summary"])

    def test_bridge_jsonrpc_endpoint_is_rejected_without_a_request(self):
        for ep in (
            "http://ollama-bridge.noetl.svc.cluster.local:8765/jsonrpc",
            self.url.replace("/api/chat", "/jsonrpc/"),
        ):
            result = run_python_step(self.code, self._args(arguments={"ollama_endpoint": ep}))
            self.assertEqual(result["status"], "error")
            self.assertIn("ollama-bridge retired", result["summary"])
            self.assertIn("/api/chat", result["summary"])
        self.assertEqual(_StubOllama.received, [], "no request may be sent to a /jsonrpc endpoint")

    def test_missing_endpoint(self):
        result = run_python_step(self.code, self._args(ollama_endpoint=""))
        self.assertEqual(result["status"], "error")
        self.assertIn("ollama_endpoint", result["summary"])


class TroubleshootResolverAgrees(unittest.TestCase):
    """The troubleshoot playbook's inline resolver and model_backend must
    pick the same Ollama route."""

    NOETL_URL = "http://noetl-server.noetl.svc.cluster.local:8082"

    def _inline(self, **over):
        _, step = _step(TROUBLESHOOT, "resolve_triage_backend")
        args = {
            "triage_mcp_server": "",
            "triage_model": "",
            "triage_mcp_endpoint": "",
            "triage_mcp_tool": "",
            "triage_vertex_project": "",
            "noetl_url": self.NOETL_URL,
        }
        args.update(over)
        return run_python_step(step["tool"]["code"], args)

    def test_default_is_direct_ollama_chat(self):
        got = self._inline()
        self.assertEqual(got["server"], "mcp/ollama")
        self.assertEqual(got["endpoint"], "http://ollama.noetl.svc.cluster.local:11434/api/chat")
        self.assertEqual(got["transport"], "ollama_chat")
        self.assertEqual(got["source_hint"], "ollama")
        self.assertNotIn("/api/mcp", got["endpoint"])

    def test_matches_model_backend(self):
        cases = [
            {"triage_mcp_server": s, "triage_mcp_endpoint": e}
            for s in ("", "mcp/ollama", "mcp/vertex-ai", "mcp/vertex-ai-stub", "mcp/custom")
            for e in ("", "http://override/x")
        ]
        for case in cases:
            inline = self._inline(**case)
            mod = resolve_model_backend(
                server=case["triage_mcp_server"], endpoint=case["triage_mcp_endpoint"],
                noetl_url=self.NOETL_URL, env={},
            )
            for k in ("server", "endpoint", "tool", "transport", "model", "source_hint"):
                self.assertEqual(inline[k], mod[k], f"{k} for {case!r}")

    def test_transport_routes_to_the_matching_step(self):
        doc, step = _step(TROUBLESHOOT, "resolve_triage_backend")
        arcs = step["next"]["arcs"]
        self.assertEqual(step["next"]["spec"]["mode"], "exclusive")
        # Real Vertex first (it carries the project), then every other MCP backend.
        self.assertEqual(arcs[0]["step"], "vertex_triage")
        self.assertEqual(arcs[1]["step"], "mcp_triage")
        self.assertIn("transport == 'mcp'", arcs[1]["when"])
        self.assertEqual(arcs[-1], {"step": "ollama_triage"})
        steps = {st["step"]: st for st in doc["workflow"]}
        self.assertEqual(steps["ollama_triage"]["tool"]["kind"], "python")
        self.assertEqual(steps["mcp_triage"]["tool"]["kind"], "mcp")
        _, parse = _step(TROUBLESHOOT, "parse_ollama_response")
        triage_arg = parse["tool"]["args"]["triage"]
        self.assertIn("ollama_triage", triage_arg)
        self.assertIn("mcp_triage", triage_arg)
        self.assertIn("vertex_triage", triage_arg)


class _FakeResp:
    def __init__(self, body):
        self._b = json.dumps(body).encode("utf-8")

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TroubleshootDirectOllamaStep(unittest.TestCase):
    """Step ollama_triage POSTs to Ollama /api/chat itself (no MCP hop)."""

    @classmethod
    def setUpClass(cls):
        _, step = _step(TROUBLESHOOT, "ollama_triage")
        cls.code = step["tool"]["code"]
        cls.system = step["tool"]["args"]["system"]

    def _run(self, endpoint="http://ollama.noetl.svc.cluster.local:11434/api/chat", reply=None, raises=None):
        sent = []

        def fake_urlopen(req, timeout=None):
            sent.append({"url": req.full_url, "body": json.loads(req.data.decode("utf-8"))})
            if raises:
                raise raises
            return _FakeResp(reply)

        args = {"endpoint": endpoint, "model": "gemma3:4b", "temperature": 0.1,
                "user_content": '{"failed_step":"x"}', "system": self.system}
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            return run_python_step(self.code, args), sent

    def test_payload_and_envelope(self):
        result, sent = self._run(reply={
            "model": "gemma3:4b",
            "message": {"role": "assistant", "content": ' {"category":"auth","confidence":0.9} '},
            "done": True, "prompt_eval_count": 5, "eval_count": 3,
        })
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["url"], "http://ollama.noetl.svc.cluster.local:11434/api/chat")
        body = sent[0]["body"]
        self.assertEqual(body["model"], "gemma3:4b")
        self.assertFalse(body["stream"])
        self.assertEqual(body["options"], {"temperature": 0.1})
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        self.assertEqual(body["messages"][1]["content"], '{"failed_step":"x"}')
        self.assertEqual(result["content"][0]["text"], '{"category":"auth","confidence":0.9}')
        self.assertFalse(result["isError"])
        self.assertEqual(result["_meta"]["usage"], {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8})

    def test_bridge_endpoint_rejected_without_request(self):
        result, sent = self._run(endpoint="http://ollama-bridge.noetl.svc.cluster.local:8765/jsonrpc")
        self.assertEqual(sent, [])
        self.assertTrue(result["isError"])
        self.assertIn("ollama-bridge retired", result["_meta"]["error"])
        self.assertEqual(result["content"][0]["text"], "")

    def test_unreachable_yields_empty_text_and_error(self):
        result, _ = self._run(raises=OSError("connection refused"))
        self.assertTrue(result["isError"])
        self.assertIn("connection refused", result["_meta"]["error"])
        self.assertEqual(result["content"][0]["text"], "")


class TroubleshootParsesRealMcpEnvelope(unittest.TestCase):
    """parse_ollama_response against the envelope the Rust MCP server emits
    (handlers/mcp_server.rs tool_result / finished_result): content[0].text
    is the selected step value serialised, structuredContent the object,
    _meta has "noetl/execution_id" and "noetl/status"."""

    NOETL_URL = "http://noetl.test:8082"
    DIAG = {"category": "auth", "confidence": 0.92, "root_cause": "bad token",
            "suggested_action": "rotate", "user_message": "Login failed."}

    @classmethod
    def setUpClass(cls):
        _, step = _step(TROUBLESHOOT, "parse_ollama_response")
        cls.code = (step["tool"]["code"]
                    .replace("{{ workload.noetl_url }}", cls.NOETL_URL)
                    .replace("{{ resolve_triage_backend.model }}", "gemini-2.5-flash")
                    .replace("{{ resolve_triage_backend.source_hint }}", "vertex-ai"))

    def _parse(self, triage, child_doc=None):
        calls = []

        def fake_urlopen(url, timeout=None):
            calls.append(url)
            if child_doc is None:
                raise AssertionError("unexpected child fetch")
            return _FakeResp(child_doc)

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            return run_python_step(self.code, {"triage": triage}), calls

    def test_structured_content_with_text_is_unwrapped(self):
        selected = {"status": "ok", "text": json.dumps(self.DIAG),
                    "_meta": {"backend": "vertex-ai", "usage": {"total_tokens": 9}}}
        envelope = {
            "content": [{"type": "text", "text": json.dumps(selected)}],
            "isError": False,
            "_meta": {"noetl/execution_id": "123456789012345678", "noetl/status": "COMPLETED"},
            "structuredContent": selected,
        }
        result, calls = self._parse(envelope)
        self.assertEqual(calls, [])
        self.assertEqual(result["category"], "auth")
        self.assertAlmostEqual(result["confidence"], 0.92)
        self.assertEqual(result["_meta"]["noetl/execution_id"], "123456789012345678")
        self.assertEqual(result["_meta"]["usage"], {"total_tokens": 9})

    def test_server_execution_id_key_triggers_child_fetch(self):
        # Selected value without a usable text (e.g. the terminal noop step):
        # fall back to the child execution's generation step.
        envelope = {
            "content": [{"type": "text", "text": '{"status":"ok"}'}],
            "isError": False,
            "_meta": {"noetl/execution_id": "42", "noetl/status": "COMPLETED"},
            "structuredContent": {"status": "ok"},
        }
        child = {"events": [{
            "node_name": "vertex_generate_content", "event_type": "call.done",
            "result": {"context": {"text": json.dumps(self.DIAG), "usage": {"total_tokens": 7}}},
        }]}
        result, calls = self._parse(envelope, child_doc=child)
        self.assertEqual(calls, [self.NOETL_URL + "/api/executions/42"])
        self.assertEqual(result["category"], "auth")
        self.assertEqual(result["_meta"]["usage"], {"total_tokens": 7})

    def test_direct_ollama_envelope(self):
        envelope = {"status": "ok", "content": [{"type": "text", "text": json.dumps(self.DIAG)}],
                    "isError": False, "_meta": {"backend": "ollama"}}
        result, calls = self._parse(envelope)
        self.assertEqual(calls, [])
        self.assertEqual(result["category"], "auth")

    def test_direct_ollama_failure_forces_escalation(self):
        envelope = {"status": "ok", "content": [{"type": "text", "text": ""}],
                    "isError": True, "_meta": {"backend": "ollama", "error": "down"}}
        result, _ = self._parse(envelope)
        self.assertEqual(result["confidence"], 0.0)
        self.assertEqual(result["category"], "unknown")


if __name__ == "__main__":
    unittest.main(verbosity=2)
