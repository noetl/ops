"""The AI-OS status catalog check must not require e2e spike fixtures."""

import pathlib
import re
import unittest

from yaml import safe_load

STATUS = (
    pathlib.Path(__file__).resolve().parents[2]
    / "automation/agents/ai_os/lifecycle/status.yaml"
)


class CatalogPresenceContract(unittest.TestCase):
    def test_spike_fixtures_are_optional(self):
        doc = safe_load(STATUS.read_text())
        code = None
        for step in doc["workflow"]:
            if step.get("step") == "render_catalog_status":
                code = step["tool"]["code"]
                break
        self.assertIsNotNone(code)
        ns = {}
        # Execute just the classification by feeding a catalog with only
        # the AI-OS playbooks (no spike fixtures).
        preamble = """
catalog_body = {"entries": [
    {"path": "automation/agents/troubleshoot/diagnose_execution"},
    {"path": "automation/agents/troubleshoot/runtime"},
    {"path": "automation/agents/ai_os/lifecycle/deploy"},
    {"path": "automation/agents/ai_os/lifecycle/undeploy"},
    {"path": "automation/agents/ai_os/lifecycle/status"},
]}
"""
        exec(preamble + code, ns)
        result = ns["result"]
        self.assertTrue(result["all_present"], result)
        self.assertEqual(result["missing"], [])
        self.assertEqual(
            set(result["optional_absent"]),
            {"tests/spike/spike_e2e_test", "tests/spike/spike_failing_subflow"},
        )
        self.assertIn("optional e2e fixtures", result["summary"])
        self.assertNotIn("MISSING", result["summary"])
