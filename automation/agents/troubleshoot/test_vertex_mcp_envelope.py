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


def _run_resolver(env=None, **over):
    """Run the inline resolve_triage_backend step the way the worker does."""
    import os
    args = {
        "triage_mcp_server": "mcp/vertex-ai",
        "triage_model": "gemma3:4b",
        "triage_mcp_endpoint": "",
        "triage_mcp_tool": "",
        "triage_vertex_project": "",
        "noetl_url": "http://noetl.invalid:8082",
    }
    args.update(over)
    code = _step(_doc(DIAG), "resolve_triage_backend")["tool"]["code"]
    saved = {k: os.environ.get(k) for k in (env or {})}
    saved.setdefault("GOOGLE_CLOUD_PROJECT", os.environ.get("GOOGLE_CLOUD_PROJECT"))
    try:
        os.environ.pop("GOOGLE_CLOUD_PROJECT", None)
        os.environ.update(env or {})
        ns = dict(args)
        exec(code, ns)
        return ns["result"]
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class VertexProjectAndModel(unittest.TestCase):
    def test_vertex_never_gets_the_ollama_default_model(self):
        r = _run_resolver()
        self.assertEqual(r["model"], "")
        self.assertEqual(r["source_hint"], "vertex-ai")
        stub = _run_resolver(triage_mcp_server="mcp/vertex-ai-stub")
        self.assertEqual(stub["model"], "")

    def test_explicit_gemini_model_is_honoured(self):
        self.assertEqual(_run_resolver(triage_model="gemini-2.5-pro")["model"], "gemini-2.5-pro")

    def test_ollama_default_model_is_unchanged(self):
        r = _run_resolver(triage_mcp_server="mcp/ollama")
        self.assertEqual(r["model"], "gemma3:4b")
        self.assertEqual(r["transport"], "ollama_chat")
        self.assertEqual(r["vertex_project"], "")

    def test_project_comes_from_the_workload_then_the_worker_env(self):
        self.assertEqual(_run_resolver(triage_vertex_project=" proj-a ")["vertex_project"], "proj-a")
        self.assertEqual(
            _run_resolver(triage_vertex_project="proj-a", env={"GOOGLE_CLOUD_PROJECT": "proj-env"})["vertex_project"],
            "proj-a",
        )
        self.assertEqual(
            _run_resolver(env={"GOOGLE_CLOUD_PROJECT": "proj-env"})["vertex_project"], "proj-env"
        )
        self.assertEqual(_run_resolver()["vertex_project"], "")

    def test_other_backends_never_carry_a_project(self):
        for server in ("mcp/vertex-ai-stub", "mcp/ollama"):
            r = _run_resolver(triage_mcp_server=server, triage_vertex_project="proj-a")
            self.assertEqual(r["vertex_project"], "", server)

    def test_vertex_is_routed_to_the_project_step_and_nothing_else_is(self):
        arcs = _step(_doc(DIAG), "resolve_triage_backend")["next"]["arcs"]
        self.assertEqual(arcs[0]["step"], "vertex_triage")
        self.assertIn("source_hint == 'vertex-ai'", arcs[0]["when"])
        self.assertEqual([a["step"] for a in arcs], ["vertex_triage", "mcp_triage", "ollama_triage"])

    def test_vertex_step_sends_the_project_and_only_that_extra_argument(self):
        doc = _doc(DIAG)
        generic = _step(doc, "mcp_triage")["tool"]["arguments"]
        vertex = _step(doc, "vertex_triage")["tool"]["arguments"]
        self.assertEqual(set(vertex) - set(generic), {"vertex_project"})
        self.assertEqual(set(generic) - set(vertex), set())
        # same prompt and message shape: the two steps must not drift
        for key in ("system", "messages", "temperature", "model"):
            self.assertEqual(vertex[key], generic[key], key)
        declared = set(_doc(VERTEX)["metadata"]["expose"]["mcp"]["input_schema"]["properties"])
        self.assertLessEqual(set(vertex), declared)
        # the stub does not declare it, which is why the stub is not routed here
        stub_declared = set(_doc(STUB)["metadata"]["expose"]["mcp"]["input_schema"]["properties"])
        self.assertNotIn("vertex_project", stub_declared)
        self.assertEqual(vertex["vertex_project"], "{{ resolve_triage_backend.vertex_project }}")
        self.assertEqual(_step(doc, "vertex_triage")["next"], _step(doc, "mcp_triage")["next"])
        self.assertEqual(_step(doc, "vertex_triage")["tool"]["kind"], "mcp")
        # parse_ollama_response must read whichever triage step ran
        triage_arg = _step(doc, "parse_ollama_response")["tool"]["args"]["triage"]
        for name in ("ollama_triage", "vertex_triage", "mcp_triage"):
            self.assertIn(name, triage_arg)

    def test_workload_and_wrapper_forward_the_project(self):
        diag = _doc(DIAG)
        self.assertEqual(diag["workload"]["triage_vertex_project"], "")
        args = _step(diag, "resolve_triage_backend")["tool"]["args"]
        self.assertEqual(args["triage_vertex_project"], "{{ workload.triage_vertex_project }}")
        wrapper = _doc(ROOT / "troubleshoot" / "runtime.yaml")
        self.assertEqual(wrapper["workload"]["triage_vertex_project"], "")
        payload = _step(wrapper, "dispatch_diagnose")["tool"]["payload"]
        self.assertEqual(payload["triage_vertex_project"], "{{ workload.triage_vertex_project }}")


