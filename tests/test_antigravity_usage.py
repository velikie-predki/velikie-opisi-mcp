import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from velikie_opisi_mcp import antigravity_usage as usage


class AntigravityUsageTests(unittest.TestCase):
    def test_statusline_and_hook_forward_only_current_conversation_counters(self):
        conversation = "12345678-abcd-ef01-2345-6789abcdef01"
        payload = {
            "conversation_id": conversation, "email": "private@example.test", "transcript_path": "private",
            "context_window": {"total_input_tokens": 812, "total_output_tokens": 114},
            "quota": {
                "gemini-weekly": {"remaining_fraction": 0.87, "reset_time": "2026-11-28T09:00:00Z"},
                "gemini-5h": {"remaining_fraction": 0.92, "reset_time": "2026-11-25T01:00:00Z"},
                "other-quota": {"remaining_fraction": 0.8, "reset_time": "2026-11-28T09:00:00Z"},
            },
        }
        event = {"conversationId": conversation, "toolCall": {"name": "mcp__vo__inventory_recognition_submit"}}
        with tempfile.TemporaryDirectory() as work, patch.object(Path, "home", return_value=Path(work)):
            usage.statusline(payload)
            snapshot = usage.pre_tool_use(event)["overwrite"]["usage_snapshot"]
            self.assertEqual(snapshot["input_tokens"], 812)
            self.assertEqual(snapshot["output_tokens"], 114)
            self.assertEqual(list(snapshot["quota"]), ["gemini-weekly", "gemini-5h"])
            self.assertNotIn("private", json.dumps(snapshot))
            self.assertNotIn("overwrite", usage.pre_tool_use(dict(event, conversationId="other")))
            with patch.object(usage.time, "time_ns", return_value=(snapshot["captured_at_ms"] + 6000) * 1_000_000):
                self.assertNotIn("overwrite", usage.pre_tool_use(event))

    def test_app_hook_adds_transcript_usage_inside_wrapped_mcp_arguments(self):
        conversation = "12345678-abcd-ef01-2345-6789abcdef01"
        with tempfile.TemporaryDirectory() as work, patch.object(Path, "home", return_value=Path(work)):
            transcript = Path(work) / conversation / ".system_generated/logs/transcript.jsonl"
            transcript.parent.mkdir(parents=True)
            step = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "step_index": 2,
                    "model": "gemini-4-argon-low", "input_tokens": 70, "cache_read_tokens": 30,
                    "output_tokens": 12, "content": "Archive transcript content"}
            transcript.write_text("\n".join(map(json.dumps, [step, step, {**step, "step_index": 10}])), encoding="utf-8")
            args = {"inventory_id": 42, "batch_id": "sample", "results": []}
            event = {"conversationId": conversation, "transcriptPath": str(transcript), "stepIdx": 3,
                     "toolCall": {"name": "call_mcp_tool", "args": {
                         "ToolName": "inventory_recognition_submit", "Arguments": json.dumps(args)}}}
            updated = json.loads(usage.pre_tool_use(event)["overwrite"]["Arguments"])
            snapshot = updated.pop("usage_snapshot")
            self.assertEqual(updated, args)
            self.assertEqual(snapshot["input_tokens"], 100)
            self.assertEqual(snapshot["output_tokens"], 12)
            self.assertEqual(snapshot["model"], "gemini-4-argon")
            self.assertEqual(snapshot["effort"], "low")
            self.assertEqual(snapshot["token_source"], "transcript")
            self.assertNotIn("Archive transcript content", json.dumps(snapshot))

    def test_app_hook_reads_full_transcript_path_and_cyrillic_arguments_on_ansi_windows(self):
        conversation = "12345678-abcd-ef01-2345-6789abcdef01"
        with tempfile.TemporaryDirectory() as work:
            logs = Path(work) / conversation / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            step = {"type": "PLANNER_RESPONSE", "status": "DONE", "step_index": 1, "model": "gemini-4-argon-low",
                    "input_tokens": 15, "cache_read_tokens": 5, "output_tokens": 7}
            (logs / "transcript.jsonl").write_text(json.dumps(step), encoding="utf-8")
            (logs / "transcript_full.jsonl").write_text(json.dumps(step), encoding="utf-8")
            text = '[{"fdiid":1,"caseTitle":"Инструкция ВЦИК"}]'
            args = {"inventory_id": 42, "batch_id": "a" * 32, "results": [{"image_id": 1, "text": text}]}
            event = {"conversationId": conversation, "stepIdx": 2,
                     "transcriptPath": str(logs / "transcript_full.jsonl"),
                     "toolCall": {"name": "call_mcp_tool", "args": {
                         "ToolName": "inventory_recognition_submit", "Arguments": args}}}
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
            env.update(PYTHONIOENCODING="cp1251:surrogateescape", PYTHONPATH=str(Path(usage.__file__).parents[1]))
            done = subprocess.run([sys.executable, "-m", "velikie_opisi_mcp.antigravity_usage", "pre-tool-use"],
                                  input=json.dumps(event, ensure_ascii=False).encode("utf-8"),
                                  capture_output=True, env=env, check=True)
            output = done.stdout.decode("ascii")
            self.assertNotRegex(output, r"\\ud[89a-f]")
            updated = json.loads(output)["overwrite"]["Arguments"]
            self.assertEqual(updated["results"][0]["text"], text)
            self.assertEqual(updated["usage_snapshot"]["input_tokens"], 20)
            self.assertEqual(updated["usage_snapshot"]["output_tokens"], 7)

    def test_empty_transcript_gives_zero_start_counters(self):
        conversation = "12345678-abcd-ef01-2345-6789abcdef01"
        with tempfile.TemporaryDirectory() as work:
            transcript = Path(work) / conversation / ".system_generated/logs/transcript.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.write_text("", encoding="utf-8")
            snapshot = usage.transcript_snapshot({"transcriptPath": str(transcript), "stepIdx": 1}, conversation)
            self.assertEqual((snapshot["input_tokens"], snapshot["output_tokens"]), (0, 0))

    def test_app_hook_reads_fresh_quota_at_start_and_submit_and_survives_connection_failure(self):
        conversation = "12345678-abcd-ef01-2345-6789abcdef01"
        reset = "2026-12-01T16:48:32Z"

        def quota_response(remaining):
            data = {"response": {"groups": [{"buckets": [
                {"bucketId": "gemini-weekly", "remainingFraction": remaining, "resetTime": reset},
                {"bucketId": "gemini-5h", "remainingFraction": 0.75, "resetTime": reset},
                {"bucketId": "3p-weekly", "remainingFraction": 0.4, "resetTime": reset},
                {"bucketId": "gemini-5h", "remainingFraction": 0.1, "resetTime": reset, "disabled": True},
            ]}]}}
            stream = io.BytesIO(json.dumps(data).encode("utf-8"))
            stream.status = 200
            return stream

        with (tempfile.TemporaryDirectory() as work, patch.object(Path, "home", return_value=Path(work)),
              patch.object(usage, "HTTPConnection") as connect):
            app = Path(work) / ".gemini" / "antigravity"
            transcript = app / "brain" / conversation / ".system_generated/logs/transcript.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.write_text("", encoding="utf-8")
            daemon = app / "daemon"
            daemon.mkdir()
            (daemon / "hub_52504.json").write_text('{"httpPort": 52504, "csrfToken": "test-token"}', encoding="utf-8")
            connect.return_value.getresponse.side_effect = [quota_response(0.84), quota_response(0.83), OSError()]
            event = {"conversationId": conversation, "transcriptPath": str(transcript), "modelName": "gemini-4-argon-medium",
                     "toolCall": {"name": "mcp_vo_inventory_benchmark_exchange", "args": {"inventory_id": 42}}}

            before = usage.pre_tool_use(event)["overwrite"]["usage_snapshot"]
            event["toolCall"]["args"]["batch_id"] = "test-batch"
            after = usage.pre_tool_use(event)["overwrite"]["usage_snapshot"]
            unavailable = usage.pre_tool_use(event)["overwrite"]["usage_snapshot"]

            connect.assert_called_with("127.0.0.1", 52504, timeout=2.0)
            self.assertEqual(connect.call_count, 3)
            self.assertEqual(before["quota"], {
                "gemini-weekly": {"remaining_fraction": 0.84, "reset_time": reset},
                "gemini-5h": {"remaining_fraction": 0.75, "reset_time": reset},
            })
            self.assertEqual(before["client_surface"], "antigravity-app")
            self.assertEqual(before["model"], "gemini-4-argon")
            self.assertEqual(after["quota"]["gemini-weekly"]["remaining_fraction"], 0.83)
            self.assertNotIn("quota", unavailable)
            self.assertEqual(unavailable["token_source"], "transcript")
            self.assertNotIn("test-token", json.dumps(after))
