"""The triage parser must read a playbook backend's reply as POST /api/mcp
returns it, and the Vertex backends must be callable through that route.

Run: python3 -B -m unittest automation.agents.troubleshoot.test_vertex_mcp_envelope -v
"""
import json
import re
import unittest
from pathlib import Path

from yaml import safe_load

ROOT = Path(__file__).resolve().parents[1]
DIAG = ROOT / "troubleshoot" / "diagnose_execution.yaml"
VERTEX = ROOT / "mcp" / "vertex-ai.yaml"
STUB = ROOT / "mcp" / "vertex-ai-stub.yaml"


def _doc(path):
    return safe_load(path.read_text())


def _step(doc, name):
    return next(s for s in doc["workflow"] if s.get("step") == name)


def _render(code, values):
    """Substitute `{{ a.b }}` with values[a.b] (enough for these two steps)."""
    return re.sub(r"\{\{\s*([\w.]+)\s*\}\}", lambda m: str(values.get(m.group(1), "")), code)


def _run_parser(triage, source_hint="vertex-ai"):
    code = _render(
        _step(_doc(DIAG), "parse_ollama_response")["tool"]["code"],
        {
            "workload.noetl_url": "http://noetl.invalid",
            "resolve_triage_backend.source_hint": source_hint,
            "resolve_triage_backend.model": "m",
        },
    )
    ns = {"triage": triage}
    exec(code, ns)
    return ns["result"]


DIAGNOSIS = {
    "category": "auth",
    "confidence": 0.9,
    "root_cause": "token expired",
    "suggested_action": "rotate it",
    "user_message": "Sign in again.",
}


def _mcp_result(step_payload):
    """What POST /api/mcp returns for a tool call (server tool_result())."""
    return {
        "content": [{"type": "text", "text": json.dumps(step_payload)}],
        "isError": False,
        "_meta": {"noetl_execution_id": None},
        "structuredContent": step_payload,
    }


class EnvelopeUnwrap(unittest.TestCase):
    def test_stub_payload_wrapped_by_api_mcp(self):
        payload = {
            "status": "ok",
            "content": [{"type": "text", "text": json.dumps(DIAGNOSIS)}],
            "text": json.dumps(DIAGNOSIS),
            "data": {"diagnosis": DIAGNOSIS, "_meta": {"backend": "vertex-ai-stub"}},
            "_meta": {"backend": "vertex-ai-stub", "usage": {"total_tokens": 3}},
        }
        r = _run_parser(_mcp_result(payload), "vertex-stub")
        self.assertEqual(r["confidence"], 0.9)
        self.assertEqual(r["category"], "auth")
        self.assertEqual(r["_meta"]["usage"], {"total_tokens": 3})
        self.assertIsNone(r["parse_error"])

    def test_vertex_payload_whose_text_is_fenced_model_output(self):
        fenced = "```json\n" + json.dumps(DIAGNOSIS) + "\n```"
        payload = {
            "status": "ok",
            "content": [{"type": "text", "text": fenced}],
            "text": fenced,
            "_meta": {"backend": "vertex-ai", "usage": {"total_tokens": 7}},
        }
        r = _run_parser(_mcp_result(payload))
        self.assertEqual(r["confidence"], 0.9)
        self.assertEqual(r["root_cause"], "token expired")
        self.assertEqual(r["_meta"]["usage"], {"total_tokens": 7})

    def test_bare_diagnosis_from_ollama_is_unchanged(self):
        triage = {"content": [{"type": "text", "text": json.dumps(DIAGNOSIS)}]}
        r = _run_parser(triage, "ollama")
        self.assertEqual(r["confidence"], 0.9)

    def test_unparseable_reply_still_escalates(self):
        r = _run_parser({"content": [{"type": "text", "text": "no json here"}]}, "ollama")
        self.assertEqual(r["confidence"], 0.0)
        self.assertIsNotNone(r["parse_error"])


class BackendsAreCallableThroughApiMcp(unittest.TestCase):
    def test_both_backends_have_a_start_step_and_expose_mcp(self):
        for path in (VERTEX, STUB):
            doc = _doc(path)
            names = [s["step"] for s in doc["workflow"]]
            self.assertIn("start", names, path.name)
            self.assertEqual(names[0], "start", path.name)
            mcp = doc["metadata"]["expose"]["mcp"]
            self.assertIn(mcp["result_step"], names, path.name)
            start = _step(doc, "start")
            self.assertEqual(start["next"]["arcs"][0]["step"], names[1], path.name)

    def test_every_backend_gets_exactly_the_arguments_its_schema_declares(self):
        """The server rejects undeclared tool arguments. `mcp_triage` is the
        step every MCP backend (Vertex, stub) is called through; Ollama is
        called directly by `ollama_triage` and never sees these. The Vertex
        project comes from the playbook's workload or the worker's
        GOOGLE_CLOUD_PROJECT, not from this caller."""
        sent = set(_step(_doc(DIAG), "mcp_triage")["tool"]["arguments"])
        self.assertEqual(sent, {"model", "temperature", "system", "messages"})
        for path in (VERTEX, STUB):
            declared = set(_doc(path)["metadata"]["expose"]["mcp"]["input_schema"]["properties"])
            self.assertLessEqual(sent, declared, path.name)

    def test_vertex_region_default_is_not_overridden_by_the_caller(self):
        self.assertEqual(_doc(VERTEX)["workload"]["vertex_region"], "global")
        self.assertNotIn("vertex_region", _step(_doc(DIAG), "mcp_triage")["tool"]["arguments"])


if __name__ == "__main__":
    unittest.main()
