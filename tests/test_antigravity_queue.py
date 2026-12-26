import json
import os
import socket
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from velikie_opisi_mcp import antigravity_queue as queue
from velikie_opisi_mcp import antigravity_retention as retention
from velikie_opisi_mcp import ocr_notifications as notifications


UUID = "12345678-abcd-ef01-2345-6789abcdef01"
NOW = 1_800_000_000


def quotas(short=0.9, weekly=0.9, short_reset=NOW + 500, weekly_reset=NOW + 5000):
    return {
        name: {"remaining_fraction": remaining,
               "reset_time": datetime.fromtimestamp(reset, timezone.utc).isoformat()}
        for name, remaining, reset in (("gemini-5h", short, short_reset), ("gemini-weekly", weekly, weekly_reset))
    }


class AntigravityQueueTests(unittest.TestCase):
    def setUp(self):
        self.state = {"jobs": [], "active": None, "hold": None, "samples": {}}

    def test_appends_during_claim_and_keeps_same_job_until_receipt(self):
        queue.enqueue(self.state, queue.targets("/recognize-inventory 2\n/recognize-inventory 3 dtype=1"))
        active = queue.claim(self.state, NOW, quotas())
        self.assertEqual(active["target"]["inventory_id"], 2)
        self.assertEqual(queue.enqueue(self.state, queue.targets("/recognize-inventory 2\n/recognize-inventory 8 jid=13")), 1)
        self.assertEqual(queue.claim(self.state, NOW, {})["state"], "busy")
        queue.finish(self.state, active["ticket"], "more", NOW)
        again = queue.claim(self.state, NOW + 1, quotas())
        self.assertEqual(again["target"]["inventory_id"], 2)
        queue.finish(self.state, again["ticket"], "complete", NOW + 5)
        self.assertEqual(queue.claim(self.state, NOW + 6, quotas())["target"]["inventory_id"], 3)
        self.assertEqual(self.state["jobs"][2]["target"]["jid"], 13)

    def test_zero_waits_for_both_actual_resets(self):
        self.state["last_batch_at"] = NOW
        low = queue.quota_gate(self.state, NOW + 1, quotas(short=0, weekly=0))
        self.assertEqual(low["reason"], "quota_exhausted")
        self.assertEqual(low["retry_at"], NOW + 5000)
        self.assertEqual(self.state["quota_wait"]["reset_at"], NOW + 5000)
        # A delayed larger value in the same windows does not replace a lower value.
        self.assertEqual(queue.quota_gate(self.state, NOW + 271, quotas())["retry_at"], NOW + 5000)
        self.assertIsNone(queue.quota_gate(self.state, NOW + 5000, quotas(short_reset=NOW + 8000, weekly_reset=NOW + 9000)))

    def test_nonzero_remainder_allows_next_batch_immediately(self):
        queue.enqueue(self.state, queue.targets("/recognize-inventory 7"))
        first = queue.claim(self.state, NOW, quotas())
        queue.finish(self.state, first["ticket"], "more", NOW)
        current = quotas(short=0.0001, weekly=0.0001)
        self.assertEqual(queue.claim(self.state, NOW + 1, current)["state"], "ready")
        self.assertNotIn("next_check_at", self.state)

    def test_quota_notification_is_durable_and_sent_once_with_wait(self):
        with tempfile.TemporaryDirectory() as work, patch.object(Path, "home", return_value=Path(work)):
            with patch.object(notifications.time, "time", return_value=NOW), queue.session(UUID) as state:
                state["notification_chat"] = UUID
                queue.enqueue(state, queue.targets("/recognize-inventory 7"))
                queue.claim(state, NOW, quotas(short=0))
            with queue.session(UUID) as state:
                queue.claim(state, NOW + 10, quotas(short=0))
            with closing(sqlite3.connect(queue.queue_file())) as db, patch.object(notifications, "send") as send:
                with patch.object(notifications.time, "time", return_value=NOW + 200):
                    notifications.deliver(db)
                    notifications.deliver(db)
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0], UUID)
                self.assertIn("Квота распознавания исчерпана", send.call_args.args[1])
                self.assertIn("9 мин", send.call_args.args[1])

    def test_separate_selections_of_one_job_are_not_deduplicated(self):
        commands = ("/recognize-inventory 12600 dtype=1 jid=163655 recognition_id=80 sheets=101,103\n"
                    "/recognize-inventory 12600 dtype=1 jid=163655 recognition_id=81 sheets=102,104")
        targets = queue.targets(commands)
        self.assertEqual([target["sheet_ids"] for target in targets], [[101, 103], [102, 104]])
        self.assertEqual(queue.enqueue(self.state, targets), 2)
        self.assertEqual(queue.enqueue(self.state, targets), 0)
        self.assertEqual(queue.claim(self.state, NOW, quotas())["target"]["recognition_id"], 80)
        self.assertEqual(queue.targets("/recognize-inventory 12600 sheets=101,103"), [])

    def test_revised_future_reset_does_not_stall_or_increase_quota(self):
        queue.record_quotas(self.state, quotas(weekly=1), NOW)
        current = quotas(weekly=.23, weekly_reset=NOW + 3000)
        self.assertIsNone(queue.quota_gate(self.state, NOW + 1, current))
        self.assertEqual(self.state["samples"]["gemini-weekly"], {"remaining":.23, "reset":NOW + 3000})
        earlier = quotas(weekly=.7, weekly_reset=NOW + 2000)
        self.assertIsNone(queue.quota_gate(self.state, NOW + 2, earlier))
        self.assertEqual(self.state["samples"]["gemini-weekly"]["remaining"], .23)

    def test_earlier_estimate_cannot_unlock_zero_quota(self):
        queue.quota_gate(self.state, NOW, quotas(weekly=0))
        wait = queue.quota_gate(self.state, NOW + 1, quotas(weekly=.23, weekly_reset=NOW + 3000))
        self.assertEqual((wait["reason"], wait["retry_at"]), ("quota_exhausted", NOW + 5000))

    def test_missing_or_stale_window_is_not_treated_as_available(self):
        self.assertEqual(queue.quota_gate(self.state, NOW, {"gemini-5h": quotas()["gemini-5h"]})["reason"], "quota_unavailable")
        self.assertEqual(queue.quota_gate(self.state, NOW + 501, quotas())["reason"], "quota_unavailable")

    def test_queue_timers_read_the_same_wait_deadline(self):
        with tempfile.TemporaryDirectory() as work, patch.object(Path, "home", return_value=Path(work)):
            transcript = Path(work) / f".gemini/antigravity/brain/{UUID}/.system_generated/logs/transcript.jsonl"
            with queue.session(UUID) as state:
                queue.enqueue(state, queue.targets("/recognize-inventory 50"))
                state["next_check_at"] = NOW + 60
            for marker in ("VO_OCR_QUOTA_RETRY", "VO_OCR_TICK"):
                with self.subTest(marker=marker), patch.object(queue.time, "time", return_value=NOW):
                    event = {"conversationId": UUID, "transcriptPath": str(transcript),
                             "hookEventName": "PreInvocation", "invocationNum": 0,
                             "lastUserInput": f"{marker}:{UUID}\nretry_at={NOW + 60}"}
                    self.assertEqual(queue.hook(event), {"terminationBehavior": "terminate"})

    def test_completion_notification_survives_closed_app_and_excludes_previous_round(self):
        with tempfile.TemporaryDirectory() as work, patch.object(Path, "home", return_value=Path(work)):
            transcript = Path(work) / f".gemini/antigravity/brain/{UUID}/.system_generated/logs/transcript.jsonl"
            queue.hook({"hookEventName": "PreInvocation", "conversationId": UUID,
                        "transcriptPath": str(transcript), "lastUserInput": "/recognize-inventory 50"})
            with queue.session(UUID) as state:
                queue.enqueue(state, queue.targets("/recognize-inventory 50\n/recognize-inventory 51"))
                task = queue.claim(state, NOW, quotas())
                state["jobs"][0]["receipt"] = dict(complete=True, recognized=4, result_rows=10)
                queue.finish(state, task["ticket"], "complete", NOW)
            with closing(sqlite3.connect(queue.queue_file())) as db, patch.object(notifications, "send") as send:
                notifications.initialize(db)
                notifications.deliver(db)
                send.assert_not_called()
                with queue.session(UUID) as state:
                    task = queue.claim(state, NOW + 61, quotas())
                    state["jobs"][1]["receipt"] = dict(complete=True, tree_review_pending=True)
                    queue.finish(state, task["ticket"], "more", NOW + 61)
                notifications.deliver(db)
                send.assert_not_called()
                with queue.session(UUID) as state:
                    task = queue.claim(state, NOW + 122, quotas())
                    state["jobs"][1]["receipt"] = dict(complete=True, recognized=3, result_rows=6)
                    queue.finish(state, task["ticket"], "complete", NOW + 122)
                notifications.deliver(db)
                notifications.deliver(db)
                send.assert_called_once_with(UUID, "Очередь распознавания завершена. Обработано объектов: 2, листов: 7, строк: 16.")
                with queue.session(UUID) as state:
                    queue.enqueue(state, queue.targets("/recognize-inventory 52"))
                    state["jobs"][-1].update(done=True, cancelled=True)
                notifications.deliver(db)
                send.assert_called_once()

    def test_notification_uses_local_event_and_retries_only_ready_report(self):
        with tempfile.TemporaryDirectory() as work, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.settimeout(2)
            endpoint = Path(work) / "endpoint"
            endpoint.write_text(f"{listener.getsockname()[1]} example", encoding="ascii")
            notifications.wake(endpoint)
            self.assertEqual(listener.recv(128), b"example")
        with closing(sqlite3.connect(":memory:")) as db:
            with db:
                notifications.enqueue(db, UUID, [{"receipt": {"complete": True}}])
            with patch.object(notifications.time, "time", return_value=NOW), \
                    patch.object(notifications, "send", side_effect=OSError) as send:
                self.assertEqual(notifications.deliver(db), NOW + 600)
                self.assertEqual(notifications.deliver(db), NOW + 600)
                send.assert_called_once()
            with patch.object(notifications.time, "time", return_value=NOW + 600), \
                    patch.object(notifications.shutil, "which", return_value="agentapi"), \
                    patch.object(notifications.subprocess, "run") as run:
                self.assertIsNone(notifications.deliver(db))
                args = run.call_args.args[0]
                self.assertEqual(args[:2], ["agentapi", "send-message"])
                self.assertEqual(args[-2], UUID)
                self.assertNotIn("--as-user", args)

    def test_quota_stop_retains_checkpoint_and_uses_server_reset(self):
        queue.enqueue(self.state, queue.targets("/recognize-inventory 2"))
        active = queue.claim(self.state, NOW, quotas())
        current = queue.active_job(self.state, active["ticket"])
        current["batch_id"] = "a" * 32
        with tempfile.TemporaryDirectory() as work, patch.object(queue.tempfile, "gettempdir", return_value=work):
            result = queue.results_path(current)
            scans = result.parent / "scans"
            scans.mkdir(parents=True)
            (scans / "10.jpg").write_bytes(b"test")
            result.write_text("[{", encoding="utf-8")
            self.assertIsNone(queue.checkpoint(current))
            result.write_text("[]", encoding="utf-8")
            queue.finish(self.state, active["ticket"], "quota", NOW + 10, "Individual quota reached. Resets in 5m13s.")
            self.assertFalse(scans.exists())
            self.assertEqual(queue.checkpoint(current), str(result))
            self.assertEqual(queue.claim(self.state, NOW + 319, quotas())["retry_at"], NOW + 323)
            restored = queue.claim(self.state, NOW + 324, quotas())
            self.assertEqual(restored["batch_id"], "a" * 32)
            self.assertEqual(restored["results_file"], str(result))

    def test_hook_defers_enqueue_until_run_choice_and_records_worker_quota_stop(self):
        worker = "cccccccc-abcd-ef01-2345-6789abcdef01"
        with tempfile.TemporaryDirectory() as work, patch.object(Path, "home", return_value=Path(work)):
            brain = Path(work) / ".gemini/antigravity/brain"
            def make_event(conversation, **fields):
                path = brain / conversation / ".system_generated/logs/transcript.jsonl"
                path.parent.mkdir(parents=True, exist_ok=True)
                return {"conversationId": conversation, "transcriptPath": str(path), **fields}
            first = make_event(UUID, hookEventName="PreInvocation", lastUserInput="/recognize-inventory 50")
            self.assertIn("injectSteps", queue.hook(first))
            self.assertEqual(queue.hook(dict(first, invocationNum=1)), {})
            with queue.session(UUID) as state:
                self.assertFalse(state["jobs"])
                queue.enqueue(state, queue.targets(first["lastUserInput"]))
                task = queue.claim(state, NOW, quotas())
            queue.hook(dict(first, lastUserInput="/recognize-inventory 51"))
            child = make_event(worker, hookEventName="PreInvocation", lastUserInput=first["lastUserInput"])
            Path(child["transcriptPath"]).write_text(json.dumps({"type": "SYSTEM_MESSAGE",
                "content": f"VO_OCR_QUEUE:{UUID}:{task['ticket']}"}), encoding="utf-8")
            self.assertEqual(queue.hook(child), {})
            with queue.session(UUID) as state:
                self.assertEqual(state["active"]["worker"], worker)
            with patch.object(queue.time, "time", return_value=NOW):
                queue.hook(dict(child, hookEventName="Stop", terminationReason="ERROR",
                                error="RESOURCE_EXHAUSTED: Individual quota reached. Resets in 3h57m19s."))
            with queue.session(UUID) as state:
                self.assertIsNone(state["active"])
                self.assertEqual(state["blocked_until"], NOW + 14239)
                self.assertEqual([j["target"]["inventory_id"] for j in state["jobs"]], [50])

    def test_finish_removes_acknowledged_files_and_stop_removes_worker_copies(self):
        worker = "cccccccc-abcd-ef01-2345-6789abcdef01"
        with tempfile.TemporaryDirectory() as work, patch.object(Path, "home", return_value=Path(work)), \
                patch.object(queue.tempfile, "gettempdir", return_value=work):
            with queue.session(UUID) as state:
                queue.enqueue(state, queue.targets("/recognize-inventory 50"))
                task = queue.claim(state, NOW, quotas())
                state["active"]["worker"] = worker
                current = queue.active_job(state, task["ticket"])
                current["batch_id"] = "a" * 32
                result = queue.results_path(current)
            scans = result.parent / "scans"
            scans.mkdir(parents=True)
            (scans / "10.jpg").write_bytes(b"scan")
            result.write_text("[]", encoding="utf-8")
            logs = queue.queue_file().parent / "brain" / worker / ".system_generated" / "logs"
            media = logs / "media"
            media.mkdir(parents=True)
            jpeg = media / "step_12_media_0.jpg"
            jpeg.write_bytes(b"scan copy")
            other = media / "kept.jpg"
            other.write_bytes(b"another file")
            transcript = logs / "transcript.jsonl"
            transcript.write_text(json.dumps({"type": "SYSTEM_MESSAGE",
                "content": f"VO_OCR_QUEUE:{UUID}:{task['ticket']}"}), encoding="utf-8")
            with patch.object(sys, "argv", ["queue", "finish", UUID, task["ticket"], "complete"]):
                queue.main()
            self.assertFalse(result.parent.exists())
            self.assertTrue(jpeg.exists())
            queue.hook({"conversationId": worker, "transcriptPath": str(transcript), "hookEventName": "Stop"})
            self.assertFalse(jpeg.exists())
            self.assertTrue(other.exists())

    def test_retention_intersects_completed_queue_and_native_age_preview(self):
        paused = "cccccccc-abcd-ef01-2345-6789abcdef01"
        foreign = "dddddddd-abcd-ef01-2345-6789abcdef01"
        with tempfile.TemporaryDirectory() as work, patch.object(Path, "home", return_value=Path(work)):
            for conversation, hold in ((UUID, None), (paused, "paused_by_user")):
                with queue.session(conversation) as state:
                    state.update(jobs=[{"done": True}], hold=hold, last_batch_at=NOW - retention.THREE_DAYS - 1)
            preview = "\n".join(f"  {c}  5 MB  2026-01-01  main  Test" for c in (UUID, paused, foreign))
            cli = Path(work) / "agy"
            with patch.object(retention.subprocess, "run") as run:
                run.return_value.stdout = preview
                self.assertEqual(retention.clean(cli, apply=True, now=NOW), 1)
                self.assertEqual(run.call_args.args[0], [str(cli), "conversations", "clean", "--yes", UUID])

    def test_retention_cleans_only_stale_media_of_deleted_queue_workers(self):
        worker = "cccccccc-abcd-ef01-2345-6789abcdef01"
        cutoff = NOW - retention.THREE_DAYS
        with tempfile.TemporaryDirectory() as work, patch.object(Path, "home", return_value=Path(work)):
            with queue.session(UUID) as state:
                state.update(jobs=[{"done": True}], last_batch_at=cutoff - 1)
            app = queue.queue_file().parent
            (app / "conversations").mkdir()
            db = app / "conversations" / f"{worker}.db"
            db.touch()
            logs = app / "brain" / worker / ".system_generated" / "logs"
            media = logs / "media"
            media.mkdir(parents=True)
            (logs / "transcript.jsonl").write_text(json.dumps({"type": "SYSTEM_MESSAGE",
                "content": f"VO_OCR_QUEUE:{UUID}:{'a' * 32}"}), encoding="utf-8")
            stale = media / "step_12_media_0.jpg"
            stale.write_bytes(b"scan")
            os.utime(stale, (cutoff - 2, cutoff - 2))
            recent = media / "step_13_media_0.jpg"
            recent.write_bytes(b"recent")
            os.utime(recent, (cutoff + 1, cutoff + 1))
            self.assertEqual(retention.prune_worker_images(apply=True, now=NOW), (0, 0))
            db.unlink()
            self.assertEqual(retention.prune_worker_images(apply=False, now=NOW), (1, 4))
            self.assertTrue(stale.exists())
            self.assertEqual(retention.prune_worker_images(apply=True, now=NOW), (1, 4))
            self.assertFalse(stale.exists())
            self.assertTrue(recent.exists())


if __name__ == "__main__":
    unittest.main()