def _engine_value(template, ctx):
    """What the NoETL template engine hands the MCP tool for one argument
    value: a lone `{{ a.b }}` renders to text, then an empty string / "null" /
    "None" becomes JSON null and numbers/bools keep their type
    (orchestrate-core/src/template.rs). Enough for this playbook."""
    m = re.fullmatch(r"\s*\{\{\s*([\w.]+)\s*\}\}\s*", template) if isinstance(template, str) else None
    if not m:
        return template
    raw = ctx
    for part in m.group(1).split("."):
        raw = raw[part]
    text = str(raw).strip()
    if text in ("", "null", "None"):
        return None
    return raw


def _check_arguments(schema, args):
    """Port of server/src/handlers/mcp_server.rs check_arguments."""
    props = schema.get("properties", {})
    for key, value in args.items():
        if key not in props:
            return f"argument `{key}` is not declared in the tool's input_schema"
        ty = props[key].get("type")
        if isinstance(ty, str):  # the server only checks a single `type` string
            ok = {
                "string": isinstance(value, str),
                "array": isinstance(value, list),
                "number": isinstance(value, (int, float)) and not isinstance(value, bool),
            }.get(ty, True)
            if not ok:
                return f"argument `{key}` must be of type `{ty}`"
    return None


class RenderedArgumentsPassTheMcpSchema(unittest.TestCase):
    """The resolver deliberately emits an empty model / project. The template
    engine renders those as JSON null, which the MCP server type-checks against
    the tool's input_schema, so the schema has to accept them."""

    def _check(self, step_name, server, path, **resolver_over):
        resolved = _run_resolver(triage_mcp_server=server, **resolver_over)
        step = _step(_doc(DIAG), step_name)["tool"]["arguments"]
        ctx = {"resolve_triage_backend": resolved, "extract_failure_signal": {"summary": "x"}}
        args = {
            k: _engine_value(v, ctx) for k, v in step.items() if k not in ("messages", "system", "temperature")
        }
        args.update(messages=[{"role": "user", "content": "x"}], system="s", temperature=0.1)
        schema = _doc(path)["metadata"]["expose"]["mcp"]["input_schema"]
        self.assertIsNone(_check_arguments(schema, args), (server, args))
        return args

    def test_real_vertex_default_model_and_project_set(self):
        args = self._check("vertex_triage", "mcp/vertex-ai", VERTEX, triage_vertex_project="proj-a")
        self.assertIsNone(args["model"])
        self.assertEqual(args["vertex_project"], "proj-a")

    def test_real_vertex_missing_project_still_reaches_the_playbook(self):
        args = self._check("vertex_triage", "mcp/vertex-ai", VERTEX)
        self.assertIsNone(args["vertex_project"])
        self.assertIsNone(args["model"])

    def test_real_vertex_explicit_model(self):
        args = self._check("vertex_triage", "mcp/vertex-ai", VERTEX, triage_model="gemini-2.5-pro")
        self.assertEqual(args["model"], "gemini-2.5-pro")

    def test_stub_default_model(self):
        args = self._check("mcp_triage", "mcp/vertex-ai-stub", STUB)
        self.assertIsNone(args["model"])

    def test_the_checker_would_reject_null_for_a_plain_string_type(self):
        self.assertIn("must be of type", _check_arguments({"properties": {"model": {"type": "string"}}}, {"model": None}))

    def test_playbooks_treat_null_as_use_the_default(self):
        r = _run_backend(VERTEX, "vertex_generate_content", model=None, vertex_project=None)
        self.assertEqual(r["_meta"]["error"], "missing_vertex_project")
        self.assertEqual(r["_meta"]["model"], "gemini-3.8-flash")
        r = _run_backend(STUB, "canned_chat_completion", model=None)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["_meta"]["model"], "gemini-2.0-flash")

    def test_parser_reports_the_model_the_backend_actually_used(self):
        payload = {
            "status": "ok",
            "content": [{"type": "text", "text": json.dumps(DIAGNOSIS)}],
            "text": json.dumps(DIAGNOSIS),
            "_meta": {"backend": "vertex-ai", "model": "gemini-3.8-flash", "usage": {"total_tokens": 7}},
        }
        r = _run_parser(_mcp_result(payload))
        self.assertEqual(r["model"], "gemini-3.8-flash")
        self.assertEqual(r["_meta"]["ollama_response"]["model"], "gemini-3.8-flash")


