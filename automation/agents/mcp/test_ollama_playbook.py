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
            "noetl_url": self.NOETL_URL,
        }
        args.update(over)
        return run_python_step(step["tool"]["code"], args)

    def test_default_is_ollama_playbook_mcp_route(self):
        got = self._inline()
        self.assertEqual(got["server"], "mcp/ollama")
        self.assertEqual(
            got["endpoint"],
            self.NOETL_URL + "/api/mcp/playbook/automation/agents/mcp/ollama/jsonrpc",
        )
        self.assertEqual(got["tool"], "chat_completion")
        self.assertEqual(got["source_hint"], "ollama")

    def test_matches_model_backend(self):
        for server in ("", "mcp/ollama", "mcp/vertex-ai", "mcp/vertex-ai-stub"):
            inline = self._inline(triage_mcp_server=server)
            mod = resolve_model_backend(server=server, noetl_url=self.NOETL_URL, env={})
            for k in ("server", "endpoint", "tool", "model", "source_hint"):
                self.assertEqual(inline[k], mod[k], f"{k} for server={server!r}")

    def test_child_unwrap_accepts_ollama_step(self):
        _, step = _step(TROUBLESHOOT, "parse_ollama_response")
        self.assertIn('"ollama_chat_completion"', step["tool"]["code"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
