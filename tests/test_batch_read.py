import json
import threading
import unittest
from unittest.mock import patch

import httpx

from velikie_opisi_mcp import server
from velikie_opisi_mcp.client import ApiError, Client


class BatchReadTests(unittest.TestCase):
    def make(self, handler):
        client = Client("https://example.test", httpx.MockTransport(handler))
        client.csrf = "token"
        client.authenticated = True
        client.auto_login = False
        self.addCleanup(client.close)
        binding = patch.object(server, "client", client)
        binding.start()
        self.addCleanup(binding.stop)
        return client

    def test_parallel_limit_order_and_independent_errors(self):
        state = {"active": 0, "maximum": 0, "calls": 0}
        lock = threading.Lock()
        barrier = threading.Barrier(2)

        def handle(request):
            with lock:
                state["active"] += 1
                state["maximum"] = max(state["maximum"], state["active"])
                state["calls"] += 1
            try:
                barrier.wait(timeout=5)
                iid = int(request.url.params["iid"])
                if iid == 2:
                    return httpx.Response(403, json={"success": False, "error": "denied"})
                return httpx.Response(200, json={"table": [{"iid": iid}]})
            finally:
                with lock:
                    state["active"] -= 1

        self.make(handle)
        result = server.batch_read([
            {"tool": "admin_list", "args": {"entity": "cases", "params": {"iid": iid}}}
            for iid in range(4)], parallelism=2)
        self.assertFalse(result["success"])
        self.assertEqual(state["maximum"], 2)
        self.assertEqual(state["calls"], 4)
        self.assertEqual(result["results"][0]["result"]["table"], [{"iid": 0}])
        self.assertEqual(result["results"][1]["result"]["table"], [{"iid": 1}])
        self.assertEqual(result["results"][2]["error"], "denied")
        self.assertEqual(result["results"][3]["result"]["table"], [{"iid": 3}])
        self.assertEqual(result["errors"], [{"index": 2, "tool": "admin_list", "entity": "cases", "error": "denied"}])

    def test_summary_is_visible_before_a_large_successful_result(self):
        table = [{"id": index, "title": "fixture title" * 8} for index in range(500)]
        message = "second request failed"

        def handle(req):
            if req.url.params["oper"] == "crudCaseList":
                return httpx.Response(200, json={"table": table})
            return httpx.Response(403, json={"error": message})

        self.make(handle)
        result = server.batch_read([
            {"tool": "admin_list", "args": {"entity": "cases", "params": {"iid": 12}}},
            {"tool": "admin_list", "args": {"entity": "images", "params": {"did": 12, "type": 0}}},
        ])
        prefix = json.dumps(result, ensure_ascii=False, indent=2)[:1200]
        self.assertIn(message, prefix)
        self.assertLess(prefix.index('"errors"'), prefix.index('"results"'))
        self.assertEqual(result["errors"], [{"index": 1, "tool": "admin_list", "entity": "images", "error": message}])
        self.assertEqual(result["results"][0]["result"]["table"], table)
        self.assertEqual(result["results"][1]["error"], message)

    def test_rejects_writes_recursion_invalid_arguments_and_limits_before_any_request(self):
        self.make(lambda req: self.fail("No network requests expected"))
        valid = {"tool": "list_archives"}
        for request in [
            {"tool": "admin_update", "args": {}},
            {"tool": "login", "args": {}},
            {"tool": "batch_read", "args": {}},
            {"tool": "list_funds", "args": {}},
            {"tool": "admin_list", "args": {"entity": "unknown"}},
            {"tool": "list_archives", "args": {"limit": "100"}},
            {"tool": "list_archives", "args": {"unexpected": True}},
            {"tool": "list_archives", "args": []},
            {"tool": "list_archives", "other": True},
        ]:
            with self.subTest(request=request), self.assertRaises(ApiError):
                server.batch_read([valid, request])
        for requests, parallelism in [([], 4), ([valid] * 21, 4), ([valid], 0), ([valid], 5)]:
            with self.assertRaises(ApiError):
                server.batch_read(requests, parallelism)

    def test_nested_routing_override_cannot_write(self):
        self.make(lambda req: self.fail("No network requests expected"))
        result = server.batch_read([{"tool": "admin_list", "args": {
            "entity": "cases", "params": {"oper": "docImport", "crud": "c"}}}])
        self.assertFalse(result["success"])
        self.assertIn("Reserved", result["results"][0]["error"])

    def test_batch_uses_same_preset_cache_but_live_preflight_is_never_cached(self):
        calls = []
        def handle(req):
            if req.url.params["api_action"] == "session":
                return httpx.Response(200, json={"csrf": "token", "authenticated": True, "can_enter_closed": True})
            calls.append(req)
            return httpx.Response(200, json={"table": []})
        self.make(handle)
        requests = [
            {"tool": "list_presets", "args": {"project_id": 5, "target_type": 0}},
            {"tool": "admin_list", "args": {"entity": "cases", "params": {"iid": 10}}},
            {"tool": "admin_list", "args": {"entity": "images", "params": {"did": 10, "dtype": 0, "type": 0}}},
            {"tool": "admin_list", "args": {"entity": "images", "params": {"did": 10, "dtype": 0, "type": 1}}},
        ]
        for _ in range(2):
            self.assertTrue(server.batch_read(requests)["success"])
        self.assertEqual(len(calls), 7)

    def test_session_handshake_finishes_once_before_parallel_reads(self):
        calls = []
        def handle(request):
            calls.append(request)
            if request.url.params["api_action"] == "session":
                return httpx.Response(200, json={"csrf": "new", "authenticated": True})
            self.assertEqual(request.headers["X-VO-CSRF"], "new")
            return httpx.Response(200, json={"table": []})
        client = self.make(handle)
        client.csrf = None
        requests = [{"tool": "admin_list", "args": {"entity": "cases", "params": {"iid": iid}}}
                    for iid in range(4)]
        self.assertTrue(server.batch_read(requests)["success"])
        self.assertEqual(len(calls), 5)
        self.assertEqual(sum(req.url.params["api_action"] == "session" for req in calls), 1)


if __name__ == "__main__":
    unittest.main()
