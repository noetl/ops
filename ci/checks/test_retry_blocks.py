"""Unit tests for the retry-blocks check in ci/checks/validate.py.

    python3 -m unittest ci/checks/test_retry_blocks.py

The accept/reject cases mirror the noetl server's registration check
(catalog `tool_retry_findings`) and the noetl-tools parser
(`RetryConfig::from_value`) -- product-fix plan #8.
"""
import os
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import validate  # noqa: E402


def errs(retry, kind="http"):
    return validate.retry_block_errors(kind, retry)


class RetryBlockAccepted(unittest.TestCase):
    def test_every_shape_the_parser_accepts_is_clean(self):
        for retry in (
            {"max_attempts": 3, "retry_on_status": [429, 500, 502, 503, 504], "backoff_seconds": 2},
            {"max_attempts": 2, "retry_on": ["timeout", "connection_error"], "backoff": 5},
            {"max_retries": 3, "initial_delay_ms": 500, "backoff_multiplier": 2.0, "max_delay_ms": 10000},
            {"initial_delay": 0.5, "max_delay": 30},
            {"max_attempts": 3, "backoff": "exponential"},
            {"backoff": "FIXED"},
            {"backoff": "constant"},
            # a strategy-name backoff does not set the delay, so no conflict
            {"backoff": "linear", "backoff_seconds": 2},
            {},
            {"max_attempts": 0},
            {"max_attempts": 1},
            {"max_attempts": "4", "backoff_seconds": "0.5"},
            {"max_retries": 2.0},
            {"backoff": "5"},
            {"retry_on_status": 503, "retry_on": "timeout"},
            {"retry_on_status": "503"},
            {"retry_on": ["timeout", "http", "database", "io", "process", "execution",
                          "connection", "connection_error", " Timeout "]},
            {"max_attempts": "{{ workload.attempts }}"},
            # clamped by the worker (server warning, not an error)
            {"max_retries": 50, "max_delay_ms": 600000},
            "{{ workload.retry }}",
            None,  # explicit null = no retry
        ):
            self.assertEqual(errs(retry), [], retry)


class RetryBlockRejected(unittest.TestCase):
    def assertRejected(self, retry, needle, kind="http"):
        e = errs(retry, kind)
        self.assertTrue(any(needle in x for x in e), (retry, e))

    def test_non_mapping_rejected(self):
        for retry in (True, False, 3, 2.5):
            self.assertRejected(retry, "write a mapping")
        self.assertRejected([1, 2], "must be a mapping")

    def test_unknown_and_policy_only_keys(self):
        self.assertRejected({"max_attempt": 3}, "unknown retry key 'max_attempt'")
        self.assertRejected({"delay": 5}, "unknown retry key 'delay'")
        for key in ("retry_when", "stop_when"):
            self.assertRejected({key: "{{ true }}"}, "policy rule")

    def test_conflict_groups(self):
        self.assertRejected({"max_attempts": 3, "max_retries": 2}, "retry count")
        self.assertRejected({"initial_delay_ms": 1, "backoff_seconds": 2}, "initial delay")
        self.assertRejected({"initial_delay": 1, "initial_delay_ms": 2}, "initial delay")
        self.assertRejected({"backoff": 1, "backoff_seconds": 2}, "initial delay")
        self.assertRejected({"max_delay_ms": 1000, "max_delay": 1}, "max delay")

    def test_malformed_values(self):
        self.assertRejected({"backoff": "wobbly"}, "retry.backoff")
        self.assertRejected({"retry_on": ["timout"]}, "unknown category 'timout'")
        self.assertRejected({"retry_on": [1]}, "entries must be strings")
        self.assertRejected({"retry_on_status": [99]}, "HTTP status codes")
        self.assertRejected({"backoff_multiplier": 0.5}, "must be a number >= 1")
        self.assertRejected({"max_attempts": -1}, "non-negative integer")
        self.assertRejected({"max_retries": 1.5}, "non-negative integer")
        self.assertRejected({"max_delay": "soon"}, "non-negative number")
        self.assertRejected({"max_attempts": True}, "non-negative integer")

    def test_u64_upper_bound_matches_server(self):
        # server catalog.rs `retry_u64`: in-range ints as is, else an integral
        # finite number <= u64::MAX as f64.
        self.assertEqual(errs({"max_attempts": validate.U64_MAX}), [])
        self.assertEqual(errs({"max_delay_ms": "18446744073709551615"}), [])
        for key in ("max_attempts", "max_retries", "initial_delay_ms", "max_delay_ms"):
            self.assertRejected({key: 1e100}, "non-negative integer")
            self.assertRejected({key: "1e100"}, "non-negative integer")
            self.assertRejected({key: 10**400}, "non-negative integer")
        self.assertRejected({"retry_on_status": [1e100]}, "HTTP status codes")

    def test_oversized_seconds_fields_are_findings_not_crashes(self):
        for key in ("backoff", "backoff_seconds", "initial_delay", "max_delay"):
            self.assertRejected({key: 10**400}, "must be a")
            self.assertRejected({key: "1e400"}, "must be a")
        self.assertIsNone(validate._retry_f64(10**400))

    def test_retry_u64_helper(self):
        u = validate._retry_u64
        self.assertEqual(u(validate.U64_MAX), validate.U64_MAX)
        self.assertEqual(u(3.0), 3)
        self.assertIsNone(u(1e20))  # > u64::MAX as f64
        self.assertIsNone(u(float("inf")))
        self.assertIsNone(u(-1))

    def test_forbidden_kinds_rejected(self):
        for kind in ("playbook", "playbooks", "agent", "Agent"):
            self.assertRejected({"max_attempts": 2}, f"kind '{kind}'", kind=kind)
        self.assertEqual(errs(None, "agent"), [])


class RetryBlockFinder(unittest.TestCase):
    def test_finder_matches_tools_not_policy_rules(self):
        doc = {"workflow": [
            {"step": "a", "tool": {"kind": "http", "retry": {"max_attempts": 2}}},
            {"step": "b", "tool": [{"name": "t", "kind": "agent", "retry": {"max_attempts": 2}}]},
            {"step": "c", "tool": {"kind": "http", "spec": {"policy": {"rules": [{"then": {"do": "retry"}}]}}}},
        ]}
        found = list(validate.find_tool_retry_blocks(doc))
        self.assertEqual([k for _, k, _ in found], ["http", "agent"])
        self.assertEqual(found[0][0], "$.workflow[0].tool.retry")


if __name__ == "__main__":
    unittest.main()
