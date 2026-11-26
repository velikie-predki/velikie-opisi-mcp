import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from velikie_opisi_mcp import codex_usage


class CodexUsageTest(unittest.TestCase):
    def test_hook_preserves_tool_args_and_uses_worker_totals(self):
        worker = "12345678-abcd-ef01-2345-6789abcdef01"
        parent = "92345678-abcd-ef01-2345-6789abcdef01"
        quota = {"limit_id": "codex", "primary": {
            "used_percent": 49, "window_minutes": 10080, "resets_at": 1795859625,
        }, "secondary": None}
        with tempfile.TemporaryDirectory() as home, patch.dict("os.environ", {"CODEX_HOME": home}):
            rollout = Path(home) / "sessions/2026/11/26" / f"rollout-2026-11-26T10-00-00-{worker}.jsonl"
            rollout.parent.mkdir(parents=True)
            lines = [
                {"type": "session_meta", "payload": {"id": worker}},
                {"type": "turn_context", "payload": {"model": "gpt-6.2-sol", "effort": "low"}},
                {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": quota, "info": None}},
                {"type": "token_usage_record", "payload": {"thread_token_usage": {
                    "input_tokens": 1200, "cached_input_tokens": 900, "output_tokens": 370,
                }}},
            ]
            rollout.write_text("\n".join(map(json.dumps, lines)) + '\n{"type":"token_count"', encoding="utf-8")
            args = {"inventory_id": 42, "batch_id": "a" * 32, "results_file": "results.json"}
            event = {"hook_event_name": "PreToolUse", "session_id": parent, "transcript_path": str(rollout),
                     "tool_name": "mcp__velikie-opisi-public-prod__inventory_recognition_submit", "tool_input": args}
            output = codex_usage.hook_response(event)["hookSpecificOutput"]
            actual = output["updatedInput"].copy()
            usage = actual.pop("usage_snapshot")
            self.assertEqual(actual, args)
            self.assertEqual(usage["conversation_id"], worker)
            self.assertEqual((usage["input_tokens"], usage["output_tokens"]), (1200, 370))
            self.assertEqual((usage["model"], usage["effort"]), ("gpt-6.2-sol", "low"))
            self.assertEqual(usage["quota"]["codex-weekly"]["remaining_fraction"], 0.51)
            self.assertNotIn("codex-5h", usage["quota"])
            self.assertEqual(codex_usage.hook_response({**event, "tool_name": "mcp__other__inventory_recognition_submit"}), {})

    def test_quota_uses_window_length_instead_of_position(self):
        parsed = codex_usage.quota_windows({
            "primary": {"used_percent": 100, "window_minutes": 300, "resets_at": 1795859625},
            "secondary": {"used_percent": 0, "window_minutes": 10080, "resets_at": 1795859625},
        })
        self.assertEqual(parsed["codex-5h"]["remaining_fraction"], 0)
        self.assertEqual(parsed["codex-weekly"]["remaining_fraction"], 1)


if __name__ == "__main__":
    unittest.main()
