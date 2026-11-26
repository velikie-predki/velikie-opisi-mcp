import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx

from velikie_opisi_mcp import server
from velikie_opisi_mcp.client import ApiError, Client
from velikie_opisi_mcp.preset_cache import PresetCache


class PresetCacheTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.failure = None
        self.access = True
        self.response = {"success": True, "table": [{"title": "Fields"}], "presetData": {"data": [1]}}

        def handle(request):
            if request.url.params["api_action"] == "session":
                return httpx.Response(200, json={"csrf": self.response.get("csrf", "token"),
                    "authenticated": self.access, "can_enter_closed": self.access})
            self.requests.append(request)
            if self.failure:
                raise self.failure
            return httpx.Response(200, json=self.response)

        self.client = Client("https://example.test", httpx.MockTransport(handle))
        self.client.csrf = "token"
        self.client.authenticated = True
        self.client.auto_login = False
        self.addCleanup(self.client.close)
        self.binding = patch.object(server, "client", self.client)
        self.binding.start()
        self.addCleanup(self.binding.stop)

    def test_hourly_expiry_and_results_cannot_modify_cache(self):
        with patch("velikie_opisi_mcp.preset_cache.monotonic") as clock:
            clock.return_value = 100
            first = server.list_presets(5, 0)
            first["table"].clear()
            clock.return_value = 3699
            second = server.list_presets(5, 0)
            self.assertEqual(second["table"], [{"title": "Fields"}])
            second["table"].clear()
            self.assertEqual(server.list_presets(5, 0)["table"], [{"title": "Fields"}])
            self.assertEqual(len(self.requests), 1)
            clock.return_value = 3700
            server.list_presets(5, 0)
            self.assertEqual(len(self.requests), 2)

    def test_missing_requested_title_refreshes_catalogue_immediately(self):
        server.list_presets(5, 0)
        self.response["table"].append({"title": "New"})
        result = server.list_presets(5, 0, required_title="New")
        self.assertIn({"title": "New"}, result["table"])
        server.list_presets(5, 0, required_title="New")
        self.assertEqual(len(self.requests), 2)

    def test_saved_fields_and_import_settings_cached_but_live_settings_are_not(self):
        for _ in range(2):
            server.read_field_preset(5, 0, title="Fields")
            server.load_import_preset(10, 0, title="Import", project_id=5)
            server.read_field_preset(5, 0, target_id=10)
            server.load_import_preset(10, 0, previous=True, project_id=5)
            server.admin_list("cases", {"iid": 10})
            server.image_process_status(10, 0, 42)
        self.assertEqual(len(self.requests), 10)

    def test_cache_keys_separate_projects_categories_types_and_global_visibility(self):
        for _ in range(2):
            for args in [(5, 0, "fields", True), (6, 0, "fields", True),
                         (5, 1, "fields", True), (5, 0, "import", True), (5, 0, "fields", False)]:
                server.list_presets(*args)
        self.assertEqual(len(self.requests), 5)
        other = Client("https://another.test", httpx.MockTransport(lambda req: httpx.Response(200, json=self.response)))
        self.addCleanup(other.close)
        self.assertIsNot(other.preset_cache, self.client.preset_cache)

    def test_every_preset_mutation_invalidates_saved_values_and_catalogues(self):
        changes = [
            lambda: server.save_preset(10, 0, "Fields"),
            lambda: server.delete_preset(10, 0, "Fields"),
            lambda: server.copy_field_preset(5, 6, 0, "Fields"),
            lambda: server.import_field_preset(5, 0, {}, title="Fields"),
        ]
        for change in changes:
            server.list_presets(5, 0)
            server.read_field_preset(5, 0, title="Fields")
            change()
            before = len(self.requests)
            server.list_presets(5, 0)
            server.read_field_preset(5, 0, title="Fields")
            self.assertEqual(len(self.requests), before + 2)

    def test_failed_or_uncertain_preset_write_also_invalidates_without_retry(self):
        server.list_presets(5, 0)
        self.response = {"success": False, "error": "write failed"}
        with self.assertRaises(ApiError):
            server.save_preset(10, 0, "Fields")
        self.assertEqual(len(self.requests), 2)
        self.response = {"table": []}
        server.list_presets(5, 0)
        self.assertEqual(len(self.requests), 3)

    def test_missing_named_preset_is_not_cached_and_invalidates_catalogue(self):
        server.list_presets(5, 0)
        self.response = {"success": False, "error": "Preset not found"}
        for _ in range(2):
            with self.assertRaises(ApiError):
                server.read_field_preset(5, 0, title="Missing")
        self.response = {"table": []}
        self.assertEqual(server.list_presets(5, 0)["table"], [])
        self.assertEqual(len(self.requests), 4)

    def test_preset_write_timeout_invalidates_without_retry(self):
        server.list_presets(5, 0)
        self.failure = httpx.ReadTimeout("lost")
        with self.assertRaisesRegex(ApiError, "not retried"):
            server.save_preset(10, 0, "Fields")
        self.assertEqual(len(self.requests), 2)
        self.failure = None
        server.list_presets(5, 0)
        self.assertEqual(len(self.requests), 3)

    def test_live_application_never_uses_cached_content(self):
        server.read_field_preset(5, 0, title="Fields")
        for _ in range(2):
            server.apply_field_preset(10, 0, "Fields")
        self.assertEqual(len(self.requests), 3)

    def test_login_logout_view_changes_and_changed_session_clear_cache(self):
        for change in [self.client.login, self.client.logout,
                       server.set_view_options, self.client.session]:
            self.response = {"csrf": "token", "table": []}
            self.client.csrf = "token"
            self.client.authenticated = True
            server.list_presets(5, 0)
            self.response = {"csrf": "another", "authenticated": True, "table": []}
            with patch.dict(os.environ, {"VO_API_KEY": "test-key"}):
                change()
            self.client.csrf = "another"
            self.client.authenticated = True
            before = len(self.requests)
            server.list_presets(5, 0)
            self.assertEqual(len(self.requests), before + 1)

    def test_revoked_session_cannot_read_cached_presets(self):
        server.list_presets(5, 0)
        self.access = False
        with self.assertRaisesRegex(ApiError, "expired"):
            server.list_presets(5, 0)
        self.assertEqual(len(self.requests), 1)

    def test_concurrent_reads_fetch_same_preset_only_once(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: server.read_field_preset(5, 0, title="Fields"), range(8)))
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(all(row["presetData"] == {"data": [1]} for row in results))

    def test_cache_capacity_is_bounded(self):
        cache = PresetCache(capacity=2)
        seen = []
        def read(key):
            return cache.read(key, lambda: seen.append(key) or {"key": key})
        for key in ["a", "b", "a", "c", "b"]:
            read(key)
        self.assertEqual(seen, ["a", "b", "c", "b"])


if __name__ == "__main__":
    unittest.main()
