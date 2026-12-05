"""Unit tests for the server-playbook rule in validate.py (product-fix plan #11).

Run from the repo root:  python3 -m unittest ci/checks/test_validate.py
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from validate import server_playbook_failures  # noqa: E402


def playbook(*steps):
    return {"apiVersion": "noetl.io/v2", "kind": "Playbook", "workflow": list(steps)}


START = {"step": "start", "tool": {"kind": "noop"}, "next": {"arcs": [{"step": "work"}]}}
END = {"step": "end", "tool": {"kind": "noop"}}


class ServerPlaybookRules(unittest.TestCase):
    def test_clean(self):
        work = {"step": "work", "tool": {"kind": "shell", "command": "set -euo pipefail\necho hi"},
                "next": {"arcs": [{"step": "end"}]}}
        self.assertEqual(server_playbook_failures("p.yaml", playbook(START, work, END)), [])

    def test_missing_start(self):
        work = {"step": "work", "tool": {"kind": "noop"}, "next": {"arcs": [{"step": "end"}]}}
        out = server_playbook_failures("p.yaml", playbook(work, END))
        self.assertEqual(len(out), 1)
        self.assertIn("start", out[0])

    def test_cmds_anywhere(self):
        work = {"step": "work", "tool": {"kind": "shell", "cmds": ["echo hi"]},
                "next": {"arcs": [{"step": "end"}]}}
        out = server_playbook_failures("p.yaml", playbook(START, work, END))
        self.assertEqual(len(out), 1)
        self.assertIn("cmds", out[0])

    def test_unknown_arc(self):
        work = {"step": "work", "tool": {"kind": "noop"}, "next": {"arcs": [{"step": "nope"}]}}
        out = server_playbook_failures("p.yaml", playbook(START, work, END))
        self.assertEqual(len(out), 1)
        self.assertIn("nope", out[0])

    def test_local_profile(self):
        work = {"step": "work", "tool": {"kind": "noop"}, "next": {"arcs": [{"step": "end"}]}}
        doc = playbook(START, work, END)
        doc["executor"] = {"profile": "local", "version": "noetl-runtime/1"}
        out = server_playbook_failures("p.yaml", doc)
        self.assertEqual(len(out), 1)
        self.assertIn("profile: local", out[0])


if __name__ == "__main__":
    unittest.main()
