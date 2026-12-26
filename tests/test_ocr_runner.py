import base64
import io
from contextlib import nullcontext
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, Mock

from PIL import Image
from velikie_opisi_mcp import ocr_canvas

from velikie_opisi_mcp import antigravity_queue as queue, ocr_agent as ocr, ocr_monitor, ocr_runner as runner, server


class DesktopLoginTests(unittest.TestCase):
    def test_uses_current_login_before_searching_for_desktop(self):
        with patch.object(ocr, "login_status", return_value=True), patch.object(ocr, "desktop_bus_addresses") as desktop:
            self.assertEqual(ocr.require_login(use_desktop=True), {})
        desktop.assert_not_called()

    def test_uses_signed_in_desktop_and_keeps_existing_environment(self):
        key = "DBUS_SESSION_BUS_ADDRESS"
        current = {"HOME": "test-home", key: "unix:path=user-bus"}
        desktop = "unix:path=desktop-bus"
        with patch.object(ocr, "environment", return_value=current), \
                patch.object(ocr, "desktop_bus_addresses", return_value=[current[key], desktop]), \
                patch.object(ocr, "login_status", side_effect=[False, True]) as status:
            self.assertEqual(ocr.require_login(use_desktop=True), {key: desktop})
        self.assertEqual([call.args[0] for call in status.call_args_list], [current, {**current, key: desktop}])
        self.assertEqual(current[key], "unix:path=user-bus")

    def test_still_requires_login_when_desktop_is_signed_out(self):
        with patch.object(ocr, "desktop_bus_addresses", return_value=["unix:path=desktop-bus"]), \
                patch.object(ocr, "cli", return_value="agy"), \
                patch.object(ocr.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)) as run:
            with self.assertRaises(ocr.LoginRequired):
                ocr.require_login(use_desktop=True)
        self.assertEqual(run.call_count, 2)

    def test_rechecks_the_desktop_bus_without_ssh_session_markers(self):
        key = "DBUS_SESSION_BUS_ADDRESS"
        current = {"HOME": "test-home", key: "unix:path=desktop-bus", "SSH_CONNECTION": "example"}
        with patch.object(ocr, "environment", return_value=current), \
                patch.object(ocr, "desktop_bus_addresses", return_value=[current[key]]), \
                patch.object(ocr, "login_status", side_effect=[False, True]) as status:
            self.assertEqual(ocr.require_login(use_desktop=True), {key: current[key], "SSH_CONNECTION": None})
        self.assertEqual(status.call_args.args[0], {"HOME": "test-home", key: current[key]})

    def test_discovers_only_own_graphical_antigravity(self):
        with TemporaryDirectory() as directory:
            proc = Path(directory)
            for pid in range(1, 7):
                path = proc / str(pid)
                path.mkdir()
                (path / "comm").write_bytes(b"other\n" if pid == 3 else b"antigravity\n")
                home = b"other-home" if pid == 4 else b"test-home"
                address = b"tcp:remote" if pid == 6 else f"unix:path=bus-{pid}".encode()
                display = b"" if pid == 5 else b"wayland-0"
                (path / "environ").write_bytes(b"HOME=" + home + b"\0WAYLAND_DISPLAY=" + display
                                               + b"\0DBUS_SESSION_BUS_ADDRESS=" + address + b"\0")
            stat = Path.stat

            def process_stat(path, **kwargs):
                if path.parent == proc:
                    return Mock(st_uid=2000 if path.name == "2" else 1000)
                return stat(path, **kwargs)

            with patch.object(ocr.sys, "platform", "linux"), patch.object(os, "geteuid", return_value=1000, create=True), \
                    patch.object(ocr, "Path", return_value=proc), patch.object(ocr.Path, "home", return_value="test-home"), \
                    patch.object(Path, "stat", process_stat):
                self.assertEqual(list(ocr.desktop_bus_addresses()), ["unix:path=bus-1"])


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
    def test_punctuation_for_saved_tree_and_text_prompts_only_in_documents(self):
        for dtype, schema in [(1, "parentNodeId"), (1, {"fields": ["text"]}), (0, None)]:
            worker = agent()
            ocr.recognize(worker, dict(page(), dtype=dtype, document_schema=schema,
                                        prompt="Исправляй только пунктуацию."))
            sent = worker.ask.call_args.args[0][0]["text"]
            self.assertEqual("уезд, Поповская волость, село" in sent, dtype == 1)
            self.assertEqual("Параскеву" in sent, dtype == 1)
            for rule in ("Сохраняй авторскую пунктуацию.", "Орфографию, пунктуацию и регистр букв НЕ меняй"):
                ocr.recognize(worker, dict(page(), dtype=dtype, document_schema=schema, prompt=rule))
                sent = worker.ask.call_args.args[0][0]["text"]
                self.assertIn(rule, sent)
                self.assertNotIn("Поповская волость", sent)
                self.assertNotIn("Точки на конце поля", sent)

    def test_saved_metric_prompt_without_schema(self):
        worker = agent()
        prompt = "Расшифруй метрическую книгу. dtid=1. Об умерших. Сохрани сокращения и переносы строк в блоках."
        ocr.recognize(worker, dict(page(), dtype=1, prompt=prompt))
        sent = worker.ask.call_args.args[0][0]["text"]
        self.assertNotIn("переносы строк в блоках", sent)
        self.assertIn("Общую надпись повтори", sent)
        self.assertIn("поперёк листа", sent)
        self.assertIn("и. д. псаломщика", sent)
        self.assertIn("«младенческ.»", sent)
        for term in ("1об.-2", "пореформенная", "дополнительно", "именительном падеже", "«крестьянина»"):
            self.assertIn(term, sent)

    def test_number_rules_for_saved_metric_prompt(self):
        for kind in ("", "Тип документа — ревизская сказка"):
            worker = agent()
            prompt = kind + "\n[МК dtid=1 листы=1] №+пол"
            ocr.recognize(worker, dict(page(), dtype=1, prompt=prompt))
            sent = worker.ask.call_args.args[0][0]["text"]
            self.assertEqual("1м, 2ж" in sent, not kind)
            self.assertEqual("1m, 2w" in sent, not kind)
            self.assertIn("имена и отчества", sent)

    def test_metric_abbreviations(self):
        for source, expected in [
            ("и И. д. Псаломщика Алексей Маркин", "и и. д. псаломщика Алексей Маркин"),
            ("и. д. псаломщик Алексей Маркин", "и. д. псаломщика Алексей Маркин"),
            ("с И. об. псаломщиком А. Маркиным", "с и. об. псаломщика А. Маркиным"),
            ("И. Д. Маркин", "И. Д. Маркин"), ("псаломщик А. Маркин", "псаломщик А. Маркин"),
            ("младенческ", "младенческ."), ("младенч.", "младенч."), ("от слаб", "от слаб."),
            ("младенческой", "младенческой"), ("был слаб", "был слаб"),
        ]:
            self.assertEqual(ocr._metric_abbreviations(source), expected)
        for prompt, expected in [("Об умерших", "младенческ"), ("[МК dtid=1]", "младенческ."),
                                 ("[МК dtid=1] Сохраняй авторскую пунктуацию.", "младенческ")]:
            worker = agent()
            worker.ask.return_value = json.dumps([{"fdiid": 30, "fields": {"f21": "младенческ"}},
                                                   {"fdiid": 31, "empty": True}])
            result = ocr.recognize(worker, dict(page(), dtype=1, document_schema="fields", prompt=prompt))
            self.assertEqual(json.loads(result[0]["text"])[0]["fields"]["f21"], expected)

    def test_only_indexed_document_fields_get_line_break_cleanup(self):
        row = {"fdiid": 30, "dtid": 5, "f4": "Алексан-\nдра", "fields": {"f7": "Ива-\r\n  нова",
               "f8": "Нижне-\nЛомовский", "f9": "Ростов-\nна-Дону", "f10": "И. П. Петров"}}
        for dtype, schema, indexed in [(1, "fields", True), (1, {"fields": ["text"]}, False), (0, None, False)]:
            worker = agent()
            worker.ask.return_value = json.dumps([row, {"fdiid": 31, "empty": True}])
            result = ocr.recognize(worker, dict(page(), dtype=dtype, document_schema=schema))
            actual = json.loads(result[0]["text"])[0]
            self.assertEqual(actual["f4"], "Александра" if indexed else row["f4"])
            self.assertEqual(actual["fields"]["f7"], "Иванова" if indexed else row["fields"]["f7"])
            for name in ("f8", "f9", "f10"):
                self.assertEqual(actual["fields"][name], row["fields"][name])
            self.assertEqual("1об.-2" in worker.ask.call_args.args[0][0]["text"], indexed)

    def test_prompt_deadline_stops_stream_and_discards_partial_output(self):
        worker = object.__new__(ocr.Agent)
        worker.process = Mock()
        worker.messages = ocr.queue.Queue()
        worker.messages.put({"id": 1, "result": {"stopReason": "end_turn"}})
        worker.serial = 0
        worker.chunks = ["["]
        with self.assertRaisesRegex(ocr.PromptTimeout, "^wait_prompt$"):
            worker.request("session/prompt", {}, timeout=0)
        worker.process.terminate.assert_called_once()
        with self.assertRaises(TimeoutError):
            worker.request("session/new", {}, timeout=0)

    def test_busy_empty_workspace_does_not_interrupt_review(self):
        with TemporaryDirectory() as folder, patch.object(ocr.tempfile, "TemporaryDirectory") as factory, \
                patch.object(ocr.time, "sleep"), patch.object(Path, "rmdir") as remove:
            factory.return_value.name = folder
            busy = PermissionError(13, "busy", folder)
            busy.winerror = 32
            factory.return_value.cleanup.side_effect = busy
            remove.side_effect = [busy, None]
            with ocr.agent_workspace() as cwd:
                self.assertEqual(cwd, folder)
            self.assertEqual(remove.call_count, 2)
            remove.side_effect = busy
            with self.assertRaisesRegex(ValueError, "original"):
                with ocr.agent_workspace():
                    raise ValueError("original")
            (Path(folder) / "file").touch()
            with self.assertRaises(PermissionError):
                with ocr.agent_workspace():
                    pass

    def test_workspace_keeps_other_cleanup_errors(self):
        with patch.object(ocr.tempfile, "TemporaryDirectory") as factory:
            factory.return_value.name = "folder"
            factory.return_value.cleanup.side_effect = PermissionError(13, "denied", "folder")
            with self.assertRaises(PermissionError):
                with ocr.agent_workspace():
                    pass

    def test_media_limit_counts_base64_bytes_over_all_turns_before_sending(self):
        self.assertEqual(ocr.MAX_INLINE_MEDIA, 25165824)
        worker = object.__new__(ocr.Agent)
        worker.turns, worker.id, worker.chunks = 0, OWNER, []
        def reply(*args, **kwargs):
            worker.chunks.append("[]")
            return {"stopReason": "end_turn"}
        worker.request = Mock(side_effect=reply)
        images = [ocr.image(base64.b64encode(bytes(n)).decode()) for n in (1, 2, 3)]
        with patch.object(ocr, "MAX_INLINE_MEDIA", 12):
            worker.ask(images[:2] + [ocr.text("context")])
            worker.ask(images[2:])
            with self.assertRaises(ocr.MediaLimit):
                worker.ask(images[:1])
            self.assertEqual(worker.request.call_count, 2)
            worker.media_bytes = 0
            with self.assertRaises(ocr.MediaLimit):
                worker.ask(images + images[:1])
            self.assertEqual(worker.request.call_count, 2)

    def test_oversized_details_include_context_and_do_not_reach_cli(self):
        worker = agent()
        worker.ask.return_value = '{"crops":[]}'
        details = [(30, (0, 0, 1, 1), "YWI=")]
        with patch.object(ocr_canvas, "instruction", return_value=""), \
                patch.object(ocr_canvas, "render", return_value=details), \
                patch.object(ocr, "MAX_INLINE_MEDIA", 12):
            with self.assertRaises(ocr.MediaLimit):
                ocr.recognize(worker, dict(page(), allow_image_processing=True))
        worker.ask.assert_called_once()

    def test_single_sheet_keeps_originals_and_prioritizes_its_own_details(self):
        report = Mock()
        context = (32, (0, 0, 1, 1), "YWI=")
        target = (30, (0, 0, 1, 1), "YQ==")
        self.assertEqual(ocr.fit_details([context, target], 4, [30], report), [target])
        report.assert_called_once_with("limit_details", fragments=1)
        self.assertEqual(ocr.fit_details([context, target], 8, [30], None), [context, target])
        self.assertEqual(ocr.fit_details([context, target], 0, [30], None), [])

    def test_dns_requires_only_lookup_errors_in_current_turn(self):
        with TemporaryDirectory() as folder:
            worker = object.__new__(ocr.Agent)
            worker.logs = Path(folder)
            worker.id = OWNER
            worker.chunks = []
            worker.turns = 0
            def request(*args, **kwargs):
                worker.chunks.append("request failed")
                return {"stopReason": "end_turn"}
            worker.request = request
            prompt = dict(type="USER_INPUT")
            error = dict(type="ERROR_MESSAGE", error="dial tcp: lookup example.invalid: i/o timeout")
            log = worker.logs / "transcript_full.jsonl"
            log.write_text("\n".join(map(json.dumps, [prompt] + [error]*8)), encoding="utf-8")
            with self.assertRaisesRegex(ocr.NetworkFailure, "^wait_dns$"):
                worker.ask([])
            worker.turns = 2
            self.assertIsNone(worker.completed_retry(""))
            with log.open("a", encoding="utf-8") as out:
                out.write("\n" + "\n".join(map(json.dumps, [prompt, error, dict(error, error="other")])))
            self.assertIsNone(worker.completed_retry(""))

    def test_invalid_parameters_only_before_streaming(self):
        worker = object.__new__(ocr.Agent)
        worker.serial = 0
        worker.messages = Mock()
        worker._send = Mock()
        for chunks, code, expected in [([], -32602, ocr.InvalidPrompt), (["partial"], -32602, RuntimeError),
                                       ([], -32603, RuntimeError)]:
            worker.chunks = chunks
            worker.messages.get.return_value = dict(id=worker.serial + 1, error=dict(code=code, message="private"))
            with self.assertRaises(expected) as caught:
                worker.request("session/prompt", {})
            self.assertIs(type(caught.exception), expected)
            self.assertNotIn("private", str(caught.exception))

    def test_only_rejected_multi_sheet_details_can_split(self):
        batch = dict(page(), images=self.scans(), allow_image_processing=True)
        worker = agent()
        crops = '{"crops":[[30,0,0,10,10]]}'
        worker.ask.side_effect = [ocr.InvalidPrompt(), crops, ocr.InvalidPrompt(), crops, ocr.InvalidPrompt()]
        with self.assertRaises(ocr.InvalidPrompt):
            ocr.recognize(worker, batch)
        with self.assertRaises(ocr.EmptyResponse):
            ocr.recognize(worker, batch)
        with self.assertRaises(ocr.InvalidPrompt):
            ocr.recognize(worker, dict(batch, target_image_ids=[30], images=batch["images"][:1], context_image_id=None))
        self.assertEqual(worker.ask.call_count, 5)

    def test_only_completed_retry_from_current_turn_can_replace_broken_stream(self):
        with TemporaryDirectory() as folder:
            worker = object.__new__(ocr.Agent)
            worker.logs = Path(folder)
            worker.turns = 0
            worker.id = OWNER
            worker.chunks = []
            broken = '[{"fdiid":30,"f1":"partial'
            valid = '{"crops":[[30,0,0,10,10]]}'
            def request(*args, **kwargs):
                worker.chunks.extend([broken, "\n", valid])
                return {"stopReason": "end_turn"}
            worker.request = request
            prompt = {"type":"USER_INPUT"}
            failed = dict(type="PLANNER_RESPONSE", source="MODEL", status="ERROR", content=broken)
            done = dict(failed, status="DONE", content=valid)
            def write(steps):
                (worker.logs / "transcript_full.jsonl").write_text("\n".join(map(json.dumps, steps)), encoding="utf-8")
            write([prompt, failed, {"type":"ERROR_MESSAGE"}, done])
            self.assertEqual(worker.ask([]), valid)
            stream = broken + "\n" + valid
            self.assertIsNone(worker.completed_retry(stream + "garbage"))
            worker.turns = 2
            self.assertIsNone(worker.completed_retry(stream))
            write([prompt, done, prompt, failed, done])
            self.assertEqual(worker.completed_retry(stream), valid)
            for final in (failed, dict(done, content=broken), dict(done, error="blocked")):
                write([prompt, done, prompt, failed, final])
                self.assertIsNone(worker.completed_retry(stream))
            write([prompt, done, prompt, done, done])
            self.assertIsNone(worker.completed_retry(stream))

    def test_filter_diagnostic_requires_current_turn_and_no_valid_retry(self):
        worker = object.__new__(ocr.Agent)
        worker.id, worker.chunks, worker.turns = OWNER, [], 0
        def request(*args, **kwargs):
            worker.chunks.extend(['[{"title":"cut', '\n', 'refused'])
            return {"stopReason":"end_turn"}
        worker.request = request
        blocked = dict(type="ERROR_MESSAGE", content="A response attempt was blocked by content safety filters")
        with patch.object(ocr.time, "sleep"), patch.object(worker, "current_steps", return_value=[blocked]):
            with self.assertRaises(ocr.ContentBlocked):
                worker.ask([])
            with patch.object(worker, "completed_retry", return_value="[]"):
                self.assertEqual(worker.ask([]), "[]")
        with patch.object(ocr.time, "sleep"), patch.object(worker, "current_steps", return_value=[]):
            with self.assertRaises(json.JSONDecodeError):
                worker.ask([])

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
        self.assertIn("2000 px", first[0]["text"])
        self.assertIn("x,y,w,h=(0, 5, 60, 30)", second[1]["text"])
        self.assertIn("x,y,w,h=(0, 0, 26, 14)", second[3]["text"])
        for pos, sheet, size, channel in [(1, 31, (60, 120), 2), (3, 30, (52, 28), 0)]:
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
        specs = list(ocr_canvas.plan(sources, [[30, 40, 180, 680, 800, 2]] * 8))
        self.assertEqual(len(specs), 8)
        self.assertTrue(all(1 <= scale < 2 for _, _, scale, _, _ in specs))
        self.assertLessEqual(sum(int(w*s) * int(h*s) for _, (_, _, w, h), s, _, _ in specs), 24_000_000)

    def test_margin_before_scale_and_rotation(self):
        with io.BytesIO() as data:
            Image.new("L", (1400, 2400)).save(data, "JPEG")
            scans = [dict(image_id=30, image_base64=base64.b64encode(data.getvalue()))]
        details = ocr_canvas.render(scans, [[30, 900, 1600, 500, 800, 4, 90], [30, 0, 0, 1200, 2400, 2]])
        self.assertEqual([d[1] for d in details], [(775, 1400, 625, 1000), (0, 0, 1400, 2400)])
        for _, _, data in details:
            with Image.open(io.BytesIO(base64.b64decode(data))) as img:
                self.assertEqual(max(img.size), 2000)

    def test_each_sheet_gets_the_same_zoom_as_in_isolation(self):
        with io.BytesIO() as data:
            Image.new("L", (800, 2000)).save(data, "JPEG")
            sources = {i: base64.b64encode(data.getvalue()) for i in range(10)}
        crops = [[i, 40, 180, 680, 600, 2] for i in sources]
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

    def test_quoted_sheet_ids_must_match_targets_exactly(self):
        worker = agent()
        worker.ask.return_value = '[{"fdiid":"30","caseNumFull":"277"},{"fdiid":"31","empty":true}]'
        rows = ocr.recognize(worker, page())
        self.assertEqual(json.loads(rows[0]["text"]), [{"fdiid": 30, "caseNumFull": "277"}])
        self.assertTrue(rows[1]["empty"])
        for invalid in ("32", "030", "30 ", "+30", "30.0", None, True, 30.0):
            worker.ask.return_value = json.dumps([{"fdiid": invalid}, {"fdiid": 31}])
            with self.subTest(invalid=invalid), self.assertRaises(ocr.ModelResponseError):
                ocr.recognize(worker, page())

    def test_missing_or_unexpected_sheet_is_not_silently_accepted(self):
        worker = agent()
        for raw, detail in (
            ('[]', 'Нет результата для листа fdiid=30'),
            ('[{"fdiid":30}]', 'Нет результата для листа fdiid=31'),
            ('[{"fdiid":32}]', 'Запись №1 ссылается на лист вне текущей пачки'),
            ('[{}]', 'В записи №1 отсутствует целочисленный fdiid'),
            ('[{"fdiid":30,"empty":true},{"fdiid":30}]', 'Лист fdiid=30 отмечен пустым и содержит записи'),
            ('{"text":"not rows"}', 'Модель должна вернуть JSON-массив объектов с записями'),
        ):
            worker.ask.return_value = raw
            with self.assertRaisesRegex(ocr.OcrValidationError, detail):
                ocr.recognize(worker, page())

    def test_environment(self):
        with patch.dict("os.environ", {"VO_API_KEY":"", "GEMINI_API_KEY":"", "GOOGLE_APPLICATION_CREDENTIALS":""}):
            self.assertFalse(set(ocr.environment()) & {"VO_API_KEY", "GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"})

    def test_unavailable_quota_with_valid_login_has_no_readings(self):
        failure = subprocess.CompletedProcess([], 1, b"", b"Usage request failed")
        with patch.object(ocr, "cli", return_value="agy"), \
                patch.object(ocr.subprocess, "run", return_value=failure), \
                patch.object(ocr, "login_status", return_value=True):
            self.assertEqual(ocr.quotas(), {})


class ControllerTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.enterContext(patch.object(queue, "queue_file", return_value=self.directory / "queue.sqlite3"))
        self.enterContext(patch("tempfile.gettempdir", return_value=folder.name))
        reset = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        self.enterContext(patch.object(ocr, "quotas", return_value={
            k: {"reset_time":reset, "remaining_fraction":0.9} for k in queue.QUOTA_BUCKETS}))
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

    def test_provider_quota_error_pauses_even_with_positive_usage(self):
        self.enqueue("/recognize-inventory 30 recognition_id=42")
        now = int(datetime.now(timezone.utc).timestamp())
        with (
            patch.object(runner.time, "time", return_value=now),
            patch.object(runner, "batch", side_effect=RuntimeError("quota exhausted resets in 25m")),
        ):
            runner.drive(OWNER, once=True)
        with queue.session(OWNER) as state:
            self.assertFalse(state["hold"])
            self.assertIsNone(state["active"])
            self.assertEqual(queue.job(state)["target"]["recognition_id"], 42)
            self.assertEqual(state["next_check_at"], now + 25 * 60)
            self.assertEqual(state["quota_wait"]["reset_at"], now + 25 * 60)
            # The usage provider can still return a positive sample after rejection.
            self.assertEqual(queue.claim(state, now + 1, ocr.quotas())["reason"], "quota_exhausted")

    def controls(self):
        self.client.site = "test"
        self.enterContext(patch("velikie_opisi_mcp.client.Client", return_value=self.client))
        self.enterContext(patch.object(ocr, "cli"))
        self.login = self.enterContext(patch.object(ocr, "require_login", return_value={}))
        self.monitor = self.enterContext(patch.object(runner, "launch_monitor", return_value="http://127.0.0.1:1234/example/"))
        return self.enterContext(patch.object(runner.subprocess, "Popen"))

    def test_monitor_resume_keeps_the_checkpoint_if_cli_login_is_required(self):
        spawn = self.controls()
        self.enqueue("/recognize-inventory 30 recognition_id=42")
        with queue.session(OWNER) as state:
            state.update(site="test", hold="auth")
            queue.job(state)["batch_id"] = "a"*32
        self.login.side_effect = ocr.LoginRequired("auth")
        result = server.inventory_recognition_queue("resume", OWNER, with_monitor=False)
        self.assertTrue(result["login_required"])
        spawn.assert_not_called()
        self.assertEqual(runner.control("status", OWNER)["hold"], "auth")
        self.login.side_effect = None
        self.login.return_value = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=desktop-bus"}
        result = server.inventory_recognition_queue("resume", OWNER, with_monitor=False)
        self.assertTrue(result["started"])
        self.assertEqual(result["current"]["batch_id"], "a"*32)
        self.assertNotIn("monitor_url", result)
        self.monitor.assert_not_called()
        self.login.assert_called_with(use_desktop=True)
        self.assertEqual(spawn.call_args.kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"], "unix:path=desktop-bus")

    def test_monitor_one_uses_desktop_login_and_only_starts_one_batch(self):
        spawn = self.controls()
        command = "/recognize-inventory 30 recognition_id=42"
        self.enqueue(command)
        self.enqueue("/recognize-inventory 31 recognition_id=43")
        with queue.session(OWNER) as state:
            state.update(site="test", hold="auth")
            queue.job(state)["batch_id"] = "a" * 32
        self.login.side_effect = ocr.LoginRequired("auth")
        result = server.inventory_recognition_queue("one", OWNER, [command], run_choice="continue", with_monitor=False)
        self.assertTrue(result["login_required"])
        self.request.assert_not_called()
        spawn.assert_not_called()
        self.assertEqual(runner.control("status", OWNER)["hold"], "auth")

        self.login.side_effect = None
        self.login.return_value = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=desktop-bus", "SSH_CONNECTION": None}
        self.request.return_value = dict(recognition_id=42)
        with patch.dict(os.environ, {"SSH_CONNECTION": "example"}):
            result = server.inventory_recognition_queue("one", OWNER, [command], run_choice="continue", with_monitor=False)
        self.assertTrue(result["started"])
        self.assertEqual(result["pending"], 2)
        self.assertEqual(result["current"]["batch_id"], "a" * 32)
        self.login.assert_called_with(use_desktop=True)
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.args[0][-1], "one")
        self.assertEqual(spawn.call_args.kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"], "unix:path=desktop-bus")
        self.assertNotIn("SSH_CONNECTION", spawn.call_args.kwargs["env"])

    def test_monitor_labels_follow_the_object_without_becoming_ocr_arguments(self):
        self.controls()
        self.request.side_effect = [
            dict(recognition_id=51, object_label={"cipher": "Архив ф.5 оп.2 д.7", "title": "Книга записей"}),
            dict(recognition_id=52, object_label={"cipher": "Архив ф.5 оп.3"}),
        ]
        result = runner.control("start", OWNER, ["/recognize-inventory 12 dtype=1", "/recognize-inventory 13"])
        target = result["current"]["target"]
        self.assertEqual(target, {"inventory_id": 12, "dtype": 1, "jid": None, "recognition_id": 51})
        runner.record(OWNER, "read", target)
        snapshot = ocr_monitor.snapshot(OWNER, scoped=True)
        expected = "Документ №12 · Архив ф.5 оп.2 д.7 · Книга записей"
        self.assertEqual(snapshot["queues"][0]["name"], expected)
        self.assertEqual(snapshot["events"][0]["name"], expected)
        with queue.session(OWNER) as state:
            state["jobs"][0]["done"] = True
        self.assertEqual(ocr_monitor.snapshot(OWNER, scoped=True)["queues"][0]["name"], "Опись №13 · Архив ф.5 оп.3")
        self.assertEqual(ocr_monitor.snapshot(OWNER, scoped=True)["events"][0]["name"], expected)

    def test_reconcile_skips_only_confirmed_cancelled_runs_without_launching(self):
        spawn = self.controls()
        self.enqueue("/recognize-inventory 12 recognition_id=51\n/recognize-inventory 13 recognition_id=52\n"
                     "/recognize-inventory 14 recognition_id=53")
        with queue.session(OWNER) as state:
            state.update(site="test", hold="paused_by_user")
        self.request.side_effect = [dict(recognition_id=51, cancelled=True),
                                    dict(recognition_id=52, complete=True),
                                    dict(recognition_id=51, cancelled=True)]
        self.assertEqual(runner.control("reconcile", OWNER), {"cancelled": [51]})
        self.assertEqual(runner.control("reconcile", OWNER), {"cancelled": []})
        self.assertEqual(self.request.call_count, 3)
        for call in self.request.call_args_list:
            self.assertEqual(call.args[0]["action"], "status")
        with queue.session(OWNER) as state:
            self.assertTrue(state["jobs"][0]["cancelled"])
            self.assertEqual(queue.job(state)["target"]["recognition_id"], 52)
            self.assertFalse(state["jobs"][2]["done"])
            self.assertEqual(state["hold"], "paused_by_user")
        spawn.assert_not_called()

    def test_new_effort_requires_explicit_choice_and_preserves_paused_queue(self):
        spawn = self.controls()
        old = dict(recognition_id=51, recognized=10, total=136, effort="low")
        self.request.return_value = old
        with queue.session(OWNER) as state:
            state.update(site="test", hold="paused_by_user", effort="low", notification_chat=OWNER)
            queue.enqueue(state, queue.targets("/recognize-inventory 12 dtype=1 recognition_id=51"))
            queue.job(state)["receipt"] = old
        prompt = runner.control("start", OWNER, ["/recognize-inventory 12 dtype=1"], "medium")
        self.assertTrue(prompt["choice_required"])
        self.assertIn("recognition_id=51", prompt["commands"][0])
        self.assertTrue(runner.control("resume", OWNER, effort="medium")["choice_required"])
        spawn.assert_not_called()
        self.monitor.assert_not_called()
        self.request.side_effect = [old, dict(source_recognition_id=51, recognition_id=52)]
        fresh = runner.control("start", OWNER, prompt["commands"], "medium", run_choice="new")
        self.assertNotEqual(fresh["conversation"], OWNER)
        self.assertEqual(fresh["current"]["target"]["recognition_id"], 52)
        self.assertEqual(fresh["monitor_url"], self.monitor.return_value)
        self.monitor.assert_called_once_with(fresh["conversation"])
        self.assertIsNone(fresh["last_receipt"])
        self.assertEqual(self.request.call_args.args[0]["action"], "restart")
        with queue.session(OWNER) as state:
            self.assertEqual(queue.job(state)["receipt"], old)
            self.assertEqual(state["hold"], "paused_by_user")
        with queue.session(fresh["conversation"]) as state:
            self.assertEqual(state["effort"], "medium")
            self.assertEqual(state["notification_chat"], OWNER)
        spawn.assert_called_once()

    def test_open_monitor_without_starting_worker_or_contacting_site(self):
        spawn = self.controls()
        self.enqueue("/recognize-inventory 12 dtype=1 recognition_id=51")
        result = runner.control("monitor", OWNER)
        self.assertEqual(result, {"conversation": OWNER, "monitor_url": self.monitor.return_value})
        self.monitor.assert_called_once_with(OWNER)
        spawn.assert_not_called()
        self.request.assert_not_called()

    def test_monitor_failure_is_reported_without_failing_queue_start(self):
        spawn = self.controls()
        self.request.return_value = dict(recognition_id=51)
        self.monitor.side_effect = runner.MonitorStartError("startup timed out")
        result = runner.control("start", OWNER, ["/recognize-inventory 12 recognition_id=51"])
        self.assertTrue(result["started"])
        self.assertEqual(result["monitor_error"], "startup timed out")
        self.assertEqual(runner.control("monitor", OWNER)["monitor_error"], "startup timed out")
        spawn.assert_called_once()

    def test_continue_from_site_and_cancel_are_bound_to_exact_id(self):
        self.controls()
        commands = ["/recognize-inventory 12 dtype=1 recognition_id=51 sheets=30,31 resume=1",
                    "/recognize-inventory 13 recognition_id=53"]
        self.request.side_effect = [dict(recognition_id=51, recognized=1), dict(recognition_id=53)]
        started = runner.control("one", OWNER, commands)
        self.assertEqual(started["pending"], 2)
        with queue.session(OWNER) as state:
            task = queue.claim(state, runner.time.time(), ocr.quotas())
        with self.assertRaises(ValueError):
            runner.control("cancel", OWNER, recognition_id=53)
        self.request.side_effect = [RuntimeError("offline"), dict(recognition_id=51, cancelled=True, recognized=1)]
        with self.assertRaises(RuntimeError):
            runner.control("cancel", OWNER, recognition_id=51)
        with self.assertRaises(ValueError):
            runner.control("resume", OWNER)
        with self.assertRaises(RuntimeError):
            runner.checkpoint(OWNER, task["ticket"], "a"*32, [], {})
        receipt = runner.control("cancel", OWNER, recognition_id=51)
        self.assertTrue(receipt["cancelled"])
        self.assertEqual(receipt, runner.control("cancel", OWNER, recognition_id=51))
        self.assertEqual(self.request.call_args.args[0]["action"], "cancel")
        self.assertEqual(self.request.call_args.args[0]["sheet_ids"], [30,31])
        state = runner.control("status", OWNER)
        self.assertEqual(state["hold"], "paused_by_user")
        self.assertEqual(state["current"]["target"]["recognition_id"], 53)
        self.assertEqual(state["pending"], 1)
        with self.assertRaises(ValueError):
            runner.accept(OWNER, task["ticket"], dict(complete=True))

    def test_cancel_interrupts_model_wait(self):
        worker = object.__new__(ocr.Agent)
        worker.process = Mock()
        worker.serial = 0
        worker.check_cancelled = lambda: True
        with self.assertRaises(RuntimeError):
            worker.request("session/prompt", {})
        worker.process.terminate.assert_called_once()
        worker.process.stdin.write.assert_not_called()

    def test_cancel_does_not_relabel_a_concurrently_finished_run(self):
        self.controls()
        self.enqueue("/recognize-inventory 12 dtype=1 recognition_id=51")
        with queue.session(OWNER) as state:
            state.update(site="test")
        self.request.return_value = dict(recognition_id=51, cancelled=False, complete=True)
        receipt = runner.control("cancel", OWNER, recognition_id=51)
        self.assertTrue(receipt["complete"])
        self.assertFalse(receipt["cancelled"])
        self.assertIsNone(runner.control("status", OWNER)["hold"])

    def test_legacy_command_gets_pinned_before_first_exchange(self):
        self.controls()
        self.request.return_value = dict(recognition_id=51, recognized=0)
        result = runner.control("start", OWNER, ["/recognize-inventory 12 dtype=1"])
        self.assertEqual(result["current"]["target"]["recognition_id"], 51)
        self.request.side_effect = [dict(page(), recognition_id=51), dict(complete=True, recognition_id=51)]
        runner.drive(OWNER)
        for call in self.request.call_args_list[1:]:
            self.assertEqual(call.args[0]["recognition_id"], 51)
        with self.assertRaises(ValueError):
            runner.control("resume", OWNER)

    def test_legacy_resume_uses_receipt_never_latest(self):
        self.controls()
        self.enqueue("/recognize-inventory 12 dtype=1")
        with queue.session(OWNER) as state:
            state.update(site="test", hold="paused_by_user")
            queue.job(state)["receipt"] = dict(recognition_id=61, recognized=10)
        self.assertEqual(runner.control("status", OWNER)["current"]["target"]["recognition_id"], 61)
        runner.control("resume", OWNER)
        self.request.side_effect = [dict(page(), recognition_id=61), dict(complete=True, recognition_id=61)]
        runner.drive(OWNER)
        self.assertEqual([call.args[0]["recognition_id"] for call in self.request.call_args_list], [61, 61])

    def test_legacy_cancel_recovers_only_matching_log_batch(self):
        spawn = self.controls()
        self.enqueue("/recognize-inventory 12 dtype=1")
        batch = "f" * 32
        with queue.session(OWNER) as state:
            state.update(site="test", hold="paused_by_user")
            item = queue.job(state)
            item["batch_id"] = batch
            target = item["target"]
        runner.record(OWNER, "read", target, "a"*32, recognition_id=21)
        runner.record(OWNER, "read", dict(target, dtype=0), batch, recognition_id=22)
        runner.record("22345678-1234-1234-1234-123456789000", "read", target, batch, recognition_id=23)
        with self.assertRaises(ValueError):
            runner.control("cancel", OWNER, recognition_id=22)
        with self.assertRaises(ValueError):
            runner.control("resume", OWNER)
        spawn.assert_not_called()
        self.request.assert_not_called()
        runner.record(OWNER, "read", target, batch, recognition_id=24)
        self.assertEqual(runner.control("status", OWNER)["current"]["target"]["recognition_id"], 24)
        with queue.session(OWNER) as state:
            self.assertNotIn("recognition_id", queue.job(state)["target"])
        self.request.return_value = dict(recognition_id=24, cancelled=True)
        runner.control("cancel", OWNER, recognition_id=24)
        self.assertEqual(self.request.call_args.args[0]["recognition_id"], 24)
        self.assertEqual(runner.control("status", OWNER)["hold"], "cancelled")
        with self.assertRaises(ValueError):
            runner.control("resume", OWNER)

    def test_legacy_conflict_does_not_guess_run(self):
        self.controls()
        self.enqueue("/recognize-inventory 12 dtype=1")
        with queue.session(OWNER) as state:
            state.update(site="test", hold="paused_by_user")
            item = queue.job(state)
            item.update(receipt=dict(recognition_id=12), batch_id="b"*32)
            runner.record(OWNER, "read", item["target"], item["batch_id"], recognition_id=13)
        with self.assertRaises(ValueError):
            runner.control("cancel", OWNER, recognition_id=12)
        self.request.assert_not_called()

    def test_whole_inventory_uses_carbon_low_even_after_resume(self):
        self.controls()
        self.request.return_value = dict(recognition_id=51, recognized=0, total=2)
        runner.control("start", OWNER, ["/recognize-inventory 11 recognition_id=51"], effort="high")
        with queue.session(OWNER) as state:
            self.assertEqual(state["effort"], "low")
            state.update(hold="paused_by_user", effort="high")
        self.assertTrue(runner.control("resume", OWNER, effort="medium")["started"])
        with queue.session(OWNER) as state:
            self.assertEqual(state["effort"], "low")
            state.pop("effort")
        self.request.side_effect = [dict(page(), recognition_id=51), dict(complete=True, recognition_id=51)]
        runner.drive(OWNER)
        ocr.isolated.assert_called_once_with("gemini-4-carbon", "low")

    def test_carbon_low_is_per_task_for_inventory_review_in_a_mixed_queue(self):
        self.enqueue("/recognize-inventory 11 recognition_id=51\n/recognize-inventory 12 dtype=1 recognition_id=52"
                     "\n/recognize-inventory 13 jid=7 recognition_id=53\n/recognize-inventory 14 recognition_id=54 sheets=30,31")
        with queue.session(OWNER) as state:
            state.update(model="custom-model", effort="medium")
            state["jobs"][0]["review_id"] = 51
        self.request.side_effect = [dict(complete=True, recognition_id=i) for i in (52, 53, 54)]
        with patch.object(runner, "review", return_value=dict(complete=True, recognition_id=51)) as review:
            runner.drive(OWNER)
        self.assertEqual(review.call_args.args[1:3], ("gemini-4-carbon", "low"))
        self.assertEqual([c.args for c in ocr.isolated.call_args_list],
                         [("gemini-4-carbon", "medium"), ("custom-model", "medium"), ("gemini-4-carbon", "medium")])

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

    def fake_clock(self, on_sleep=None):
        clock = [runner.time.time()]
        def advance(seconds):
            clock[0] += seconds
            if on_sleep:
                on_sleep()
        self.enterContext(patch.object(runner.time, "sleep", side_effect=advance))
        self.enterContext(patch.object(runner.time, "time", side_effect=lambda: clock[0]))
        return clock

    def test_dns_backoff_same_run_until_success(self):
        self.enqueue("/recognize-inventory 11 recognition_id=51")
        self.request.side_effect = [dict(page(), recognition_id=51)] * 7 + [dict(complete=True, recognition_id=51)]
        clock = self.fake_clock()
        start = clock[0]
        failures = [ocr.NetworkFailure("wait_dns")] * 6
        with patch.object(ocr, "recognize", side_effect=failures + [ocr.recognize(agent(), page())]):
            runner.drive(OWNER)
        self.assertEqual(clock[0] - start, 1710)
        self.assertEqual([c.args[0]["action"] for c in self.request.call_args_list], ["exchange"] * 7 + ["submit"])
        self.assertEqual({c.args[0]["recognition_id"] for c in self.request.call_args_list}, {51})
        waits = [e for e in reversed(ocr_monitor.events(OWNER)) if e["kind"] == "wait_dns"]
        self.assertEqual(len(waits), 6)
        for i, delay in enumerate((30, 60, 120, 300, 600, 600)):
            self.assertIn(f"№ {i+1}", waits[i]["detail"])
            self.assertIn(f"{delay} с", waits[i]["detail"])

    def test_media_limit_requests_smaller_batch_in_same_run(self):
        self.enqueue("/recognize-inventory 11 recognition_id=51")
        smaller = dict(page(), recognition_id=51, batch_id="b"*32,
                       images=page()["images"][:1], target_image_ids=[30], context_image_id=None)
        self.request.side_effect = [dict(page(), recognition_id=51),
                                    dict(recognition_id=51, can_retry=True, next_limit=1),
                                    smaller, dict(complete=True, recognition_id=51)]
        with patch.object(ocr, "recognize", side_effect=[ocr.MediaLimit(), [dict(image_id=30, empty=True, text="[]")]]):
            runner.drive(OWNER)
        bodies = [c.args[0] for c in self.request.call_args_list]
        self.assertEqual([b["action"] for b in bodies], ["exchange", "retry_empty", "exchange", "submit"])
        self.assertEqual({b["recognition_id"] for b in bodies}, {51})
        self.assertEqual(bodies[1]["batch_id"], "a"*32)
        self.assertEqual(bodies[3]["batch_id"], "b"*32)
        self.assertIn("split_media", [e["kind"] for e in ocr_monitor.events(OWNER)])

    def test_prompt_timeout_splits_batch_then_retries_single_sheet_in_same_run(self):
        self.enqueue("/recognize-inventory 11 recognition_id=51")
        smaller = dict(page(), recognition_id=51, batch_id="b"*32,
                       images=page()["images"][:1], target_image_ids=[30], context_image_id=None)
        self.request.side_effect = [dict(page(), recognition_id=51),
                                    dict(recognition_id=51, can_retry=True, next_limit=1),
                                    smaller, smaller, dict(complete=True, recognition_id=51)]
        self.fake_clock()
        with patch.object(ocr, "recognize", side_effect=[ocr.PromptTimeout(), ocr.PromptTimeout(),
                                                        [dict(image_id=30, empty=True, text="[]")]]):
            runner.drive(OWNER)
        bodies = [c.args[0] for c in self.request.call_args_list]
        self.assertEqual([b["action"] for b in bodies], ["exchange", "retry_empty", "exchange", "exchange", "submit"])
        self.assertEqual({b["recognition_id"] for b in bodies}, {51})
        self.assertEqual(bodies[1]["batch_id"], "a"*32)
        self.assertEqual(bodies[-1]["batch_id"], "b"*32)
        events = [e["kind"] for e in reversed(ocr_monitor.events(OWNER))]
        self.assertEqual([e for e in events if e in ("split_timeout", "wait_prompt", "prompt_retry")],
                         ["split_timeout", "wait_prompt", "prompt_retry"])

    def test_blocked_response_defers_only_current_run_without_submitting(self):
        self.enqueue("/recognize-inventory 11 recognition_id=51\n/recognize-inventory 12 recognition_id=52")
        self.request.side_effect = [dict(page(), recognition_id=51), dict(complete=True, recognition_id=52)]
        with patch.object(ocr, "recognize", side_effect=ocr.ContentBlocked("blocked")):
            runner.drive(OWNER)
        calls = [call.args[0] for call in self.request.call_args_list]
        self.assertEqual([(c["action"], c["recognition_id"]) for c in calls], [("exchange",51), ("exchange",52)])
        with queue.session(OWNER) as state:
            self.assertEqual(queue.deferred_job(state)["target"]["recognition_id"], 51)
            self.assertTrue(state["jobs"][1]["done"])
        self.assertIn("content_blocked", [e["kind"] for e in ocr_monitor.events(OWNER)])

    def test_bad_ocr_json_splits_the_issued_batch_without_submitting_partial_rows(self):
        self.enqueue("/recognize-inventory 11 recognition_id=51")
        smaller = dict(page(), recognition_id=51, batch_id="b"*32,
                       images=page()["images"][:1], target_image_ids=[30], context_image_id=None)
        self.request.side_effect = [dict(page(), recognition_id=51),
                                    dict(recognition_id=51, can_retry=True, next_limit=1),
                                    smaller, dict(complete=True, recognition_id=51)]
        error = json.JSONDecodeError("Invalid JSON", "partial rows", 0)
        with patch.object(ocr, "recognize", side_effect=[error, [dict(image_id=30, empty=True, text="[]")]]):
            runner.drive(OWNER)
        calls = [call.args[0] for call in self.request.call_args_list]
        self.assertEqual([call["action"] for call in calls], ["exchange", "retry_empty", "exchange", "submit"])
        self.assertEqual({call["recognition_id"] for call in calls}, {51})
        self.assertEqual(calls[-1]["batch_id"], "b"*32)
        self.assertIn("Некорректный JSON", " ".join(e["detail"] for e in ocr_monitor.events(OWNER)))

    def test_site_retry_exact_submit_and_reset_after_recovery(self):
        self.enqueue("/recognize-inventory 11")
        failed = server.ConnectionFailed("private")
        self.request.side_effect = [failed, page(), failed, failed, dict(complete=True)]
        clock = self.fake_clock()
        start = clock[0]
        runner.drive(OWNER)
        self.assertEqual(clock[0] - start, 120)
        self.assertEqual(len(self.workers), 1)
        self.assertEqual(self.request.call_args_list[2:], [self.request.call_args_list[2]]*3)
        self.assertNotIn("private", str(ocr_monitor.events(OWNER)))

    def test_pause_while_offline_retains_submit(self):
        self.enqueue("/recognize-inventory 11")
        self.request.side_effect = [page(), server.ConnectionFailed("private"), dict(complete=True)]
        def pause():
            with queue.session(OWNER) as state:
                state["hold"] = "paused_by_user"
        self.fake_clock(pause)
        runner.drive(OWNER)
        with queue.session(OWNER) as state:
            self.assertEqual(state["hold"], "paused_by_user")
            self.assertIsNone(state["active"])
            self.assertNotIn("next_check_at", state)
            self.assertIsNotNone(queue.checkpoint(queue.job(state)))
            state["hold"] = None
        runner.drive(OWNER)
        self.assertEqual(len(self.workers), 1)
        self.assertEqual(self.request.call_args_list[-1], self.request.call_args_list[-2])

    def test_quota_connection_recovers_before_first_batch(self):
        self.enqueue("/recognize-inventory 11")
        self.request.side_effect = [page(), dict(complete=True)]
        clock = self.fake_clock()
        start = clock[0]
        quota = ocr.quotas()
        ocr.quotas.side_effect = [ocr.NetworkFailure("wait_cli"), quota, quota]
        runner.drive(OWNER)
        self.assertEqual(clock[0] - start, 30)
        self.assertEqual(len(self.workers), 1)

    def test_unavailable_quota_waits_before_requesting_the_batch(self):
        self.enqueue("/recognize-inventory 11")
        self.request.side_effect = [page(), dict(complete=True)]
        quota = ocr.quotas()
        ocr.quotas.side_effect = [{}, quota]
        clock = self.fake_clock(lambda: self.request.assert_not_called())
        clock[0] = int(clock[0])
        start = clock[0]
        runner.drive(OWNER, once=True)
        self.assertEqual(clock[0] - start, queue.RECHECK)
        self.assertEqual(len(self.workers), 1)

    @patch.object(runner.ocr_cleanup, "release")
    def test_lost_receipt_uses_checkpoint(self, release):
        self.enqueue("/recognize-inventory 11")
        self.request.side_effect = [page(), RuntimeError("lost"), dict(complete=True, batch_id="a"*32, accepted_image_ids=[30, 31])]
        runner.drive(OWNER)
        release.assert_not_called()
        with queue.session(OWNER) as state:
            self.assertEqual(state["hold"], "lost")
            self.assertIsNotNone(queue.checkpoint(queue.job(state)))
            state["hold"] = None
        runner.drive(OWNER)
        self.assertEqual(len(self.workers), 1)
        self.assertEqual(self.request.call_args_list[-1], self.request.call_args_list[-2])
        release.assert_called_once()
        pending, receipt = release.call_args.args
        self.assertTrue(runner.ocr_cleanup.acknowledged(pending, receipt))
        self.assertEqual(pending["workers"], [OWNER])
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

    def test_document_review_standalone_does_not_request_new_images(self):
        self.controls()
        window = dict(stage="preview", summary=dict(source_rows=2, filled=1, manual=0),
                      reviewed=1, total=1, batch_id="a"*32, image_id=20)
        status = dict(recognition_id=11, complete=True, document_review=window, result_rows=2)
        self.request.return_value = status
        cmd = "/recognize-inventory 3 dtype=1 recognition_id=11 review=1"
        result = runner.control("start", OWNER, [cmd])
        self.assertEqual(result["current"]["review_id"], 11)
        runner.review(result["current"], runner.DEFAULT_MODEL, "low")
        self.assertEqual([c.args[0]["action"] for c in self.request.call_args_list], ["status", "status", "submit"])
        self.request.return_value = dict(recognition_id=11, complete=False)
        with self.assertRaises(ValueError):
            runner.control("start", OWNER, [cmd])
        with self.assertRaises(ValueError):
            runner.control("start", OWNER, [cmd], run_choice="new")

    def test_document_review_boundary_and_receipt(self):
        task = dict(review_id=11, target=dict(inventory_id=3, dtype=1))
        window = dict(stage="review", prompt="Review", tasks=[dict(id="0")], batch_id="e"*32, image_id=2,
                      scan_ids=[3], images=[dict(image_id=3, image_base64="test-image")])
        self.request.side_effect = [dict(document_review=window, recognition_id=11), dict(recognition_id=11)]
        worker = agent()
        worker.ask.return_value = '[{"id":"0","action":"fill"}]'
        with patch.object(ocr, "isolated", return_value=nullcontext(worker)):
            runner.review(task, runner.DEFAULT_MODEL, "low")
        parts = worker.ask.call_args.args[0]
        self.assertNotIn("test-image", str(parts[0]))
        self.assertEqual(parts[-1], ocr.image("test-image"))
        self.assertTrue(runner.review_pending(dict(document_review_pending=True)))

    def test_inventory_review_uses_current_scan_and_sends_a_bound_decision(self):
        task = dict(review_id=11, target=dict(inventory_id=3, dtype=0, jid=72))
        window = dict(stage="review", prompt="Review", tasks=[dict(id="0")], batch_id="e"*32, image_id=2,
                      scan_ids=[2], images=[dict(image_id=2, image_base64="test-image")])
        self.request.side_effect = [dict(inventory_review=window, recognition_id=11),
                                    dict(recognition_id=11, inventory_review_pending=True)]
        worker = agent()
        worker.ask.return_value = '[{"id":"0","edits":[],"fields":[],"languages":["RU"],"manual":0}]'
        with patch.object(ocr, "isolated", return_value=nullcontext(worker)):
            receipt = runner.review(task, runner.DEFAULT_MODEL, "low")
        self.assertTrue(runner.review_pending(receipt))
        self.assertEqual(worker.ask.call_args.args[0][-1], ocr.image("test-image"))
        submission = self.request.call_args.args[0]
        self.assertEqual((submission["recognition_id"], submission["batch_id"], submission["jid"]), (11, "e"*32, 72))
        self.assertEqual(submission["results"][0]["image_id"], 2)

    def test_review_retries_malformed_or_mismatched_answers_in_fresh_sessions(self):
        task = dict(review_id=11, target=dict(inventory_id=3, dtype=0))
        window = dict(stage="review", prompt="Review", tasks=[dict(id="25")], batch_id="a"*32, image_id=2,
                      scan_ids=[2], images=[dict(image_id=2, image_base64="image")])
        self.request.side_effect = [dict(inventory_review=window, recognition_id=11),
                                    dict(recognition_id=11, inventory_review_pending=True)]
        workers = [agent() for _ in range(3)]
        replies = ('Response unavailable', '[{"id":"24"}]',
                   '\ufeff[{"id":"25","edits":[],"fields":[],"languages":["RU"],"manual":0}]')
        for index, (worker, reply) in enumerate(zip(workers, replies), 1):
            worker.ask.return_value = reply
            worker.snapshot.return_value = dict(input_tokens=10 * index, output_tokens=index)
        with patch.object(ocr, "isolated", side_effect=[nullcontext(worker) for worker in workers]) as isolated:
            receipt = runner.review(task, runner.DEFAULT_MODEL, "low", OWNER)
        self.assertTrue(runner.review_pending(receipt))
        self.assertEqual(isolated.call_count, 3)
        self.assertTrue(all(worker.ask.call_args.args[0][-1] == ocr.image("image") for worker in workers))
        self.assertEqual([c.args[0]["action"] for c in self.request.call_args_list], ["status", "submit"])
        submitted = self.request.call_args.args[0]
        self.assertEqual(submitted["batch_id"], "a"*32)
        self.assertEqual(submitted["usage_snapshot"], dict(input_tokens=60, output_tokens=6))
        errors = [event for event in ocr_monitor.events(OWNER) if event["kind"] == "error"]
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(event["batch"] == "a"*32 for event in errors))

    def test_review_exhausts_five_bad_answers_without_submitting(self):
        task = dict(review_id=11, target=dict(inventory_id=3, dtype=1))
        window = dict(stage="review", prompt="Review", tasks=[dict(id="0")], batch_id="a"*32, image_id=2)
        self.request.return_value = dict(document_review=window, recognition_id=11)
        workers = [agent() for _ in range(5)]
        for worker in workers:
            worker.ask.return_value = '{"id":'
        with patch.object(ocr, "isolated", side_effect=[nullcontext(worker) for worker in workers]) as isolated:
            with self.assertRaises(runner.ReviewAttemptsExhausted) as exhausted:
                runner.review(task, runner.DEFAULT_MODEL, "low", OWNER)
        self.assertEqual(exhausted.exception.progress["attempts"], 5)
        self.assertEqual(isolated.call_count, 5)
        self.request.assert_called_once()
        self.assertEqual(self.request.call_args.args[0]["action"], "status")

    def test_review_defers_only_the_failing_inventory_and_resumes_it_explicitly(self):
        spawn = self.controls()
        self.enqueue("/recognize-inventory 30 recognition_id=51\n/recognize-inventory 31 recognition_id=52")
        with queue.session(OWNER) as state:
            state["site"] = "test"
            first = queue.job(state)
            first["review_id"] = 51
            first["review_failures"] = {"batch_id":"a"*32, "attempts":4, "tokens":{}, "issue":"response"}
        window = dict(stage="review", prompt="Review", tasks=[dict(id="25")], batch_id="a"*32, image_id=2,
                      scan_ids=[2], images=[dict(image_id=2, image_base64="scan")])
        self.request.side_effect = [dict(inventory_review=window, recognition_id=51),
                                    dict(page(), recognition_id=52), dict(complete=True, recognition_id=52)]
        bad, good = agent(), agent()
        bad.ask.return_value = 'broken JSON'
        with patch.object(ocr, "isolated", side_effect=[nullcontext(bad), nullcontext(good)]):
            runner.drive(OWNER)
        self.assertEqual([c.args[0]["recognition_id"] for c in self.request.call_args_list], [51, 52, 52])
        summary = ocr_monitor.snapshot(OWNER, scoped=True)["queues"][0]
        self.assertEqual((summary["done"], summary["deferred"], summary["current_run"]), (1, 1, 51))
        self.assertTrue(summary["can_resume"])
        with queue.session(OWNER) as state:
            self.assertIsNone(queue.job(state))
            self.assertEqual(queue.deferred_job(state)["review_failures"]["attempts"], 5)
        result = runner.control("resume", OWNER, link_monitor=False)
        self.assertTrue(result["started"])
        self.assertEqual(result["current"]["target"]["recognition_id"], 51)
        self.assertEqual(result["current"]["review_failures"]["attempts"], 0)
        spawn.assert_called_once()

    def test_interrupted_review_submission_replays_checkpoint_without_model_or_quota(self):
        spawn = self.controls()
        self.enqueue("/recognize-inventory 30 recognition_id=51")
        with queue.session(OWNER) as state:
            state["site"] = "test"
            queue.job(state)["review_id"] = 51
            task = queue.claim(state, runner.time.time(), ocr.quotas())
            state["active"]["controller"] = True
        window = dict(stage="review", prompt="Review", tasks=[dict(id="25")], batch_id="a"*32, image_id=2,
                      scan_ids=[2], images=[dict(image_id=2, image_base64="scan")])
        worker = agent()
        worker.ask.return_value = '[{"id":"25","edits":[],"fields":[],"languages":["RU"],"manual":0}]'
        with patch.object(ocr, "isolated", return_value=nullcontext(worker)), patch.object(
                runner, "call", side_effect=[dict(inventory_review=window), OSError("offline")]) as api:
            with self.assertRaises(OSError):
                runner.batch(OWNER, task, {}, runner.DEFAULT_MODEL, "low")
            original = api.call_args
        with queue.session(OWNER) as state:
            self.assertEqual(queue.job(state)["review_checkpoint"]["batch_id"], "a"*32)
        self.login.side_effect = ocr.LoginRequired("auth")
        resumed = runner.control("resume", OWNER, link_monitor=False)
        self.assertTrue(resumed["started"])
        self.assertNotIn("review_checkpoint", resumed["current"])
        spawn.assert_called_once()
        with patch.object(ocr, "isolated") as isolated, patch.object(ocr, "quotas") as quotas, patch.object(
                runner, "call", return_value=dict(complete=True, recognition_id=51, batch_id="a"*32)) as api:
            runner.drive(OWNER)
        isolated.assert_not_called()
        quotas.assert_not_called()
        self.assertEqual(api.call_args, original)
        with queue.session(OWNER) as state:
            self.assertTrue(state["jobs"][0]["done"])
            self.assertNotIn("review_checkpoint", state["jobs"][0])

    def test_inventory_review_translation_without_scan(self):
        task = dict(review_id=11, target=dict(inventory_id=3, dtype=0))
        row = dict(row=1, fields=dict(caseChapterShort="Особові справи"), check={},
                   editable=["caseChapterShort_transRu"])
        window = dict(stage="review", prompt="Translate", tasks=[dict(id="0", rows=[row], inspect_form=False)],
                      missing_fields=[], batch_id="a"*32, image_id=2, translation_only=True, scan_ids=[])
        self.request.side_effect = [dict(recognition_id=11, inventory_review=window),
                                    dict(recognition_id=11, inventory_review_pending=True)]
        worker = agent()
        edit = dict(row=1, fields=dict(caseChapterShort_transRu="Личные дела"))
        worker.ask.return_value = json.dumps([dict(id="0", edits=[edit], fields=[], languages=["UA"], manual=0)])
        with patch.object(ocr, "isolated", return_value=nullcontext(worker)):
            runner.review(task, runner.DEFAULT_MODEL, "low", OWNER)
        self.assertEqual(len(worker.ask.call_args.args[0]), 1)
        self.assertEqual(json.loads(self.request.call_args.args[0]["results"][0]["text"])[0]["edits"], [edit])

    def test_inventory_review_legacy_hidden_translations_and_monitor(self):
        task = dict(review_id=11, target=dict(inventory_id=3, dtype=0))
        source = dict(caseTitle="Original", caseRemark="Note", caseTitle_transRu="Saved")
        row = dict(row=1, fields=dict(caseTitle="Orig", caseRemark="Note"), check={})
        window = dict(stage="review", prompt="Check", tasks=[dict(id="0", rows=[row], inspect_form=True)],
                      missing_fields=["caseChapterSub"], batch_id="a"*32, image_id=2,
                      scan_ids=[2], images=[dict(image_id=2, image_base64="image")])
        self.request.side_effect = [
            dict(recognition_id=11, inventory_review=window, sheets=[], next_offset=50),
            dict(recognition_id=11, sheets=[dict(position=52, image_id=2)]),
            dict(recognition_id=11, sheets=[dict(image_id=2, rows=[source])]),
            dict(recognition_id=11, inventory_review_pending=True)]
        worker = agent()
        proposed = dict(caseTitle="Original", caseRemark="Override", caseTitle_transRu="Replacement",
                        caseRemark_transRu="Translation", caseChapterShort="Section", caseChapterSub="Unconfirmed")
        worker.ask.return_value = json.dumps([dict(id="0", edits=[dict(row=1, fields=proposed)],
                                                   fields=[], languages=["UA"], manual=0)])
        with patch.object(ocr, "isolated", return_value=nullcontext(worker)):
            runner.review(task, runner.DEFAULT_MODEL, "low", OWNER)
        prompt = worker.ask.call_args.args[0][0]["text"]
        self.assertNotIn("Saved", prompt)
        self.assertNotIn("caseTitle_transRu", prompt)
        self.assertIn("caseRemark_transRu", prompt)
        read = self.request.call_args_list[2].args[0]
        self.assertEqual((read["offset"], read["limit"], read["include_results"]), (51, 1, True))
        answer = json.loads(self.request.call_args.args[0]["results"][0]["text"])[0]
        self.assertEqual(answer["edits"], [dict(row=1, fields=dict(caseRemark_transRu="Translation",
                                                                 caseChapterShort="Section"))])
        self.assertEqual(answer["languages"], ["UA"])
        self.assertEqual(source["caseTitle_transRu"], "Saved")
        events = ocr_monitor.events(OWNER)
        self.assertEqual([e["kind"] for e in events], ["review_protected", "review_inventory"])
        self.assertEqual(events[-1]["stage"], "Сверка описи")
        runner.record(OWNER, "review", task["target"])
        self.assertEqual(ocr_monitor.events(OWNER)[0]["stage"], "Сверка описи")

    def test_inventory_review_respects_explicit_permissions_and_row_numbers(self):
        row = dict(row=41, editable=["caseDateBegin"], check={"caseDateBegin": "verify_year"})
        window = dict(tasks=[dict(rows=[row])], missing_fields=[])
        answer = dict(fields=[], languages=["RU"], edits=[dict(row=41, fields=dict(caseDateBegin="1869",
                                                                                caseTitle="Original"))])
        with patch.object(runner, "call") as api:
            runner.inventory_editable({}, {}, window)
            api.assert_not_called()
        self.assertEqual(runner.protect_inventory_fields(window, answer), 1)
        self.assertEqual(answer["edits"], [dict(row=41, fields=dict(caseDateBegin="1869"))])
        answer["edits"][0]["row"] = 1
        with self.assertRaises(ValueError):
            runner.protect_inventory_fields(window, answer)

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
