"""The Ollama default model must be the same everywhere.

lifecycle/deploy pulls ``workload.ollama.model`` and the ai_os runtime
wrapper overrides it; the direct Ollama callers (mcp/ollama, troubleshoot,
travel, model_backend) request their own default. If the two sides drift, a
fresh ``ai-os deploy`` passes its smoke but every default call fails with
"model not found". This test pins them all to one value.

    python3 -m unittest discover -s automation/agents/mcp -p 'test_*.py' -v

Needs PyYAML.
"""

import os
import re
import sys
import unittest

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
AGENTS = os.path.dirname(HERE)
sys.path.insert(0, HERE)

from model_backend import DEFAULT_MODEL  # noqa: E402


def _load(*parts):
    with open(os.path.join(AGENTS, *parts)) as fh:
        return yaml.safe_load(fh)


def _step_code(doc, name):
    for step in doc["workflow"]:
        if step["step"] == name:
            return step["tool"]["code"]
    raise AssertionError(f"step {name!r} not found")


class DefaultModelAgreementTest(unittest.TestCase):
    def test_lifecycle_deploy_default(self):
        doc = _load("ai_os", "lifecycle", "deploy.yaml")
        self.assertEqual(doc["workload"]["ollama"]["model"], DEFAULT_MODEL)

    def test_ai_os_runtime_wrapper_default(self):
        doc = _load("ai_os", "runtime.yaml")
        self.assertEqual(doc["workload"]["ollama"]["model"], DEFAULT_MODEL)

    def test_ai_os_runtime_wrapper_passes_model_through(self):
        doc = _load("ai_os", "runtime.yaml")
        step = next(s for s in doc["workflow"] if s.get("step") == "dispatch_lifecycle")
        payload = step["tool"]["payload"]
        self.assertEqual(payload["ollama"]["model"], "{{ workload.ollama.model }}")

    def test_mcp_ollama_default(self):
        doc = _load("mcp", "ollama.yaml")
        self.assertEqual(doc["workload"]["model"], DEFAULT_MODEL)

    def test_troubleshoot_defaults(self):
        doc = _load("troubleshoot", "diagnose_execution.yaml")
        self.assertEqual(doc["workload"]["triage_model"], DEFAULT_MODEL)
        code = _step_code(doc, "resolve_triage_backend")
        m = re.search(r'^\s*DEFAULT_MODEL\s*=\s*"([^"]+)"', code, re.M)
        self.assertIsNotNone(m, "resolve_triage_backend lost DEFAULT_MODEL")
        self.assertEqual(m.group(1), DEFAULT_MODEL)
        self.assertEqual(
            _load("troubleshoot", "runtime.yaml")["workload"]["triage_model"],
            DEFAULT_MODEL,
        )

    def test_travel_default(self):
        doc = _load("travel", "runtime.yaml")
        self.assertEqual(doc["workload"]["ollama_model"], DEFAULT_MODEL)

    def test_readme_documents_the_same_default(self):
        with open(os.path.join(AGENTS, "ai_os", "README.md")) as fh:
            readme = fh.read()
        rows = re.findall(r"^\|\s*`ollama\.model`\s*\|\s*`([^`]+)`", readme, re.M)
        self.assertTrue(rows, "README lost its ollama.model rows")
        for row in rows:
            self.assertEqual(row, DEFAULT_MODEL)
        m = re.search(r"pull_model\s+→ ollama pull (\S+)", readme)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), DEFAULT_MODEL)


if __name__ == "__main__":
    unittest.main()
