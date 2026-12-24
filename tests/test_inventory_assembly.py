import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx

from velikie_opisi_mcp import server
from velikie_opisi_mcp.client import ApiError, Client


class InventoryAssemblyTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        def handle(request):
            self.requests.append(request)
            return httpx.Response(200, json={"success": True, "result": {"success": True, "preview_token": "saved"}})
        self.client = Client("https://example.test", httpx.MockTransport(handle))
        self.client.csrf = "secret"
        self.client.authenticated = True
        self.client.auto_login = False
        self.addCleanup(self.client.close)
        binding = patch.object(server, "client", self.client)
        binding.start()
        self.addCleanup(binding.stop)

    def test_fund_collaboration_uses_only_selected_ids(self):
        ids = list(range(1001, 1203))
        server.set_fund_collab_status(3, ids, 2)
        request, = self.requests
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.params["oper"], "fundManage")
        self.assertEqual(request.url.params["action"], "setCollabStatus")
        self.assertEqual(request.url.params["aid"], "3")
        self.assertEqual(request.url.params["targetIdStr"], ",".join(map(str, ids)))
        self.assertEqual(request.url.params["collabStatus"], "2")
        with self.assertRaises(server.ToolError):
            server.set_fund_collab_status(3, [11, 11], 2)
        self.assertEqual(len(self.requests), 1)

    def test_preview_posts_ids_outside_url_with_csrf(self):
        server.preview_inventory_operation(12, "move", 13, [101, 102])
        request = self.requests[-1]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.params["api_action"], "inventory_assembly")
        self.assertEqual(request.url.params["inventory_id"], "12")
        self.assertEqual(request.url.params["target_inventory_id"], "13")
        self.assertNotIn("image_ids", request.url.params)
        self.assertEqual(json.loads(parse_qs(request.content.decode())["image_ids"][0]), [101, 102])
        self.assertEqual(request.headers["X-VO-CSRF"], "secret")

    def test_moves_cannot_supply_arbitrary_ajax_target_or_rows(self):
        for tool, operation in [(server.move_inventory_images, "move"), (server.merge_inventories, "merge")]:
            tool("opaque-preview")
            request = self.requests[-1]
            self.assertEqual(request.url.params["operation"], operation)
            self.assertEqual(request.url.params["preview_token"], "opaque-preview")
            self.assertEqual(json.loads(request.content), [])
            self.assertNotIn("oper", request.url.params)

    def test_replacement_requires_exact_confirmation(self):
        server.preview_replaced_inventory(91, 92, 91, trash_fund=True)
        self.assertEqual(self.requests[-1].url.params["trash_fund"], "1")
        with self.assertRaises(server.ToolError):
            server.trash_replaced_inventory(91, 92, 91, "saved", False)
        server.trash_replaced_inventory(91, 92, 91, "saved", True, trash_fund=True)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(json.loads(self.requests[-1].content), [
            dict(inventory_id=91, target_inventory_id=92, fund_id=91, trash_fund=True, confirm=True)])

    def test_whole_replacement_preserves_order_of_parts(self):
        server.preview_replaced_inventory(91, [94, 92], 91)
        self.assertEqual(json.loads(self.requests[-1].url.params["target_inventory_id"]), [94, 92])
        server.trash_replaced_inventory(91, [94, 92], 91, "saved", True)
        self.assertEqual(json.loads(self.requests[-1].content)[0]["target_inventory_id"], [94, 92])

    def test_trash_uses_exact_original_crud_rows(self):
        server.trash_empty_inventory(12, "empty-preview")
        self.assertEqual(json.loads(self.requests[-1].content), [{"id": 12}])
        self.assertEqual(self.requests[-1].url.params["operation"], "trash_empty")
        server.trash_inventory_images([101, 102], "images-preview")
        self.assertEqual(json.loads(self.requests[-1].content), [{"id": 101}, {"id": 102}])
        self.assertEqual(self.requests[-1].url.params["operation"], "trash_images")

    def test_document_trash_binds_preview_and_apply_to_document_and_ids(self):
        server.preview_document_image_trash(42, [102, 101])
        preview = self.requests[-1]
        server.trash_document_images(42, [102, 101], "document-preview")
        apply = self.requests[-1]
        for request in (preview, apply):
            self.assertEqual(request.url.params["api_action"], "inventory_assembly")
            self.assertEqual(request.url.params["operation"], "trash_images")
            self.assertEqual(request.url.params["document_id"], "42")
            self.assertEqual(request.url.params["dtype"], "1")
        self.assertEqual(json.loads(parse_qs(preview.content.decode())["image_ids"][0]), [102, 101])
        self.assertEqual(apply.url.params["preview_token"], "document-preview")
        self.assertEqual(json.loads(apply.content), [{"id": 102}, {"id": 101}])

    def test_reorder_includes_hidden_halves_and_unique_contiguous_sort(self):
        server.reorder_inventory_images([102, 101, 201], "order-preview")
        self.assertEqual(json.loads(self.requests[-1].content), [
            {"id": 102, "sortid": 1}, {"id": 101, "sortid": 2}, {"id": 201, "sortid": 3}])

    def test_inspection_pagination(self):
        server.inspect_inventory_assembly(12, limit=500, offset=500)
        request = self.requests[-1]
        self.assertEqual(request.url.params["operation"], "inspect")
        self.assertEqual(request.url.params["offset"], "500")

    def test_anonymous_cannot_preview_or_execute(self):
        self.client.authenticated = False
        with self.assertRaises(ApiError):
            server.preview_inventory_operation(12, "merge", 13)
        with self.assertRaises(ApiError):
            server.merge_inventories("token")
        self.assertEqual(self.requests, [])

    def test_uncertain_write_is_not_retried(self):
        attempts = []
        def timeout(request):
            attempts.append(request)
            raise httpx.ReadTimeout("interrupted", request=request)
        self.client.http.close()
        self.client.http = httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(timeout))
        with self.assertRaises(ApiError):
            server.merge_inventories("one-use")
        self.assertEqual(len(attempts), 1)


class PublicToolDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_stdio_server_lists_public_tools(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        env = {**os.environ, "VO_URL": "http://127.0.0.1", "VO_API_KEY": "",
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        params = StdioServerParameters(command=sys.executable, args=["-m", "velikie_opisi_mcp.server"], env=env)
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                listed = await session.list_tools()
                names = {tool.name for tool in listed.tools}
                login = next(tool for tool in listed.tools if tool.name == "login")
                self.assertFalse(login.input_schema.get("properties"))
                self.assertFalse({"crudProfile", "userManage", "rotateMcpKey", "setApiKey"} & names)
                self.assertTrue({"inspect_inventory_assembly", "preview_inventory_operation", "move_inventory_images",
                    "merge_inventories", "trash_empty_inventory", "trash_inventory_images", "reorder_inventory_images",
                    "preview_document_image_trash", "trash_document_images"} <= names)
                submit = next(tool for tool in listed.tools if tool.name == "inventory_recognition_submit")
                self.assertIn("results_file", submit.input_schema["properties"])
                results = submit.input_schema["properties"]["results"]["anyOf"][0]
                self.assertEqual(results["maxItems"], server.MAX_RECOGNITION_TARGETS)
                sheet_type = results["items"]["$ref"].removeprefix("#/$defs/")
                sheet = submit.input_schema["$defs"][sheet_type]
                self.assertEqual(set(sheet["required"]), {"image_id", "text"})
                self.assertEqual(sheet["properties"]["image_id"]["exclusiveMinimum"], 0)


if __name__ == "__main__":
    unittest.main()
