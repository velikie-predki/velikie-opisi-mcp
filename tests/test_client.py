import asyncio
import base64
import hashlib
import json
import logging
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from velikie_opisi_mcp.client import ApiError, Client, ConnectionFailed, SessionExpired
from velikie_opisi_mcp import server
logging.getLogger("httpx").setLevel(logging.WARNING)


class InterruptedBody(httpx.SyncByteStream):
    def __iter__(self):
        yield b'{"result":'
        raise httpx.ReadTimeout("response body interrupted after headers")


class ClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"VO_API_KEY": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def make(self, handler):
        client = Client("https://example.test", httpx.MockTransport(handler))
        self.addCleanup(client.close)
        return client

    def test_login_keeps_secret_out_of_tool_arguments_result_and_url(self):
        seen = []
        def handle(req):
            seen.append(req)
            action = req.url.params["api_action"]
            data = {"csrf": "new" if action == "login" else "old", "authenticated": action == "login",
                    "email": "alice@example.test", "key": "test-key"}
            return httpx.Response(200, json={"success": True, "result": data})
        c = self.make(handle)
        with patch.dict(os.environ, {"VO_API_KEY": "test-key"}):
            with patch.object(server, "client", c):
                result = server.login()
        self.assertEqual(result, {"authenticated": True})
        self.assertEqual(c.csrf, "new")
        self.assertEqual(seen[1].headers["X-VO-CSRF"], "old")
        self.assertEqual(seen[1].headers["X-VO-API-Key"], "test-key")
        self.assertNotIn("X-VO-API-Key", seen[0].headers)
        self.assertNotIn("test-key", str(seen[1].url))
        self.assertEqual(seen[1].content, b"")

    def test_no_retry_on_uncertain_write(self):
        calls = []
        def handle(req):
            calls.append(req)
            raise httpx.ReadTimeout("lost", request=req)
        c = self.make(handle); c.csrf = "x"; c.authenticated = True
        with self.assertRaisesRegex(ApiError, "not retried"):
            c.ajax("crudProjectList", {"crud": "c"}, rows=[{}])
        self.assertEqual(len(calls), 1)

    def test_process_images_refreshes_session_before_the_only_resize_request(self):
        seen = []

        def handle(req):
            action = req.url.params["api_action"]
            seen.append(action)
            if action == "session":
                return httpx.Response(200, json={"authenticated": False, "csrf": "anonymous"})
            if action == "login":
                self.assertEqual(req.headers["X-VO-CSRF"], "anonymous")
                return httpx.Response(200, json={"authenticated": True, "csrf": "fresh", "sysBuild": 118})
            self.assertEqual(req.url.params["action"], "resizeInit")
            self.assertEqual(req.url.params["uploadProcessId"], "88")
            self.assertEqual(req.url.params["skipLeftInSpread"], "0")
            self.assertEqual(req.headers["X-VO-CSRF"], "fresh")
            return httpx.Response(200, json={"processId": 99})

        c = self.make(handle)
        c.csrf, c.authenticated, c.auto_login = "old", True, False
        with patch.dict(os.environ, {"VO_API_KEY": "fixture"}), patch.object(server, "client", c):
            self.assertEqual(server.process_images(42, 0, {"uploadProcessId": 88}), {"processId": 99})
        self.assertEqual(seen, ["session", "session", "login", "ajax"])

    def test_process_images_defaults_null_and_preserves_explicit_skip_left(self):
        for skip_left, expected in ((None, "0"), (0, "0"), (1, "1")):
            with self.subTest(skip_left=skip_left):
                seen = []

                def handle(req):
                    api_action = req.url.params["api_action"]
                    if api_action == "session":
                        return httpx.Response(200, json={"authenticated": True, "csrf": "fresh"})
                    self.assertEqual(req.url.params["action"], "resizeInit")
                    self.assertEqual(req.url.params["splitSpread"], "1")
                    seen.append(req.url.params["skipLeftInSpread"])
                    return httpx.Response(200, json={"processId": 99})

                c = self.make(handle)
                c.auto_login = False
                with patch.object(server, "client", c):
                    self.assertEqual(
                        server.process_images(42, 1, {"splitSpread": 1, "skipLeftInSpread": skip_left}),
                        {"processId": 99},
                    )
                self.assertEqual(seen, [expected])

    def test_process_images_does_not_send_resize_without_csrf(self):
        seen = []

        def handle(req):
            seen.append(req.url.params["api_action"])
            return httpx.Response(200, json={"authenticated": True})

        c = self.make(handle)
        with patch.object(server, "client", c):
            with self.assertRaisesRegex(ToolError, "Запрос на обработку не отправлен"):
                server.process_images(42, 0, {})
        self.assertEqual(seen, ["session"])

    def test_process_images_reports_csrf_and_transport_failures_without_replay(self):
        scenarios = (("csrf", "до запуска обработки"), ("transport", "началась ли обработка"))
        for scenario, message in scenarios:
            with self.subTest(scenario=scenario):
                seen = []

                def handle(req):
                    action = req.url.params["api_action"]
                    seen.append(action)
                    if action == "session":
                        return httpx.Response(200, json={"authenticated": True, "csrf": "fresh"})
                    if scenario == "transport":
                        raise httpx.ReadTimeout("lost", request=req)
                    return httpx.Response(403, json={"error": "Сессия истекла. Переподключитесь."},
                                          headers={"Set-Cookie": "VOMCPSESSID=fixture-replacement; Path=/"})

                c = self.make(handle)
                c.auto_login = False
                c.cookies.set("VOMCPSESSID", "fixture-old")
                with patch.object(server, "client", c):
                    if scenario == "csrf":
                        with self.assertLogs("velikie_opisi_mcp.client", "WARNING") as logs:
                            with self.assertRaisesRegex(ToolError, message):
                                server.process_images(42, 0, {})
                        self.assertIn("sent_session_cookie=True, received_session_cookie=True", logs.output[0])
                        self.assertNotIn("fixture-", logs.output[0])
                    else:
                        with self.assertRaisesRegex(ToolError, message):
                            server.process_images(42, 0, {})
                self.assertEqual(seen, ["session", "ajax"])

    async def test_recognition_starts_with_key_and_finishes_without_status_call(self):
        seen = []
        ticket = '1' * 32

        def handle(req):
            self.assertEqual(req.url.params['api_action'], 'inventory_recognition')
            seen.append(req)
            body = json.loads(req.content)
            self.assertEqual(body['max_targets'], 50)
            if body['batch_id'] is None:
                self.assertEqual(req.headers['X-VO-API-Key'], 'fixture-key')
                return httpx.Response(200, json={'result': {
                    'batch_id': ticket, 'prompt': 'full prompt', 'inventory_schema': {'language': 'RU'},
                    'images': [{'image_id': 1, 'image_base64': '/9j/'}],
                    'mcp_session': {'csrf': 'new', 'authenticated': True, 'sysBuild': 123},
                }}, headers={'Set-Cookie': 'VOMCPSESSID=fixture; Path=/'})
            self.assertEqual(body['batch_id'], ticket)
            self.assertEqual(body['results'], [{'image_id': 1, 'text': '[]', 'empty': True}])
            self.assertNotIn('X-VO-API-Key', req.headers)
            self.assertEqual(req.headers['X-VO-CSRF'], 'new')
            self.assertEqual(req.headers['Cookie'], 'VOMCPSESSID=fixture')
            return httpx.Response(200, json={'result': {'complete': True, 'images': [],
                'receipt': {'recognized': 1, 'total': 1, 'result_rows': 0}, 'total_usage': {'input_tokens': 40}}})

        c = self.make(handle)
        with patch.dict(os.environ, {'VO_API_KEY': 'fixture-key'}), patch.object(server, 'client', c):
            first = await server.inventory_recognition_exchange(101)
            last = await server.inventory_recognition_exchange(101, ticket, [server.RecognitionSheetResult(
                image_id=1, text='[]', empty=True)])
        self.assertEqual(len(seen), 2)
        self.assertNotIn('fixture-key', str(seen[0].url))
        self.assertNotIn(b'fixture-key', seen[0].content)
        initial = json.loads(first[0].text)
        self.assertNotIn('mcp_session', initial)
        self.assertEqual(initial['prompt'], 'full prompt')
        self.assertEqual(first[-1].mime_type, 'image/jpeg')
        self.assertEqual(json.loads(last[0].text)['receipt']['recognized'], 1)
        self.assertEqual(c.build, {'sysBuild': 123})

    async def test_large_recognition_reply_uses_files_and_recovers_the_same_batch(self):
        inventory = 101
        first, second = 'a' * 32, 'b' * 32
        jpeg = b"\xff\xd8\xff\xd9"
        requests = []

        def handle(req):
            body = json.loads(req.content)
            requests.append(body)
            next_batch = first if body['batch_id'] is None else second
            image_id = 12 if next_batch == first else 13
            response = {
                'batch_id': next_batch, 'target_image_ids': [image_id], 'context_image_id': None, 'prompt': 'prompt',
                'images': [{'image_id': image_id, 'image_base64': base64.b64encode(jpeg).decode('ascii')}],
            }
            if 'X-VO-API-Key' in req.headers:
                response['mcp_session'] = {'csrf': 'fixture', 'authenticated': True}
            return httpx.Response(200, json={'result': response})

        client = self.make(handle)
        with (tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'VO_API_KEY': 'fixture'}),
              patch.object(server, 'client', client), patch.object(server.tempfile, 'gettempdir', return_value=root),
              patch.object(server, 'MAX_INLINE_RECOGNITION_IMAGE_BYTES', 7)):
            initial = await server.inventory_recognition_exchange(inventory, image_delivery='auto')
            fallback = await server.inventory_recognition_exchange(inventory, image_delivery='files')
            self.assertEqual(len(initial), 1)
            self.assertEqual(initial, fallback)
            meta = json.loads(initial[0].text)
            self.assertEqual(meta['batch_id'], first)
            self.assertEqual(meta['target_image_ids'], [12])
            self.assertNotIn('image_base64', initial[0].text)
            image = Path(meta['image_files'][0]['file'])
            self.assertEqual(image.read_bytes(), jpeg)
            result = Path(meta['results_file'])
            result.write_text(json.dumps([{'image_id': 12, 'text': '[]', 'empty': True}]), encoding='utf-8')
            next_result = await server.inventory_recognition_exchange(inventory, first, results_file=str(result), image_delivery='files')
            self.assertFalse(image.exists())
            self.assertTrue(result.exists())
            next_meta = json.loads(next_result[0].text)
            self.assertEqual(next_meta['batch_id'], second)
            next_scan = Path(next_meta['image_files'][0]['file'])
            self.assertEqual(next_scan.read_bytes(), jpeg)
            self.assertEqual(server.inventory_recognition_release(inventory, second), {'released': True})
            self.assertFalse(next_scan.exists())
        self.assertEqual([request['batch_id'] for request in requests], [None, None, first])
        self.assertTrue(all('image_delivery' not in request for request in requests))

    async def test_recognition_retries_the_same_submission_with_requested_delays(self):
        expected_delays = [1, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 1800, 1800]
        ticket = "a" * 32
        requests = []

        def handle(req):
            requests.append(req.content)
            if len(requests) == 1:
                # The site might have accepted a submission before the response was lost.
                raise httpx.ReadError("connection lost", request=req)
            if len(requests) in (2, 3):
                return httpx.Response(500 if len(requests) == 2 else 200, json={
                    "success": False, "error": "Ошибка сервера."})
            if len(requests) <= len(expected_delays):
                return httpx.Response(503, text="temporarily unavailable")
            return httpx.Response(200, json={"result": {"complete": True}})

        client = self.make(handle)
        client.authenticated = True
        client.csrf = "test-csrf"
        results = [server.RecognitionSheetResult(image_id=1, text="[]", empty=True)]
        with (patch.object(server, "client", client), patch.object(server, "sleep", new_callable=AsyncMock) as wait,
              self.assertLogs(server.__name__, level="WARNING")):
            self.assertEqual(await server.inventory_recognition_submit(101, ticket, results), {"complete": True})
        self.assertEqual([call.args[0] for call in wait.await_args_list], expected_delays)
        self.assertEqual(len(requests), len(expected_delays) + 1)
        self.assertEqual(len(set(requests)), 1)
        self.assertEqual(json.loads(requests[0])["batch_id"], ticket)

    async def test_login_limit_retries_same_batch_with_server_or_legacy_delay(self):
        requests = []

        def handle(request):
            requests.append(request.content)
            if len(requests) <= 2:
                headers = {"Retry-After": "32"} if len(requests) == 1 else {}
                return httpx.Response(403, headers=headers, json={
                    "error": "Слишком много попыток входа. Повторите через 15 минут."})
            return httpx.Response(200, json={"result": {"complete": True}})

        client = self.make(handle)
        client.authenticated = True
        client.csrf = "test-csrf"
        waits = []
        token = server.recognition_wait.set(lambda attempt, delay: waits.append((attempt, delay)))
        try:
            with patch.object(server, "client", client):
                await server._inventory_recognition(101, "exchange")
        finally:
            server.recognition_wait.reset(token)
        self.assertEqual(waits, [(1, 32), (2, 900)])
        self.assertEqual(len(set(requests)), 1)

    async def test_recognition_does_not_retry_an_access_error(self):
        client = self.make(lambda req: httpx.Response(403, json={"error": "access denied"}))
        client.authenticated = True
        client.csrf = "test-csrf"
        with patch.object(server, "client", client), patch.object(server, "sleep", new_callable=AsyncMock) as wait:
            with self.assertRaisesRegex(ToolError, "access denied"):
                await server.inventory_recognition_exchange(101)
        wait.assert_not_awaited()

    async def test_cancelling_a_wait_stops_recognition_retries(self):
        requests = []
        sleeping = asyncio.Event()

        def handle(req):
            requests.append(req)
            return httpx.Response(502)

        async def pause(delay):
            sleeping.set()
            await asyncio.Future()

        client = self.make(handle)
        client.authenticated = True
        client.csrf = "test-csrf"
        with (patch.object(server, "client", client), patch.object(server, "sleep", side_effect=pause),
              self.assertLogs(server.__name__, level="WARNING")):
            task = asyncio.create_task(server.inventory_recognition_exchange(101))
            await asyncio.wait_for(sleeping.wait(), timeout=1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(len(requests), 1)

    async def test_live_benchmark_handoff_keeps_the_next_batch_out_of_the_worker_context(self):
        first_ticket, second_ticket, run_token = ("1" * 32, "2" * 32, "3" * 32)
        calls = []

        def batch(ticket, ids, context=None):
            return {"inventory_id": 222259, "batch_id": ticket, "prompt": f"prompt for {ids}",
                    "inventory_schema": {"language": "RU"}, "retry": [], "target_image_ids": ids,
                    "context_image_id": context, "images": [
                        {"image_id": image, "image_base64": "/9j/", "mime_type": "image/jpeg"}
                        for image in ids + ([context] if context else [])
                    ]}

        def handle(req):
            body = json.loads(req.content)
            self.assertEqual(body["action"], "benchmark_exchange")
            self.assertEqual(body["benchmark_run"], f"agent-20:{run_token}")
            calls.append(body["batch_id"])
            if body["batch_id"] is None:
                result = batch(first_ticket, list(range(1, 21)), 21) | {
                    "mcp_session": {"authenticated": True, "csrf": "benchmark"},
                }
            elif body["batch_id"] == first_ticket:
                self.assertEqual(len(body["results"]), 20)
                result = batch(second_ticket, list(range(21, 25))) | {"receipt": {"recognized": 20}}
            else:
                self.assertEqual(body["batch_id"], second_ticket)
                result = {"complete": True, "images": [], "receipt": {"recognized": 24, "total": 24}}
            return httpx.Response(200, json={"result": result})

        def blank(image):
            return server.RecognitionSheetResult(image_id=image, text="[]", empty=True)

        client = self.make(handle)
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {
            "VO_API_KEY": "fixture", "VO_BENCHMARK_DIR": root,
        }), patch.object(server, "client", client):
            first = await server.inventory_benchmark_exchange(222259, "agent-20", run_token)
            self.assertNotIn("prompt", first)
            worker = json.loads(Path(first["batch_file"]).read_text(encoding="utf-8"))
            self.assertEqual(worker["context_image_id"], 21)
            self.assertEqual(worker["run_token"], run_token)
            self.assertEqual(len(worker["images"]), 21)
            self.assertTrue(all(Path(image["file"]).is_file() for image in worker["images"]))
            results_file = Path(worker["results_file"])
            results_file.write_text(json.dumps([blank(i).model_dump() for i in range(1, 21)]), encoding="utf-8")
            second = await server.inventory_benchmark_exchange(
                222259, "agent-20", run_token, first_ticket, results_file=str(results_file))
            self.assertTrue(results_file.is_file())
            self.assertFalse(any(Path(image["file"]).exists() for image in worker["images"]))
            next_worker = json.loads(Path(second["batch_file"]).read_text(encoding="utf-8"))
            self.assertTrue(all(Path(image["file"]).is_file() for image in next_worker["images"]))
            self.assertEqual(second, json.loads(Path(first["next_after_this_batch"]).read_text(encoding="utf-8")))
            final = await server.inventory_benchmark_exchange(
                222259, "agent-20", run_token, second_ticket, [blank(i) for i in range(21, 25)])
            self.assertTrue(final["complete"])
            self.assertFalse(any(Path(image["file"]).exists() for image in next_worker["images"]))
            self.assertEqual(final["receipt"]["recognized"], 24)
            self.assertEqual(final, json.loads(Path(second["next_after_this_batch"]).read_text(encoding="utf-8")))
            self.assertEqual(calls, [None, first_ticket, second_ticket])

    async def test_benchmark_failed_submission_discards_images_and_retains_results(self):
        ticket = "1" * 32
        token = "a" * 32
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"VO_BENCHMARK_DIR": root}):
            batch = server.handoff(13, "agent-1", token, None, {
                "images": [{"image_id": 3, "image_base64": "/9j/", "mime_type": "image/jpeg"}],
                "batch_id": ticket, "target_image_ids": [3], "context_image_id": None,
                "retry": [], "prompt": "test", "inventory_schema": {},
            })
            results = Path(batch["results_file"])
            results.write_text('invalid JSON retained for diagnosis', encoding="utf-8")
            with self.assertRaises(server.ToolError):
                await server.inventory_benchmark_exchange(13, "agent-1", token, ticket, results_file=str(results))
            self.assertFalse(results.with_name("3.jpg").exists())
            self.assertTrue(results.is_file())

    async def test_document_job_keeps_its_scope_on_every_request(self):
        requested = []
        ticket = 'e' * 32
        row = server.RecognitionSheetResult(image_id=1, text='[]', empty=True)
        def recognition(body):
            requested.append(body)
            return {'images': [], 'recognition_id': 110}
        scope = {'dtype': 1, 'jid': 72, 'recognition_id': 110, 'sheet_ids': [1, 3]}
        with patch.object(server, 'api') as client:
            client.return_value.inventory_recognition.side_effect = recognition
            await server.inventory_recognition_exchange(13, **scope)
            await server.inventory_recognition_submit(13, ticket, [row], **scope)
            await server.inventory_recognition_empty(13, ticket, **scope)
            await server.inventory_recognition_status(13, **scope)
            await server.inventory_recognition_images(13, **scope)
            client.return_value.inventory_recognition.side_effect = None
            client.return_value.inventory_recognition.return_value = {'images': [], 'recognition_id': 111}
            with self.assertRaisesRegex(server.ToolError, 'не подтвердил ID запуска'):
                await server.inventory_recognition_exchange(13, **scope)
        self.assertEqual([body['action'] for body in requested], ['exchange', 'submit', 'retry_empty', 'status', 'images'])
        for body in requested:
            self.assertEqual(body['did'], 13)
            self.assertEqual({key: body[key] for key in scope}, scope)
            self.assertNotIn('inventory_id', body)
        self.assertEqual(requested[2]['batch_id'], ticket)
        self.assertNotIn('results', requested[2])

    async def test_ocr_submission_accepts_current_app_scratch_and_rejects_outside_or_two_sources(self):
        conversation = "12345678-abcd-ef01-2345-6789abcdef01"
        ticket = "a" * 32
        snapshot = {"conversation_id": conversation}
        data = [{"image_id": 1, "text": "[]", "empty": True}]
        with tempfile.TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)):
            scratch = Path(root) / ".gemini" / "antigravity" / "brain" / conversation / "scratch" / "results.json"
            scratch.parent.mkdir(parents=True)
            scratch.write_text(json.dumps(data), encoding="utf-8-sig")
            outside = Path(root) / "results.json"
            outside.write_text(json.dumps(data), encoding="utf-8")
            with patch.object(server, "_inventory_recognition", return_value={"complete": True}) as submit:
                self.assertEqual(await server.inventory_recognition_submit(101, ticket, usage_snapshot=snapshot,
                                                                     results_file=str(scratch)), {"complete": True})
                self.assertEqual(submit.call_args.kwargs["results"], data)
                with self.assertRaises(server.ToolError):
                    await server.inventory_recognition_submit(101, ticket, usage_snapshot=snapshot, results_file=str(outside))
                with self.assertRaises(server.ToolError):
                    await server.inventory_recognition_submit(101, ticket, [server.RecognitionSheetResult(**data[0])],
                                                        snapshot, results_file=str(scratch))
                scratch.write_text(json.dumps(data * (server.MAX_RECOGNITION_TARGETS + 1)), encoding="utf-8")
                with self.assertRaises(server.ToolError):
                    await server.inventory_recognition_submit(101, ticket, usage_snapshot=snapshot, results_file=str(scratch))
                submit.assert_called_once()

    def test_benchmark_tools_advertise_parameters_under_short_names(self):
        tools = {tool.name: tool.parameters for tool in server.app._tool_manager.list_tools()}
        for name in ("inventory_benchmark_exchange", "inventory_benchmark_status"):
            with self.subTest(name=name):
                self.assertEqual(tools[name]["required"], ["inventory_id", "variant", "run_token"])
                pattern = tools[name]["properties"]["variant"]["pattern"]
                for variant in ("session-25", "agent-25", "agent-50", "agent-100", "agent-200",
                                "agent-15-raw", "agent-15-filtered", "agent-15-color"):
                    self.assertRegex(variant, pattern)
                for variant in ("session-0", "session-025", "agent-201", "session-15-filtered", "agent-25-filtered", "agent-25-color"):
                    self.assertNotRegex(variant, pattern)
        results = tools["inventory_benchmark_exchange"]["properties"]["results"]["anyOf"][0]
        self.assertEqual(results["maxItems"], 200)
        for name in ("inventory_recognition_exchange", "inventory_recognition_submit", "inventory_benchmark_exchange"):
            self.assertIn("results_file", tools[name]["properties"])

    def test_search_refreshes_expired_anonymous_session(self):
        calls = []
        def handle(req):
            action = req.url.params["api_action"]
            calls.append(action)
            if action == "session":
                return httpx.Response(200, json={"result": {"csrf": "fresh", "sysBuild": 118}},
                    headers={"Set-Cookie": "VOMCPSESSID=fresh-session; Path=/"})
            if req.headers["X-VO-CSRF"] == "stale":
                return httpx.Response(403, json={"success": False, "error": "Сессия истекла. Переподключитесь."})
            self.assertEqual(req.headers["X-VO-CSRF"], "fresh")
            self.assertEqual(req.headers["Cookie"], "VOMCPSESSID=fresh-session")
            self.assertEqual(req.url.params["sysBuild"], "118")
            return httpx.Response(200, json={"success": True, "thisCnt": 1})
        c = self.make(handle)
        c.csrf = "stale"
        self.assertEqual(c.ajax("find")["thisCnt"], 1)
        self.assertEqual(calls, ["ajax", "session", "ajax"])

    def test_search_restores_authenticated_session_before_retry(self):
        calls = []
        def handle(req):
            action = req.url.params["api_action"]
            calls.append(action)
            if action == "session":
                return httpx.Response(200, json={"result": {"csrf": "fresh", "authenticated": False}})
            if action == "login":
                self.assertEqual(req.headers["X-VO-API-Key"], "fixture-key")
                return httpx.Response(200, json={"result": {"csrf": "authenticated", "authenticated": True}})
            if req.headers["X-VO-CSRF"] == "stale":
                return httpx.Response(403, json={"success": False, "error": "Сессия истекла."})
            self.assertEqual(req.headers["X-VO-CSRF"], "authenticated")
            return httpx.Response(200, json={"thisCnt": 1})
        c = self.make(handle)
        c.csrf, c.authenticated, c.auto_login = "stale", True, False
        with patch.dict(os.environ, {"VO_API_KEY": "fixture-key"}):
            self.assertEqual(c.ajax("find")["thisCnt"], 1)
        self.assertEqual(calls, ["ajax", "session", "session", "login", "ajax"])

    def test_expired_session_retries_search_once_and_never_retries_writes(self):
        for operation, params, expected in [
            ("find", {}, ["ajax", "session", "ajax"]),
            ("crudFundList", {"crud": "r"}, ["ajax", "session", "ajax"]),
            ("crudFundList", {"crud": "u"}, ["ajax"]),
            ("docManage", {"action": "processGetStatus"}, ["ajax", "session", "ajax"]),
            ("docImport", {"action": "readPreviews"}, ["ajax", "session", "ajax"]),
            ("docManage", {"action": "resizeInit"}, ["ajax"]),
            ("docImport", {"action": "upload"}, ["ajax"]),
            ("docImport", {"action": "loadToDocument"}, ["ajax"]),
        ]:
            calls = []
            def handle(req):
                action = req.url.params["api_action"]
                calls.append(action)
                if action == "session":
                    return httpx.Response(200, json={"result": {"csrf": "new", "authenticated": True}})
                return httpx.Response(403, json={"success": False, "error": "Сессия истекла."})
            c = self.make(handle)
            c.csrf, c.authenticated = "old", True
            with self.assertRaises(ApiError):
                c.ajax(operation, params)
            self.assertEqual(calls, expected)

    def test_image_status_recovers_authentication_before_retry(self):
        calls = []

        def handle(req):
            action = req.url.params["api_action"]
            calls.append(action)
            if action == "session":
                return httpx.Response(200, json={"csrf": "anonymous", "authenticated": False})
            if action == "login":
                return httpx.Response(200, json={"csrf": "authenticated", "authenticated": True})
            self.assertEqual(req.url.params["action"], "processGetStatus")
            if req.headers["X-VO-CSRF"] == "stale":
                return httpx.Response(403, json={"error": "Сессия истекла."})
            self.assertEqual(req.headers["X-VO-CSRF"], "authenticated")
            return httpx.Response(200, json={"process": {"id": 99}})

        c = self.make(handle)
        c.csrf, c.authenticated, c.auto_login = "stale", True, False
        with patch.dict(os.environ, {"VO_API_KEY": "fixture-key"}), patch.object(server, "client", c):
            self.assertEqual(server.image_process_status(42, 0, 99), {"process": {"id": 99}})
        self.assertEqual(calls, ["ajax", "session", "session", "login", "ajax"])

    def test_status_recovery_does_not_restore_a_session_logged_out_during_the_request(self):
        calls = []

        def handle(req):
            calls.append(req.url.params["api_action"])
            c.csrf, c.authenticated = None, False
            return httpx.Response(403, json={"error": "Сессия истекла."})

        c = self.make(handle)
        c.csrf, c.authenticated, c.auto_login = "stale", True, False
        with self.assertRaises(SessionExpired):
            c.ajax("docManage", {"action": "processGetStatus"})
        self.assertEqual(calls, ["ajax"])

    def test_admin_list_refreshes_session_and_uses_current_build(self):
        calls = []

        def handle(req):
            action = req.url.params["api_action"]
            calls.append(action)
            if action == "session":
                return httpx.Response(200, json={"result": {"csrf": "fresh", "authenticated": True, "sysBuild": 119}})
            self.assertEqual(req.url.params["crud"], "r")
            if req.headers["X-VO-CSRF"] == "stale":
                return httpx.Response(403, json={"error": "Сессия истекла. Переподключитесь."})
            self.assertEqual(req.headers["X-VO-CSRF"], "fresh")
            self.assertEqual(req.url.params["sysBuild"], "119")
            return httpx.Response(200, json={"success": True, "table": [{"id": 7}]})

        c = self.make(handle)
        c.csrf, c.authenticated = "stale", True
        with patch.object(server, "client", c):
            self.assertEqual(server.admin_list("funds", {"aid": 69}, limit=1)["table"], [{"id": 7}])
        self.assertEqual(calls, ["ajax", "session", "ajax"])

    def test_export_current_fields_recovers_session_but_applying_a_preset_does_not_retry(self):
        calls = []

        def handle(req):
            phase = req.url.params["api_action"]
            action = req.url.params.get("action", phase)
            calls.append(action)
            if phase == "session":
                return httpx.Response(200, json={"authenticated": True, "csrf": "fresh"})
            if action == "export" and req.headers["X-VO-CSRF"] == "fresh":
                return httpx.Response(200, json={"preset": {}})
            return httpx.Response(403, json={"error": "Сессия истекла. Переподключитесь."})

        c = self.make(handle)
        c.csrf, c.authenticated, c.auto_login = "stale", True, False
        with patch.object(server, "client", c):
            self.assertEqual(server.read_field_preset(10, 0, target_id=42), {"preset": {}})
            with self.assertRaises(SessionExpired):
                server.apply_field_preset(42, 0, "fixture")
        self.assertEqual(calls, ["export", "session", "export", "load"])

    def test_csrf_request_reference_is_safe_in_the_tool_error_and_log(self):
        for raw_id, expected in (("0123456789abcdef", True), ("private-header-value", False)):
            with self.subTest(expected=expected):
                def handle(req):
                    return httpx.Response(403, json={"error": "Сессия истекла. Переподключитесь."},
                                          headers={"X-VO-CSRF-Request-ID": raw_id,
                                                   "X-VO-CSRF-Reason": "session_changed" if expected else "private-reason"})

                c = self.make(handle)
                c.csrf = "private-token-value"
                with self.assertLogs("velikie_opisi_mcp.client", "WARNING") as logs:
                    with self.assertRaises(SessionExpired) as caught:
                        c.request("ajax", post=True)
                self.assertEqual(raw_id in str(caught.exception), expected)
                self.assertEqual(raw_id in logs.output[0], expected)
                self.assertEqual("ВО открыл другую сессию." in str(caught.exception), expected)
                self.assertEqual("reason=session_changed" in logs.output[0], expected)
                self.assertNotIn("private-reason", str(caught.exception))
                self.assertNotIn("private-reason", logs.output[0])
                self.assertIn("sent_csrf_header=True", logs.output[0])
                self.assertNotIn("private-token-value", logs.output[0])

    def test_login_preserves_known_refusals_and_hides_unexpected_server_text(self):
        for error, expected, error_type in [
            ("Сессия истекла. Переподключитесь.", "Сессия истекла. Переподключитесь.", SessionExpired),
            ("Недействительный ключ MCP.", "Недействительный ключ MCP.", ApiError),
            ("Слишком много попыток входа. Повторите через 15 минут.", "Слишком много попыток входа. Повторите через 15 минут.", ApiError),
            ("Unexpected error with fixture-key", "Не удалось войти в ВО по ключу MCP (HTTP 403).", ApiError),
        ]:
            with self.subTest(error=error):
                c = self.make(lambda req: httpx.Response(403, json={"error": error}))
                with self.assertRaises(error_type) as refusal:
                    c.request("login", post=True, key="fixture-key")
                self.assertEqual(str(refusal.exception), expected)

    def test_deliberate_login_after_failure_refreshes_destroyed_session(self):
        state = {"generation": 0}
        def handle(req):
            if req.url.params["api_action"] == "session":
                return httpx.Response(200, json={"result": {"csrf": str(state["generation"]), "authenticated": False}})
            self.assertEqual(req.headers["X-VO-CSRF"], str(state["generation"]))
            if state["generation"] == 0:
                state["generation"] += 1
                return httpx.Response(403, json={"success": False, "error": "Rejected key"})
            return httpx.Response(200, json={"result": {"csrf": "authenticated-token", "authenticated": True}})
        c = self.make(handle)
        with patch.dict(os.environ, {"VO_API_KEY": "test-key"}):
            with self.assertRaises(ApiError):
                c.login()
            self.assertTrue(c.login()["authenticated"])

    def test_redirect_never_forwards_credentials(self):
        calls = []
        def handle(req):
            calls.append(req)
            return httpx.Response(302, headers={"Location": "https://other.test"})
        c = self.make(handle); c.csrf = "x"
        with self.assertRaisesRegex(ApiError, "redirect"):
            c.request("login", post=True, key="test-key")
        self.assertEqual(len(calls), 1)

    def test_session_cookies_are_isolated(self):
        c1 = self.make(lambda req: httpx.Response(200, json={"result": {"csrf": "x"}}, headers={"set-cookie": "VOMCPSESSID=one; Path=/"}))
        c2 = self.make(lambda req: httpx.Response(200, json={"result": {"csrf": "y"}}))
        c1.session(); c2.session()
        self.assertEqual(c1.cookies.get("VOMCPSESSID"), "one")
        self.assertIsNone(c2.cookies.get("VOMCPSESSID"))

    def test_session_pair_is_replaced_only_after_a_valid_response(self):
        def headers(cookie):
            return {"Set-Cookie": f"VOMCPSESSID={cookie}; Path=/"}

        responses = iter([
            httpx.Response(200, json={"csrf": "old-token", "authenticated": False}, headers=headers("old")),
            httpx.Response(200, stream=InterruptedBody(), headers=headers("interrupted")),
            httpx.Response(200, text="not JSON", headers=headers("malformed")),
            httpx.Response(200, json={"authenticated": True}, headers=headers("no-token")),
            httpx.Response(200, json={"csrf": "new-token", "authenticated": True}, headers=headers("new")),
        ])
        sent_pairs = []

        def handle(req):
            if req.url.params["api_action"] == "session":
                return next(responses)
            sent_pairs.append((req.headers.get("Cookie"), req.headers.get("X-VO-CSRF")))
            return httpx.Response(200, json={"success": True})

        c = self.make(handle)
        c.session()
        for expected_error in (ConnectionFailed, ApiError, ApiError):
            with self.assertRaises(expected_error):
                c.session()
            self.assertFalse(c.authenticated)
            c.request("ajax", post=True)
            self.assertEqual(sent_pairs[-1], ("VOMCPSESSID=old", "old-token"))
        self.assertEqual(c.session(), {"authenticated": True})
        c.request("ajax", post=True)
        self.assertEqual(sent_pairs[-1], ("VOMCPSESSID=new", "new-token"))

    def test_interrupted_session_changing_post_is_not_retried(self):
        for action in ("login", "logout", "inventory_recognition"):
            with self.subTest(action=action):
                seen = []

                def handle(req):
                    requested = req.url.params["api_action"]
                    seen.append(requested)
                    if requested == "session":
                        return httpx.Response(200, json={"csrf": "old-token", "authenticated": action == "logout"},
                                              headers={"Set-Cookie": "VOMCPSESSID=old; Path=/"})
                    self.assertEqual(req.headers["Cookie"], "VOMCPSESSID=old")
                    self.assertEqual(req.headers["X-VO-CSRF"], "old-token")
                    if requested == "ajax":
                        return httpx.Response(200, json={"success": True})
                    return httpx.Response(200, stream=InterruptedBody(), headers={"Set-Cookie": "VOMCPSESSID=new; Path=/"})

                c = self.make(handle)
                c.session()
                with patch.dict(os.environ, {"VO_API_KEY": "fixture-key"}), self.assertRaises(ConnectionFailed):
                    if action == "inventory_recognition":
                        c.inventory_recognition({"action": "submit"})
                    else:
                        getattr(c, action)()
                self.assertEqual(seen.count(action), 1)
                c.request("ajax", post=True)

    def test_late_ajax_response_cannot_overwrite_the_refreshed_session_cookie(self):
        old_request_sent = Event()
        release_response = Event()

        def handle(req):
            action = req.url.params["api_action"]
            cookie = req.headers.get("Cookie", "")
            if action == "session":
                self.assertIn(cookie, ("VOMCPSESSID=old", "VOMCPSESSID=anonymous"))
                return httpx.Response(200, json={"csrf": "anonymous", "authenticated": False},
                    headers={"Set-Cookie": "VOMCPSESSID=anonymous; Path=/"})
            if action == "login":
                self.assertEqual(cookie, "VOMCPSESSID=anonymous")
                self.assertEqual(req.headers["X-VO-CSRF"], "anonymous")
                return httpx.Response(200, json={"csrf": "new", "authenticated": True},
                    headers={"Set-Cookie": "VOMCPSESSID=new; Path=/"})
            if req.headers["X-VO-CSRF"] == "old":
                self.assertEqual(cookie, "VOMCPSESSID=old")
                if req.url.params["iid"] == "1":
                    old_request_sent.set()
                    self.assertTrue(release_response.wait(5))
                return httpx.Response(403, json={"error": "Сессия истекла."},
                    headers={"Set-Cookie": "VOMCPSESSID=unmatched; Path=/"})
            self.assertEqual(cookie, "VOMCPSESSID=new")
            self.assertEqual(req.headers["X-VO-CSRF"], "new")
            return httpx.Response(200, json={"table": []})

        c = self.make(handle)
        c.csrf, c.authenticated, c.auto_login = "old", True, False
        c.cookies.set("VOMCPSESSID", "old", domain="example.test", path="/")
        with patch.dict(os.environ, {"VO_API_KEY": "fixture-key"}), ThreadPoolExecutor(2) as pool:
            slow = pool.submit(c.ajax, "crudCaseList", {"crud": "r", "iid": 1})
            try:
                self.assertTrue(old_request_sent.wait(5))
                self.assertEqual(c.ajax("crudCaseList", {"crud": "r", "iid": 2}), {"table": []})
            finally:
                release_response.set()
            self.assertEqual(slow.result(timeout=5), {"table": []})
        self.assertEqual(c.cookies.get("VOMCPSESSID"), "new")

    def test_explicit_logout_disables_authentication_recovery(self):
        events = []

        def handle(req):
            action = req.url.params["api_action"]
            events.append(action)
            return httpx.Response(200, json={"csrf": "fixture", "authenticated": False})

        c = self.make(handle)
        with patch.dict(os.environ, {"VO_API_KEY": "fixture-key"}):
            c.logout()
            with self.assertRaises(ApiError):
                c.ensure_authenticated()
        self.assertEqual(events, ["session", "logout", "session"])

    def test_server_error_and_partial_upload_are_errors(self):
        for payload in [{"success": False, "errors": ["denied"]}, {"success": True, "filesFailed": 1, "errors": ["bad file"]}]:
            c = self.make(lambda req, p=payload: httpx.Response(200, json=p))
            with self.assertRaises(ApiError):
                c.request("ajax", post=True)

    def test_nested_search_failure_is_error(self):
        c = self.make(lambda req: httpx.Response(200, json={"result": {"success": False, "errors": ["search failed"]}}))
        with self.assertRaisesRegex(ApiError, "search failed"):
            c.request("ajax", post=True)

    def test_params_encode_php_arrays_booleans_and_objects(self):
        self.assertEqual(Client.params({"archives": [1, 2], "useMorphology": True, "filter": {"id": 3}}),
            [("archives[]", "1"), ("archives[]", "2"), ("useMorphology", "1"), ("filter", '{"id": 3}')])

    def test_reject_insecure_remote_url_and_embedded_credentials(self):
        for url in ["http://example.test", "https://alice:secret@example.test", "https://example.test/?token=x"]:
            with self.assertRaises(ValueError):
                Client(url)

    def test_reserved_routing_parameter_cannot_be_overridden(self):
        c = self.make(lambda req: self.fail("unexpected request")); c.csrf = "x"; c.authenticated = True
        with self.assertRaisesRegex(ApiError, "Reserved"):
            c.ajax("crudProjectList", {"oper": "other"})

    def test_crud_keeps_json_body_intact(self):
        requests = []
        c = self.make(lambda req: requests.append(req) or httpx.Response(200, json={"success": True}))
        c.csrf = "x"; c.authenticated = True
        rows = [{"id": 12, "pTitle": "Test"}]
        c.ajax("crudProjectList", {"crud": "u"}, rows=rows)
        self.assertEqual(json.loads(requests[0].content), rows)
        self.assertEqual(requests[0].url.params["crud"], "u")

    def test_site_build_is_forwarded_to_existing_ajax_guard(self):
        requests = []
        def handle(req):
            requests.append(req)
            if req.url.params["api_action"] == "session":
                return httpx.Response(200, json={"result": {"csrf": "x", "sysBuild": 123, "sysBuildSub": 4}})
            return httpx.Response(200, json={"success": True})
        c = self.make(handle)
        c.ajax("find", {"limit": 2})
        self.assertEqual(requests[-1].url.params["sysBuild"], "123")
        self.assertEqual(requests[-1].url.params["sysBuildSub"], "4")

    def test_upload_uses_existing_php_multipart_name(self):
        requests = []
        c = self.make(lambda req: requests.append(req) or httpx.Response(200, json={"success": True}))
        c.csrf = "x"; c.authenticated = True
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "scan.jpg"; path.write_bytes(b"image")
            c.upload("docManage", {"action": "upload"}, str(path), "docUpload")
        self.assertIn(b'name="docUpload[]"', requests[0].content)
        self.assertIn(b"image", requests[0].content)

    def test_interrupted_upload_reports_process_and_does_not_retry(self):
        actions = []

        def handle(req):
            action = req.url.params["action"]
            actions.append(action)
            if action == "uploadInit":
                return httpx.Response(200, json={"processId": 78979})
            index = json.loads(req.url.params["uploadIdxArr"])[0]
            if index == 1:
                return httpx.Response(403, json={"error": "Сессия истекла. Переподключитесь."})
            return httpx.Response(200, json={"success": True, "filesSuccessful": 1})

        c = self.make(handle)
        c.csrf, c.authenticated = "fixture", True
        with (tempfile.TemporaryDirectory() as directory, patch.object(server, "client", c),
              patch.object(server, "UPLOAD_BATCH_FILES", 1)):
            paths = []
            for index in range(3):
                path = Path(directory) / f"page-{index}.jpg"
                path.write_bytes(b"fixture")
                paths.append(str(path))
            with self.assertRaisesRegex(ToolError, r"processId=78979.*1 из 3.*индекс запроса: 1.*Сессия истекла"):
                server.upload_images(214078, 0, paths)
        self.assertEqual(actions, ["uploadInit", "upload", "upload"])

    def test_batched_upload_keeps_per_file_ids_and_separate_pdf_receipt(self):
        names = ["a.jpg", "b.png", "c.tif", "book.pdf", "d.jpeg", "e.gif"]
        bodies = [bytes([index]) for index in range(len(names))]
        batches = []
        originals = []
        calls = []

        def handle(req):
            params = req.url.params
            if params["api_action"] == "session":
                return httpx.Response(200, json={"csrf": "x", "authenticated": True,
                    "user_id": 20, "can_enter_closed": True})
            if params["oper"] == "crudFiles":
                calls.append("verify")
                return httpx.Response(200, json={"table": originals, "totalCount": len(originals)})
            action = params["action"]
            calls.append(action)
            if action == "uploadInit":
                self.assertEqual(params["totalFiles"], str(len(names)))
                return httpx.Response(200, json={"processId": 9})
            self.assertEqual(params["processId"], "9")
            if action == "uploadFinish":
                return httpx.Response(200, json={"success": True})
            indices = json.loads(params["uploadIdxArr"])
            batches.append(indices)
            positions = [req.content.index(f'filename="{names[index]}"'.encode()) for index in indices]
            self.assertEqual(positions, sorted(positions))
            self.assertEqual(req.content.count(b'name="docUpload[]"'), len(indices))
            if indices == [3]:
                return httpx.Response(200, json={"filesSuccessful": 1, "lastInsertId": 81, "pdfProcessIds": [81]})
            for index in indices:
                originals.append({"id": 100 + 2 * index, "processId": 9, "did": 7, "dtype": 0,
                    "creationUID": 20, "uploadIdx": index, "originalName": names[index], "originalSize": 1,
                    "origSha256": hashlib.sha256(bodies[index]).hexdigest()})
            return httpx.Response(200, json={"filesSuccessful": len(indices), "filesFailed": 0,
                "lastInsertId": originals[-1]["id"]})

        c = self.make(handle)
        c.csrf, c.authenticated = "x", True
        with (tempfile.TemporaryDirectory() as directory, patch.object(server, "client", c),
              patch.object(server, "UPLOAD_BATCH_BYTES", 2)):
            paths = []
            for name, body in zip(names, bodies):
                path = Path(directory) / name
                path.write_bytes(body)
                paths.append(str(path))
            result = server.upload_images(7, 0, paths)

        self.assertEqual(batches, [[0, 1], [2], [3], [4, 5]])
        self.assertEqual(calls, ["uploadInit", "upload", "upload", "upload", "upload", "verify", "uploadFinish"])
        self.assertEqual(result["processId"], 9)
        self.assertEqual(result["finish"], {"success": True})
        self.assertEqual([row["filesSuccessful"] for row in result["uploads"]], [1] * len(names))
        self.assertEqual([row["lastInsertId"] for row in result["uploads"]], [100, 102, 104, 81, 108, 110])
        self.assertEqual(result["uploads"][3]["pdfProcessIds"], [81])

    def test_partial_multipart_stops_then_resume_sends_only_missing_indices(self):
        for response_lost in (False, True):
            with self.subTest(response_lost=response_lost):
                self._exercise_partial_multipart(response_lost)

    def _exercise_partial_multipart(self, response_lost):
        sent = []
        originals = set()
        finished = None

        def handle(req):
            nonlocal finished
            params = req.url.params
            if params["api_action"] == "session":
                return httpx.Response(200, json={"csrf": "x", "authenticated": True,
                    "user_id": 20, "can_enter_closed": True})
            if params["oper"] == "crudFiles":
                rows = [{"id": 100 + i, "processId": 9, "did": 7, "dtype": 0, "creationUID": 20,
                    "uploadIdx": i, "originalName": f"page{i}.jpg", "originalSize": 1,
                    "origSha256": hashlib.sha256(bytes([i])).hexdigest()} for i in sorted(originals)]
                return httpx.Response(200, json={"table": rows, "totalCount": len(rows)})
            action = params["action"]
            if action == "uploadInit":
                return httpx.Response(200, json={"processId": 9})
            self.assertEqual(params["processId"], "9")
            if action == "processGetStatus":
                return httpx.Response(200, json={"process": {"id": 9, "did": 7, "dtype": 0,
                    "creationUID": 20, "ptype": 0, "unitsTotal": 3, "finishedDT": finished}})
            if action == "uploadFinish":
                self.assertEqual(originals, {0, 1, 2})
                self.assertIsNone(finished)
                finished = "done"
                return httpx.Response(200, json={"success": True})
            indices = json.loads(params["uploadIdxArr"])
            sent.append(indices)
            if len(sent) == 1:
                originals.add(1)
                if response_lost:
                    raise httpx.ReadTimeout("lost", request=req)
                return httpx.Response(200, json={"filesSuccessful": 1, "filesFailed": 2})
            self.assertEqual(indices, [0, 2])
            self.assertNotIn(b'filename="page1.jpg"', req.content)
            originals.update(indices)
            return httpx.Response(200, json={"filesSuccessful": len(indices)})

        c = self.make(handle)
        c.csrf, c.authenticated = "x", True
        with tempfile.TemporaryDirectory() as directory, patch.object(server, "client", c):
            paths = []
            for i in range(3):
                path = Path(directory) / f"page{i}.jpg"
                path.write_bytes(bytes([i]))
                paths.append(str(path))
            with self.assertRaisesRegex(ToolError, r"processId=9.*1 из 3.*\[0, 1, 2\]"):
                server.upload_images(7, 0, paths)
            self.assertEqual(sent, [[0, 1, 2]])
            self.assertIsNone(finished)
            result = server.resume_upload_images(7, 0, 9, paths, finish=True)

        self.assertEqual(sent, [[0, 1, 2], [0, 2]])
        self.assertEqual(result, {"processId": 9, "uploaded_indices": [0, 2], "verified_files": 3, "finished": True})

    def test_resume_upload_checks_identity_and_hash_before_sending_only_missing(self):
        def exercise(*, owner=10014, mismatch=False, expired=False):
            sent = []
            finished = None
            logged_in = not expired
            relogins = []

            def original(index):
                digest = hashlib.sha256(bytes([index])).hexdigest()
                return {"id": index + 1, "processId": 9, "did": 7, "dtype": 0, "uploadIdx": index,
                    "originalName": f"page{index}.jpg", "originalSize": 1, "creationUID": 10014,
                    "origSha256": "0" * 64 if mismatch and index == 0 else digest}

            def handle(req):
                nonlocal finished, logged_in
                p = req.url.params
                if p["api_action"] == "session":
                    return httpx.Response(200, json={"result": {"csrf": "x", "authenticated": logged_in,
                        "user_id": 10014 if logged_in else None, "can_enter_closed": logged_in}})
                if p["api_action"] == "login":
                    relogins.append(p["api_action"])
                    logged_in = True
                    return httpx.Response(200, json={"result": {"csrf": "y", "authenticated": True,
                        "user_id": 10014, "can_enter_closed": True}})
                self.assertEqual(p["did"], "7")
                if p["oper"] == "crudFiles":
                    table = [original(index) for index in sorted([0, 2, *sent])]
                    return httpx.Response(200, json={"table": table, "totalCount": len(table)})
                self.assertEqual(p["processId"], "9")
                if p["action"] == "processGetStatus":
                    return httpx.Response(200, json={"process": {"id": 9, "ptype": 0, "did": 7,
                        "dtype": 0, "creationUID": owner, "finishedDT": finished, "unitsTotal": 3}})
                if p["action"] == "upload":
                    index, = json.loads(p["uploadIdxArr"])
                    self.assertIn(f'filename="page{index}.jpg"'.encode(), req.content)
                    sent.append(index)
                    return httpx.Response(200, json={"success": True, "filesSuccessful": 1})
                self.assertEqual(p["action"], "uploadFinish")
                self.assertEqual(sent, [1])
                finished = "done"
                return httpx.Response(200, json={"success": True})

            c = self.make(handle)
            c.csrf, c.authenticated = "x", True
            with (tempfile.TemporaryDirectory() as directory, patch.object(server, "client", c),
                  patch.dict(os.environ, {"VO_API_KEY": "fixture-key"})):
                paths = []
                for index in range(3):
                    path = Path(directory) / f"page{index}.jpg"
                    path.write_bytes(bytes([index]))
                    paths.append(str(path))
                if owner != 10014 or mismatch:
                    with self.assertRaises(ToolError):
                        server.resume_upload_images(7, 0, 9, paths, finish=True)
                    self.assertEqual(sent, [])
                    self.assertIsNone(finished)
                else:
                    pushed = server.resume_upload_images(7, 0, 9, paths)
                    self.assertEqual(pushed, {"processId": 9, "uploaded_indices": [1], "verified_files": 3, "finished": False})
                    self.assertIsNone(finished)
                    receipt = server.resume_upload_images(7, 0, 9, paths, finish=True)
                    self.assertEqual(receipt["uploaded_indices"], [])
                    self.assertTrue(receipt["finished"])
                    self.assertEqual(sent, [1])
                self.assertEqual(relogins, ["login"] if expired else [])

        exercise()
        exercise(owner=42)
        exercise(mismatch=True)
        exercise(expired=True)

    def test_search_parser_handles_escaped_text_and_links(self):
        parser = server.SearchRows()
        parser.feed("<tr><td>A &amp; B<br>1900</td><td><a href='/doc/did1/'>Document</a></td></tr>")
        self.assertEqual(parser.rows, [{"cells": ["A & B\n1900", "Document"], "links": [{"url": "/doc/did1/", "text": "Document"}]}])

    def test_import_posts_mapping_in_body(self):
        requests = []
        c = self.make(lambda req: requests.append(req) or httpx.Response(200, json={"success": True}))
        c.csrf = "x"; c.authenticated = True
        with patch.object(server, "client", c):
            server.import_apply(4, 0, 7, 2, {"colCfg": {"caseTitle": "A"}}, mode="loadToDocumentWithConfig")
        self.assertNotIn("colCfg", requests[0].url.params)
        self.assertIn(b"loadToDocumentWithConfig", requests[0].content)
        self.assertIn(b"colCfg", requests[0].content)

    def test_recognition_insert_previews_and_submits_the_same_typed_records(self):
        requests = []
        c = self.make(lambda req: requests.append(req) or httpx.Response(200, json={"result": {"success": True}}))
        c.csrf, c.authenticated = "x", True
        revision = "a" * 64
        token = "b" * 48
        records = [server.RecognitionResultInsertion(dtid=3, fields={"col4":"Partial"}, parent=None),
                   server.RecognitionResultInsertion(dtid=3, fields={"col4":"Detail"}, parent=(90, 0))]
        with patch.object(server, "client", c):
            server.preview_ai_recognition_insert(17, revision, 90, records, publish=True)
            server.insert_ai_recognition_records(17, revision, 90, records, preview_token=token, publish=True)
        preview, applied = (json.loads(req.content) for req in requests)
        self.assertEqual(applied, {**preview, "preview_token": token})
        self.assertEqual(preview["records"], [{"dtid":3, "fields":{"col4":"Partial"}, "parent":None},
                                             {"dtid":3, "fields":{"col4":"Detail"}, "parent":[90, 0]}])
        self.assertEqual([req.url.params["action"] for req in requests], ["preview_insert", "insert"])
        self.assertTrue(all(req.url.params["api_action"] == "recognition_result_update" for req in requests))

    def test_update_ai_recognition_result_preserves_explicit_root_and_revision(self):
        requests = []
        revision = "a" * 64

        def handle(req):
            requests.append(req)
            return httpx.Response(200, json={"result": {"recognition_id": 17, "revision": "b" * 64, "changed": True}})

        c = self.make(handle)
        c.csrf, c.authenticated = "fixture", True
        with patch.object(server, "client", c):
            receipt = server.update_ai_recognition_result(17, revision, [
                server.RecognitionResultEdit(image_id=25, row_index=0, parent=None),
                server.RecognitionResultEdit(image_id=25, row_index=1, fields={"col1": "Исправление"}),
            ])
        self.assertTrue(receipt["changed"])
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].url.params["api_action"], "recognition_result_update")
        self.assertEqual(requests[0].headers["X-VO-CSRF"], "fixture")
        self.assertEqual(json.loads(requests[0].content), {"recognition_id": 17, "revision": revision, "edits": [
            {"image_id": 25, "row_index": 0, "parent": None},
            {"image_id": 25, "row_index": 1, "fields": {"col1": "Исправление"}},
        ]})

    def test_import_preview_encodes_utf8_text_in_the_form(self):
        texts = [
            ("7а - Переписка об открытии школы. 1901–1902, 12\r\n8 - Опись имущества.", {}, "0"),
            ("7а; 14; Переписка об открытии школы; 1901–1902", {"textFormat": 3}, "3"),
        ]
        for text, options, format_id in texts:
            with self.subTest(format_id=format_id):
                def handle(req):
                    self.assertEqual(req.url.params["oper"], "docImport")
                    self.assertEqual(req.url.params["action"], "upload")
                    self.assertEqual(req.url.params["did"], "7")
                    self.assertNotIn("textData", req.url.params)
                    self.assertNotIn("textFormat", req.url.params)
                    form = parse_qs(req.content.decode("ascii"))
                    self.assertEqual(form["uploadMode"], ["textToTable"])
                    self.assertEqual(form["textFormat"], [format_id])
                    decoded = base64.b64decode(form["textData"][0], validate=True)
                    self.assertEqual(decoded.decode("utf-8"), text)
                    return httpx.Response(200, json={"data": {"ditid": 19, "data": [["7а", "Переписка"]]}})

                c = self.make(handle)
                c.csrf, c.authenticated = "x", True
                with patch.object(server, "client", c):
                    preview = server.import_preview(4, 0, 7, text=text, options=options)
                self.assertEqual(preview["data"]["data"], [["7а", "Переписка"]])

    def test_uncertain_import_preview_can_read_saved_matrix_without_resubmitting(self):
        requests = []
        matrix = [["007", "Saved title"]]

        def handle(req):
            requests.append(req)
            if req.url.params["action"] == "upload":
                raise httpx.RemoteProtocolError("Server disconnected without sending a response", request=req)
            self.assertEqual(req.url.params["action"], "readPreviews")
            self.assertEqual(req.url.params["ditid"], "19")
            return httpx.Response(200, json={"preview": {"id": 19, "data": matrix, "status": "unfinished"}})

        c = self.make(handle); c.csrf = "x"; c.authenticated = True
        with patch.object(server, "client", c):
            with self.assertRaisesRegex(ToolError, "get_import_previews"):
                server.import_preview(4, 0, 7, text="fixture")
            self.assertEqual(len(requests), 1)
            self.assertEqual(server.get_import_previews(4, 0, 7, preview_id=19)["preview"]["data"], matrix)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[-1].url.params["did"], "7")
        self.assertEqual(requests[-1].headers["X-VO-CSRF"], "x")

    def test_every_search_scope_preserves_ajax_routing(self):
        requests = []
        c = self.make(lambda req: requests.append(req) or httpx.Response(200, json={"result": {"success": True, "foundArr": ""}}))
        c.csrf = "x"
        scopes = [("global", 0, 1), ("archive_funds", 1, 0), ("inventory_cases", 2, 1),
            ("project_documents", 3, 2), ("document_records", 4, 3), ("project_records", 5, 3), ("catalog_projects", 6, 4)]
        with patch.object(server, "client", c):
            for scope, expected_type, expected_where in scopes:
                server.search("query", scope=scope, parent_id=10, filters={"archives": [1, 2], "sortMode": 2})
                params = requests[-1].url.params
                self.assertEqual(int(params["findType"]), expected_type)
                self.assertEqual(int(params["findWhere"]), expected_where)
                self.assertEqual(params.get_list("archives[]"), ["1", "2"])
                self.assertEqual(params["did"], "10")

    def test_case_output_language_is_scoped_to_each_request(self):
        requests = []
        c = self.make(lambda req: requests.append(req) or httpx.Response(200, json={"result": {"items": []}}))
        c.csrf = "x"
        with patch.object(server, "client", c):
            server.list_cases(10)
            server.list_cases(10, full_fields=True, original=True)
            server.search("query", scope="inventory_cases", parent_id=10, original=False)
            server.search("query", where="records", original=True)
        self.assertNotIn("original", requests[0].url.params)
        self.assertEqual(requests[1].url.params["full_fields"], "1")
        self.assertEqual(requests[1].url.params["original"], "1")
        self.assertEqual(requests[2].url.params["original"], "0")
        self.assertNotIn("original", requests[3].url.params)

    def test_inventory_import_chooses_configuration_mode(self):
        requests = []
        c = self.make(lambda req: requests.append(req) or httpx.Response(200, json={"success": True}))
        c.csrf = "x"; c.authenticated = True
        with patch.object(server, "client", c):
            server.import_apply(4, 0, 7, 2, {})
        self.assertIn(b"action=loadToDocumentWithConfig", requests[0].content)


if __name__ == "__main__":
    unittest.main()
