import base64
import io
from contextlib import nullcontext
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, Mock

from PIL import Image
from velikie_opisi_mcp import ocr_canvas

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
        request = '{"crops":[[30,0,0,10,10]]}'
        worker.ask.side_effect = [request, request]
        with patch("velikie_opisi_mcp.ocr_canvas.instruction", return_value=""), \
             patch("velikie_opisi_mcp.ocr_canvas.render", return_value=[]) as render:
            with self.assertRaises(ValueError):
                ocr.recognize(worker, dict(page(), allow_image_processing=True))
            self.assertEqual(worker.ask.call_count, 2)
            render.assert_called_once()
            ocr.recognize(agent(), dict(page(), allow_image_processing=True))
            render.assert_called_once()

    @staticmethod
    def scans():
        scans = []
        for i, color in enumerate(("red", "blue", "green"), 30):
            with io.BytesIO() as data:
                Image.new("RGB", (100, 80), color).save(data, "JPEG")
                scans.append(dict(image_id=i, image_base64=base64.b64encode(data.getvalue()).decode("ascii")))
        return scans

    def test_separate_details_keep_source_labels_and_order(self):
        worker = agent()
        worker.ask.side_effect = ['{"crops":[[31,10,10,40,20,2,90],[30,1,2,20,10]]}', worker.ask.return_value]
        batch = dict(page(), images=self.scans(), allow_image_processing=True)
        ocr.recognize(worker, batch)
        first, second = [call.args[0] for call in worker.ask.call_args_list]
        self.assertEqual([p["data"] for p in first if p["type"] == "image"],
                         [s["image_base64"] for s in batch["images"]])
        self.assertEqual(len(second), 5)
        for pos, sheet, size, channel in [(1, 31, (40, 80), 2), (3, 30, (40, 20), 0)]:
            self.assertIn(f"fdiid={sheet}", second[pos]["text"])
            with Image.open(io.BytesIO(base64.b64decode(second[pos+1]["data"]))) as img:
                self.assertEqual(img.size, size)
                self.assertGreater(img.getextrema()[channel][0], 245)

    def test_only_valid_rectangles_no_code_or_collages(self):
        scans = self.scans()
        bad = [[30, 31], [[30, 31], 0, 0, 5, 5], [30, 0, 0, 100, 81], [30, 0, 0, 1, 1, .5],
               [30, -1, 0, 5, 5], [33, 0, 0, 10, 10], [30, 0, 0, 1, False], [31, 0, 0, 1, 1, 2, 45]]
        self.assertEqual(ocr_canvas.render(scans, bad), [])
        worker = agent()
        worker.ask.return_value = "\x60\x60\x60javascript\nemit(canvas)\n\x60\x60\x60"
        with self.assertRaises(ValueError):
            ocr.recognize(worker, dict(page(), images=scans, allow_image_processing=True))
        worker.ask.assert_called_once()

    def test_pixel_budget_shared_among_details(self):
        with io.BytesIO() as data:
            Image.new("L", (800, 2000)).save(data, "JPEG")
            sources = {30: base64.b64encode(data.getvalue())}
        specs = list(ocr_canvas.plan(sources, [[30, 40, 180, 680, 1780, 2]] * 8))
        self.assertEqual(len(specs), 8)
        self.assertTrue(all(1 <= scale < 2 for _, _, scale, _, _ in specs))
        self.assertLessEqual(sum(int(680*s) * int(1780*s) for _, _, s, _, _ in specs), 24_000_000)

    def test_each_sheet_gets_the_same_zoom_as_in_isolation(self):
        with io.BytesIO() as data:
            Image.new("L", (800, 2000)).save(data, "JPEG")
            sources = {i: base64.b64encode(data.getvalue()) for i in range(10)}
        crops = [[i, 40, 180, 680, 1780, 2] for i in sources]
        self.assertEqual([s[2] for s in ocr_canvas.plan(sources, crops)], [2] * 10)
        mixed = [crops[0], crops[1]] * 8 + [crops[0], crops[2]]
        specs = list(ocr_canvas.plan(sources, mixed))
        self.assertEqual([s[0] for s in specs], [0, 1] * 8 + [2])
        for sheet in (0, 1, 2):
            single = [c for c in mixed if c[0] == sheet][:8]
            self.assertEqual([s for s in specs if s[0] == sheet], list(ocr_canvas.plan(sources, single)))

    def test_encoded_bytes_are_limited_per_sheet(self):
        scans = self.scans()
        crops = [[i, 0, 0, 10, 10] for i in (30, 31, 30, 31)]
        with patch.object(ocr_canvas, "MAX_BYTES_PER_SHEET", 1000):
            self.assertEqual([r[0] for r in ocr_canvas.render(scans, crops)], [30, 31])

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
