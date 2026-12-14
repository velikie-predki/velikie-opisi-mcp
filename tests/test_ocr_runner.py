import base64
from contextlib import nullcontext
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, Mock

from velikie_opisi_mcp import antigravity_queue as queue, ocr_agent as ocr, ocr_runner as runner, server


OWNER = "12345678-1234-1234-1234-123456789000"


def page():
    return dict(prompt="Full instructions", target_image_ids=[30, 31], context_image_id=32,
                images=[dict(image_id=i, image_base64=base64.b64encode(bytes([i])).decode()) for i in (30, 31, 32)],
                batch_id="a"*32, complete=False)


def agent():
    a = Mock()
    a.ask.return_value = '[{"fdiid":30,"f1":"Test"},{"fdiid":31,"empty":true}]'
    a.snapshot.return_value = {"conversation_id": OWNER}
    return a


class AgentTests(unittest.TestCase):
    def test_default_sends_whole_images_once_and_excludes_context(self):
        worker = agent()
        source = page()
        result = ocr.recognize(worker, source)
        parts, = worker.ask.call_args.args
        self.assertEqual([p["data"] for p in parts if p["type"] == "image"],
                         [s["image_base64"] for s in source["images"]])
        self.assertTrue(parts[0]["text"].startswith(source["prompt"]))
        self.assertEqual([r["image_id"] for r in result], [30, 31])
        self.assertTrue(result[1]["empty"])
        self.assertEqual(worker.ask.call_count, 1)

    def test_one_pass_only(self):
        worker = agent()
        program = "\x60\x60\x60javascript\nemit(canvas)\n\x60\x60\x60"
        worker.ask.side_effect = [program, program]
        with patch("velikie_opisi_mcp.ocr_canvas.instruction", return_value=""), \
             patch("velikie_opisi_mcp.ocr_canvas.render", return_value=["AA=="]) as render:
            with self.assertRaises(ValueError):
                ocr.recognize(worker, dict(page(), allow_image_processing=True))
            self.assertEqual(worker.ask.call_count, 2)
            render.assert_called_once()
            ocr.recognize(agent(), dict(page(), allow_image_processing=True))
            render.assert_called_once()

    def test_missing_or_unexpected_sheet_is_not_silently_accepted(self):
        worker = agent()
        for raw in ('[]', '[{"fdiid":30}]', '[{"fdiid":32}]', '{"text":"not rows"}'):
            worker.ask.return_value = raw
            with self.assertRaises(ValueError):
                ocr.recognize(worker, page())

    def test_environment(self):
        with patch.dict("os.environ", {"VO_API_KEY":"", "GEMINI_API_KEY":"", "GOOGLE_APPLICATION_CREDENTIALS":""}):
            self.assertFalse(set(ocr.environment()) & {"VO_API_KEY", "GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"})


class ControllerTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.enterContext(patch.object(queue, "queue_file", return_value=self.directory / "queue.sqlite3"))
        self.enterContext(patch("tempfile.gettempdir", return_value=folder.name))
        self.enterContext(patch.object(queue, "NORMAL_SETTLE", 0))
        reset = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        self.enterContext(patch.object(ocr, "quotas", return_value={
            k: {"reset_time":reset, "remaining_fraction":0.9} for k in queue.THRESHOLDS}))
        self.workers = []
        def worker(*args):
            self.workers.append(agent())
            return nullcontext(self.workers[-1])
        self.enterContext(patch.object(ocr, "isolated", side_effect=worker))
        self.client = self.enterContext(patch.object(server, "client", Mock()))
        self.request = self.client.inventory_recognition

    def enqueue(self, command):
        with queue.session(OWNER) as state:
            queue.enqueue(state, queue.targets(command))

    def test_queue_isolates_batches_and_keeps_selection(self):
        self.enqueue("/recognize-inventory 11\n/recognize-inventory 12 dtype=1 jid=13 recognition_id=5 sheets=30,31")
        def response(body):
            if body["action"] == "exchange":
                return dict(page(), recognition_id=body.get("recognition_id", 4))
            self.assertEqual([r["image_id"] for r in body["results"]], [30, 31])
            return dict(complete=True, recognition_id=body.get("recognition_id", 4))
        self.request.side_effect = response
        runner.drive(OWNER)
        with queue.session(OWNER) as state:
            self.assertIsNone(state["hold"])
            self.assertIsNone(queue.job(state))
        self.assertEqual(len(self.workers), 2)
        self.assertIsNot(self.workers[0], self.workers[1])
        self.assertEqual(self.request.call_count, 4)
        from velikie_opisi_mcp.ocr_monitor import events
        stages = [event["kind"] for event in reversed(events(OWNER))]
        self.assertEqual(stages, ["quota", "agent", "exchange", "read", "save", "submit", "complete"] * 2)
        for call in self.request.call_args_list[2:]:
            self.assertEqual(call.args[0]["sheet_ids"], [30, 31])
            self.assertEqual(call.args[0]["jid"], 13)
        self.assertFalse(list(self.directory.rglob("results.json")))

    def test_lost_receipt_uses_checkpoint(self):
        self.enqueue("/recognize-inventory 11")
        self.request.side_effect = [page(), RuntimeError("lost"), dict(complete=True)]
        runner.drive(OWNER)
        with queue.session(OWNER) as state:
            self.assertEqual(state["hold"], "lost")
            self.assertIsNotNone(queue.checkpoint(queue.job(state)))
            state["hold"] = None
        runner.drive(OWNER)
        self.assertEqual(len(self.workers), 1)
        self.assertEqual(self.request.call_args_list[-1], self.request.call_args_list[-2])
        from velikie_opisi_mcp.ocr_monitor import events
        self.assertEqual([e["kind"] for e in events(OWNER)[:4]], ["complete", "resubmit", "quota", "error"])

    def test_second_rejection_stops(self):
        self.enqueue("/recognize-inventory 11")
        refused = dict(complete=False, retry=[dict(image_id=30, error="bad")])
        self.request.side_effect = [page(), refused, page(), refused]
        runner.drive(OWNER)
        with queue.session(OWNER) as state:
            self.assertIn("bad", state["hold"])
        self.assertEqual(len(self.workers), 2)

    def test_tree_preview_checks_rows_before_apply(self):
        task = dict(review_id=11, target=dict(inventory_id=3, dtype=1))
        window = dict(stage="preview", summary=dict(source_rows=5, added=0, manual=0),
                      reviewed=2, total=2, batch_id="b"*32, image_id=30)
        self.request.return_value = dict(tree_review=window, result_rows=6, recognition_id=11)
        with self.assertRaises(ValueError):
            runner.review(task, runner.DEFAULT_MODEL, "low")
        self.request.return_value["result_rows"] = 5
        runner.review(task, runner.DEFAULT_MODEL, "low")
        self.assertIn("usage_snapshot", self.request.call_args.args[0])
        self.assertEqual(json.loads(self.request.call_args.args[0]["results"][0]["text"]), [{"action":"apply"}])

    def test_tree_review_isolated_before_preview(self):
        task = dict(review_id=11, target=dict(inventory_id=3, dtype=1))
        window = dict(stage="review", prompt="Rules", tasks=[dict(id="0")], batch_id="e"*32, image_id=2)
        self.request.side_effect = [dict(tree_review=window, recognition_id=11), dict(recognition_id=11)]
        worker = agent()
        worker.ask.return_value = '[{"id":"0","action":"manual"}]'
        with patch.object(ocr, "isolated", return_value=nullcontext(worker)):
            runner.review(task, runner.DEFAULT_MODEL, "low")
        self.assertIn("usage_snapshot", self.request.call_args.args[0])
        self.assertEqual([c.args[0]["action"] for c in self.request.call_args_list], ["status", "submit"])
