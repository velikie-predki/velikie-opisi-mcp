from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

from velikie_opisi_mcp import antigravity_queue as queue
from velikie_opisi_mcp import ocr_events as log, ocr_monitor as monitor, ocr_runner


OWNER = "12345678-1234-1234-1234-123456789000"


class MonitorTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(queue, "queue_file", return_value=Path(directory) / "queue.sqlite3"))

    def test_history_is_optional_and_read_only(self):
        empty = monitor.snapshot()
        self.assertEqual(empty["queues"], [])
        self.assertEqual(empty["events"], [])
        self.assertEqual(empty["overview"]["count"], 0)
        self.assertFalse(queue.queue_file().exists())
        self.assertFalse(log.log_file().exists())
        with queue.session(OWNER) as state:
            queue.enqueue(state, queue.targets("/recognize-inventory 30 dtype=1"))
            state["jobs"][0]["receipt"] = {"total_usage": [1, 2], "recognized": 4, "total": 8}
            state["hold"] = "untrusted text"
        old = queue.queue_file().read_bytes()
        data = monitor.snapshot()
        self.assertEqual(queue.queue_file().read_bytes(), old)
        self.assertEqual(data["queues"][0]["recognized"], 4)
        self.assertTrue(data["queues"][0]["hold"])
        self.assertNotIn("untrusted", json.dumps(data))

    def test_overview_counts_each_run_once_and_respects_scope(self):
        with queue.session(OWNER) as state:
            queue.enqueue(state, queue.targets("/recognize-inventory 30 recognition_id=42\n/recognize-inventory 31"))
            state["jobs"][0].update(done=True, receipt=dict(recognized=4, total=4, result_rows=12,
                                                          total_usage=dict(input_tokens=240)))
            state["jobs"][1]["planned_sheets"] = 8
        with queue.session(OWNER[:-1] + "1") as state:
            queue.enqueue(state, queue.targets("/recognize-inventory 32\n/recognize-inventory 33"))
            state["jobs"][0].update(deferred=True)
            state["jobs"][1].update(done=True, cancelled=True)
        self.assertEqual(monitor.snapshot()["overview"], dict(count=3, done=1, deferred=1, total=12,
                         unknown=1, accepted=4, rows=12, incoming=240, outgoing=None))
        self.assertEqual(monitor.snapshot(OWNER, scoped=True)["overview"]["count"], 2)
        progress = {q["owner"]: q["progress"] for q in monitor.snapshot()["queues"]}
        self.assertEqual(progress[OWNER], dict(count=2, done=1, total=12, accepted=4, unknown=0, documents=0))
        self.assertEqual(progress[OWNER[:-1] + "1"], dict(count=1, done=0, total=0, accepted=0, unknown=1, documents=0))

    def test_interrupted_controller_can_resume_with_its_original_batch(self):
        with queue.session(OWNER) as state:
            queue.enqueue(state, queue.targets("/recognize-inventory 30 recognition_id=42"))
            state["active"] = {"controller": True, "started_at": 1, "ticket": "original"}
            queue.job(state)["batch_id"] = "a" * 32
        log.record(OWNER, "read", {"inventory_id": 30, "recognition_id": 42})
        with closing(sqlite3.connect(queue.worker_lock_path(OWNER))) as lock:
            lock.execute("BEGIN IMMEDIATE")
            live = monitor.snapshot()["queues"][0]
            self.assertTrue(live["active"])
            self.assertFalse(live["can_resume"])
        stopped = monitor.snapshot()["queues"][0]
        self.assertTrue(stopped["can_resume"])
        self.assertFalse(stopped["active"])
        self.assertEqual((stopped["current_run"], stopped["batch"]), (42, "a" * 32))

    def test_quota_summary_uses_each_windows_reset(self):
        with queue.session(OWNER) as state:
            queue.enqueue(state, queue.targets("/recognize-inventory 30"))
            state["samples"] = {
                "gemini-5h": {"remaining": 0.35, "reset": 1_800_001_800},
                "gemini-weekly": {"remaining": 0.6, "reset": 1_800_440_400},
            }
        row = monitor.snapshot()["queues"][0]
        self.assertEqual((row["short"], row["short_reset_at"]), (35, 1_800_001_800))
        self.assertEqual((row["weekly"], row["weekly_reset_at"]), (60, 1_800_440_400))
        self.assertIsNone(row["quota_reset_at"])

    def test_events_are_scoped_and_do_not_include_arbitrary_text(self):
        other = OWNER[::-1]
        target = {"inventory_id": 30, "dtype": 1, "recognition_id": 42, "unknown": "private content"}
        log.record(other, "save", target, input_tokens=123, output_tokens=45)
        log.record(OWNER, "read", target, "a"*32, count=2, first=5, last=6, enhanced=1,
                   text="private content", issue="private content", total="private content")
        log.record(OWNER, "error", issue=log.reason(RuntimeError("private content")))
        results = monitor.events(OWNER)
        self.assertEqual([e["kind"] for e in results], ["error", "read"])
        self.assertIn("5–6", results[1]["detail"])
        self.assertEqual(results[1]["run"], 42)
        self.assertEqual(len(monitor.events(after=results[1]["id"])), 1)
        self.assertNotIn(b"private content", log.log_file().read_bytes())
        self.assertEqual(len(monitor.events()), 3)

    def test_logging_failure_is_nonfatal(self):
        with patch.object(log, "log_file", return_value=queue.queue_file().parent / "absent" / "events"):
            log.record(OWNER, "worker")

    def test_show_safe_validation_detail_without_logging_the_response(self):
        target = {"inventory_id": 30, "recognition_id": 42}
        log.record(OWNER, "error", target, "a" * 32, error=log.OcrValidationError("Нет результата для листа fdiid=5"))
        log.record(OWNER, "error", target, "a" * 32, error=json.JSONDecodeError("invalid", "private content", 2))
        log.record(OWNER, "error", target, "a" * 32, error=ValueError("private content"))
        generic, invalid_json, validation = monitor.events(OWNER)
        self.assertEqual(validation["detail"], "Нет результата для листа fdiid=5")
        self.assertEqual(invalid_json["detail"], "Некорректный JSON (строка 1, столбец 3)")
        self.assertEqual(generic["detail"], log.REASONS["invalid"])
        self.assertNotIn(b"private content", log.log_file().read_bytes())

    def test_mark_only_later_full_acceptance_for_the_same_batch_and_run(self):
        target = {"inventory_id": 30, "recognition_id": 42}
        batch = "a" * 32
        log.record(OWNER, "accepted", target, batch, accepted=1)
        log.record(OWNER, "error", target, batch, issue="invalid")
        other_queue = OWNER[::-1]
        log.record(other_queue, "complete", target, "b" * 32, accepted=1)
        log.record(other_queue, "complete", dict(target, recognition_id=43), batch, accepted=1)
        log.record(other_queue, "retry", target, batch, accepted=1, rejected=1)
        log.record(other_queue, "complete", target, batch, accepted=0)
        self.assertNotIn("accepted_later_at", monitor.events(OWNER, limit=1)[0])
        with patch.object(log.time, "time", return_value=1_820_000_000):
            log.record(other_queue, "review_next", target, batch, review_accepted=1)
        event = monitor.events(OWNER, limit=1)[0]
        self.assertEqual((event["kind"], event["accepted_later_at"]), ("error", 1_820_000_000))

    def test_manual_start_and_stop_only_controls_its_viewer(self):
        with queue.session(OWNER) as state:
            queue.enqueue(state, queue.targets("/recognize-inventory 30"))
        before = queue.queue_file().read_bytes()
        with monitor.server(OWNER) as independent:
            viewer = monitor.ManualMonitor()
            self.addCleanup(viewer.stop)
            self.assertIsNone(viewer.url)
            url = viewer.start()
            self.assertEqual(viewer.start(), url)
            address = urlsplit(url)
            with closing(HTTPConnection(address.netloc, timeout=3)) as connection:
                connection.request("GET", address.path + "data")
                reply = connection.getresponse()
                self.assertEqual(reply.status, 200)
                self.assertEqual(json.loads(reply.read())["queues"][0]["owner"], OWNER)
            viewer.stop()
            viewer.stop()
            self.assertIsNone(viewer.url)
            self.assertNotEqual(independent.socket.fileno(), -1)
            self.assertEqual(queue.queue_file().read_bytes(), before)
            self.assertNotEqual(viewer.start(), url)

    def test_launch_accepts_slow_startup_before_new_deadline(self):
        address = "http://127.0.0.1:1234/" + "a" * 32 + "/"
        process = subprocess.Popen(
            [sys.executable, "-c", f"import time; time.sleep(5.2); print({address!r}, flush=True); time.sleep(30)"],
            stdout=subprocess.PIPE,
        )
        try:
            with patch.object(monitor.subprocess, "Popen", return_value=process):
                self.assertEqual(monitor.launch(OWNER), address)
        finally:
            process.terminate()
            process.wait(timeout=3)

    def test_launch_reports_startup_failure(self):
        with patch.object(monitor.subprocess, "Popen", side_effect=OSError("private command")):
            with self.assertRaises(monitor.MonitorStartError) as error:
                monitor.launch(OWNER)
        self.assertNotIn("private command", str(error.exception))

    def test_desktop_controls_the_installed_user_service(self):
        runtime = queue.queue_file().parent
        with patch.object(monitor.os, "getuid", return_value=1000, create=True), patch.dict(
                "os.environ", {"XDG_RUNTIME_DIR": str(runtime), "DBUS_SESSION_BUS_ADDRESS": "desktop-bus"}):
            viewer = monitor.UserServiceMonitor()
            viewer.url_file.parent.mkdir()
            address = "http://127.0.0.1:1234/" + "a" * 32 + "/"
            calls = []

            def systemctl(command, **kwargs):
                calls.append(command)
                self.assertEqual(kwargs["env"]["XDG_RUNTIME_DIR"], str(runtime))
                self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", kwargs["env"])
                if command[2] == "start":
                    viewer.url_file.write_text(address + "\n", encoding="ascii")
                else:
                    viewer.url_file.unlink()

            with patch.object(monitor.subprocess, "run", side_effect=systemctl):
                self.assertIsNone(viewer.url)
                self.assertEqual(viewer.start(), address)
                viewer.stop()
                self.assertIsNone(viewer.url)
            self.assertEqual(calls, [["systemctl", "--user", verb, "velikie-opisi-ocr-monitor.service"]
                                     for verb in ("start", "stop")])

    def test_desktop_runtime_without_manager_uses_standard_runtime(self):
        desktop = queue.queue_file().parent / "desktop"
        standard = Path("/run/user/1000")
        with patch.object(monitor.os, "getuid", return_value=1000, create=True), patch.dict(
                "os.environ", {"XDG_RUNTIME_DIR": str(desktop), "DBUS_SESSION_BUS_ADDRESS": "desktop-bus"}):
            with patch.object(Path, "is_socket", autospec=True, side_effect=lambda path: path == standard / "systemd/private"):
                viewer = monitor.UserServiceMonitor()
            self.assertEqual(viewer.url_file, standard / monitor.UserServiceMonitor.name / "url")
            self.assertEqual(viewer.environment()["XDG_RUNTIME_DIR"], str(standard))
            self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", viewer.environment())

    def test_only_loopback_monitor_url_exposes_data(self):
        with monitor.server() as http:
            worker = threading.Thread(target=http.serve_forever, daemon=True)
            worker.start()
            try:
                def request(path, headers=None):
                    with closing(HTTPConnection(http.address, timeout=3)) as c:
                        c.request("GET", path, headers=headers or {})
                        response = c.getresponse()
                        return response.status, response.read()
                self.assertEqual(request("/")[0], 404)
                self.assertEqual(request(http.base, {"Host": "bad.invalid"})[0], 403)
                self.assertEqual(request(http.base)[0], 200)
                self.assertEqual(request(http.base+"data?bad")[0], 404)
                log.record(OWNER, "worker")
                self.assertEqual(json.loads(request(http.base+"data")[1])["events"][0]["kind"], "worker")
            finally:
                http.shutdown()
                worker.join(2)

    def test_queue_link_cannot_read_other_queues(self):
        other = OWNER[::-1]
        for owner in (OWNER, other):
            with queue.session(owner) as state:
                queue.enqueue(state, queue.targets("/recognize-inventory 30"))
            log.record(owner, "worker")
        with monitor.server(OWNER) as http:
            worker = threading.Thread(target=http.serve_forever, daemon=True)
            worker.start()
            try:
                def request(suffix):
                    with closing(HTTPConnection(http.address, timeout=3)) as connection:
                        connection.request("GET", http.base + suffix)
                        reply = connection.getresponse()
                        return reply.status, reply.read()

                for suffix in ("data", "data?" + OWNER):
                    status, body = request(suffix)
                    self.assertEqual(status, 200)
                    data = json.loads(body)
                    self.assertEqual([row["owner"] for row in data["queues"]], [OWNER])
                    self.assertEqual([row["owner"] for row in data["events"]], [OWNER])
                self.assertEqual(request("data?" + other)[0], 404)
            finally:
                http.shutdown()
                worker.join(2)

    def test_queue_controls_require_same_origin_and_the_matching_queue(self):
        other = OWNER[::-1]
        for owner in (OWNER, other):
            with queue.session(owner) as state:
                queue.enqueue(state, queue.targets("/recognize-inventory 30 recognition_id=42"))
                state["site"] = "https://inv.velikie.org"
        profile = {"command": "mcp-launcher"}
        with monitor.server(OWNER) as http, patch.object(ocr_runner, "control") as dispatch, \
                patch.object(monitor, "queue_profile", return_value=profile), \
                patch.object(monitor, "control_through_profile", new_callable=AsyncMock) as configured:
            worker = threading.Thread(target=http.serve_forever, daemon=True)
            worker.start()
            self.addCleanup(worker.join, 2)
            try:
                def request(action, *, owner=OWNER, run=None, origin=None, host=None, route=None):
                    with closing(HTTPConnection(http.address, timeout=3)) as conn:
                        conn.request("POST", route or http.base + "control",
                                     body=json.dumps(dict(owner=owner, action=action, recognition_id=run)),
                                     headers={"Content-Type":"application/json", "Host":host or http.address,
                                              "Origin":origin or "http://" + http.address})
                        reply = conn.getresponse()
                        return reply.status, reply.read()

                self.assertEqual(request("pause", origin="https://some-other-site.invalid")[0], 403)
                self.assertEqual(request("pause", host="bad.invalid")[0], 403)
                self.assertEqual(request("pause", route="/control")[0], 404)
                self.assertEqual(request("pause", owner=other)[0], 404)
                self.assertEqual(request("cancel")[0], 400)
                dispatch.assert_not_called()
                dispatch.return_value = {"active": True}
                self.assertEqual(request("pause")[0], 200)
                dispatch.assert_called_once_with("pause", conversation=OWNER, recognition_id=None,
                                                  site="https://inv.velikie.org", link_monitor=False)
                dispatch.reset_mock()
                configured.return_value = {"login_required": True}
                status, body = request("resume")
                self.assertEqual(status, 409)
                self.assertTrue(json.loads(body)["login_required"])
                dispatch.assert_not_called()
                configured.return_value = {"started": True}
                self.assertEqual(request("resume")[0], 200)
                configured.assert_awaited_with(profile, {"action": "resume", "conversation": OWNER, "with_monitor": False})
                configured.return_value = {"cancelled": True}
                self.assertEqual(request("cancel", run=42)[0], 200)
                configured.assert_awaited_with(profile, {"action": "cancel", "conversation": OWNER, "with_monitor": False,
                                                       "recognition_id": 42})
                dispatch.assert_not_called()
            finally:
                http.shutdown()