def _run_backend(path, step_name, **args):
    """Run a backend playbook's inline python step with the given tool
    arguments (other workload values at their defaults), no network: every
    case here stops before the Vertex call (bad type or missing project)."""
    import os
    doc = _doc(path)
    ns = dict(doc["workload"])
    ns.update(args)
    saved = os.environ.pop("GOOGLE_CLOUD_PROJECT", None)
    try:
        exec(_step(doc, step_name)["tool"]["code"], ns)
    finally:
        if saved is not None:
            os.environ["GOOGLE_CLOUD_PROJECT"] = saved
    return ns["result"]


BAD_VALUES = ({"a": 1}, ["gemini-2.5-pro"], True, 42, 1.5)


class NullableArgumentsAreTypeCheckedInThePlaybook(unittest.TestCase):
    """The server (v4.1.3) does not type-check a list-valued schema `type`,
    so the playbooks reject anything that is not a string or null."""

    def _assert_rejected(self, r, field, backend):
        self.assertEqual(r["status"], "error")
        self.assertTrue(r["isError"])
        self.assertEqual(r["_meta"]["error"], "invalid_argument_type")
        diag = r["data"]["diagnosis"]
        self.assertEqual(diag["category"], "bad_request")
        self.assertIn(f"{field} must be a string or null", diag["root_cause"])
        self.assertTrue(diag["root_cause"].startswith(backend))

    def test_vertex_rejects_non_string_model_and_project(self):
        for field in ("model", "vertex_project"):
            for bad in BAD_VALUES:
                other = {"vertex_project": "proj-a"} if field == "model" else {}
                r = _run_backend(VERTEX, "vertex_generate_content", **{field: bad}, **other)
                self._assert_rejected(r, field, "mcp/vertex-ai")
                # never echoes the arbitrary value back
                self.assertNotIn(repr(bad), json.dumps(r["data"]["diagnosis"]), (field, bad))

    def test_vertex_reports_both_bad_fields(self):
        r = _run_backend(VERTEX, "vertex_generate_content", model=7, vertex_project=[])
        self.assertIn("model, vertex_project must be", r["data"]["diagnosis"]["root_cause"])

    def test_vertex_accepts_null_empty_and_string(self):
        for model in (None, "", "gemini-2.5-pro"):
            for project in (None, ""):
                r = _run_backend(VERTEX, "vertex_generate_content", model=model, vertex_project=project)
                # passed the type check and stopped at the missing-project diagnosis
                self.assertEqual(r["_meta"]["error"], "missing_vertex_project", (model, project))
                self.assertEqual(r["_meta"]["model"], model or "gemini-3.8-flash")

    def test_stub_rejects_non_string_model(self):
        for bad in BAD_VALUES:
            r = _run_backend(STUB, "canned_chat_completion", model=bad)
            self._assert_rejected(r, "model", "mcp/vertex-ai-stub")

    def test_stub_accepts_null_empty_and_string(self):
        for model in (None, "", "gemini-2.5-pro"):
            r = _run_backend(STUB, "canned_chat_completion", model=model)
            self.assertEqual(r["status"], "ok", model)
            self.assertEqual(r["_meta"]["model"], model or "gemini-2.0-flash")


if __name__ == "__main__":
    unittest.main()
