import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx

from velikie_opisi_mcp import server
from velikie_opisi_mcp.client import ApiError, Client


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.response = {"success": True, "table": []}
        def handle(request):
            if request.url.params["api_action"] == "session":
                return httpx.Response(200, json={"csrf": "token", "authenticated": True, "can_enter_closed": True})
            self.requests.append(request)
            return httpx.Response(200, json=self.response)
        self.client = Client("https://example.test", httpx.MockTransport(handle))
        self.client.csrf = "token"
        self.client.authenticated = True
        self.client.auto_login = False
        self.addCleanup(self.client.close)
        self.binding = patch.object(server, "client", self.client)
        self.binding.start(); self.addCleanup(self.binding.stop)

    def test_content_type_is_independent_from_document_kind(self):
        server.create_document(5, "Book", content_type=1)
        row = json.loads(self.requests[-1].content)[0]
        self.assertEqual((row["docDataType"], row["docContentType"], row["viewMode"]), (0, 1, 0))
        server.admin_update("documents", [{"id": 9, "docContentType": 2}], {"pid": 5})
        self.assertEqual(json.loads(self.requests[-1].content)[0]["docContentType"], 2)
        with self.assertRaises(ApiError):
            server.create_document(5, "Book", fields={"docContentType": 3}, content_type=1)

    def test_create_each_document_kind(self):
        for kind, expected in [("table", 0), ("text", 1), ("link", 2)]:
            server.create_document(5, "Document", kind, "https://archive.test/item" if kind == "link" else None)
            request = self.requests[-1]
            self.assertEqual(request.url.params["oper"], "crudDocumentList")
            self.assertEqual(request.url.params["pid"], "5")
            row = json.loads(request.content)[0]
            self.assertEqual(row["docDataType"], expected)
            if kind == "link":
                self.assertEqual(row["docURL"], "https://archive.test/item")

    def test_missing_link_and_existing_kind_conversion_rejected(self):
        with self.assertRaises(ApiError):
            server.create_document(5, "Link", "link")
        with self.assertRaises(ApiError):
            server.admin_update("documents", [{"id": 10, "docDataType": 1}])
        self.assertEqual(self.requests, [])

    def test_inventory_configuration_uses_existing_crud(self):
        server.admin_list("inventory_fields", {"iid": 10})
        self.assertEqual(self.requests[-1].url.params["oper"], "crudInventoryConfig")
        for action, crud in [("create", "c"), ("update", "u"), ("delete", "d")]:
            rows = [{"id": 12, "fieldName": "caseTitle", "showOrder": 2}]
            server.configure_fields(10, 0, action, rows)
            request = self.requests[-1]
            self.assertEqual(request.url.params["iid"], "10")
            self.assertEqual(request.url.params["crud"], crud)
            self.assertEqual(json.loads(request.content), rows)
            if action == "delete":
                self.assertEqual(request.url.params["delFunc"], "delete")

    def test_document_field_configuration_requires_type(self):
        with self.assertRaises(ApiError):
            server.configure_fields(10, 1, "create", [{"fieldTitle": "Name"}])
        server.configure_fields(10, 1, "update", [{"id": 12, "fieldTitle": "Name"}], data_type_id=7)
        request = self.requests[-1]
        self.assertEqual(request.url.params["oper"], "crudDocumentConfig")
        self.assertEqual(request.url.params["did"], "10")
        self.assertEqual(request.url.params["dtid"], "7")

    def test_document_types_create_update_delete(self):
        for action, crud in [("create", "c"), ("update", "u"), ("delete", "d")]:
            server.configure_document_types(10, action, [{"id": 7, "dtTitle": "People"}])
            request = self.requests[-1]
            self.assertEqual(request.url.params["oper"], "crudDocumentType")
            self.assertEqual(request.url.params["crud"], crud)
            self.assertEqual(request.url.params["did"], "10")

    def test_list_presets_hides_php_serialization(self):
        self.response["table"] = [{"id": 1, "title": "Fields", "data": "a:1:{...}"}]
        result = server.list_presets(5, 0, "fields", include_global=False)
        self.assertEqual(result["table"], [{"id": 1, "title": "Fields"}])
        self.assertEqual(self.requests[-1].url.params["cat"], "0")
        self.assertEqual(self.requests[-1].url.params["noGlobal"], "1")

    def test_read_saved_and_live_fields(self):
        server.read_field_preset(5, 0, title="Fields")
        self.assertEqual(self.requests[-1].url.params["srcTitle"], "Fields")
        server.read_field_preset(5, 1, target_id=10)
        self.assertEqual(self.requests[-1].url.params["fromDocument"], "1")
        self.assertEqual(self.requests[-1].url.params["did"], "10")

    def test_save_current_fields_and_import_settings(self):
        server.save_preset(10, 0, "Fields")
        request = self.requests[-1]
        self.assertEqual(request.url.params["action"], "save")
        self.assertEqual(request.url.params["cat"], "0")
        self.assertNotIn(b"presetData", request.content)
        settings = {"cfg": {"skipFirstRows": 2}, "colCfg": {"caseTitle": ["A"]}}
        server.save_preset(10, 0, "Import", "import", settings)
        request = self.requests[-1]
        form = parse_qs(request.content.decode())
        self.assertEqual(json.loads(form["presetData"][0]), settings)
        self.assertNotIn("presetData", request.url.params)
        self.assertEqual(request.url.params["cat"], "2")

    def test_import_presets_load_without_importing_records(self):
        settings = {"cfg": {"skipFirstRows": 2}, "colCfg": {"col1": ["A"]}}
        self.response["presetData"] = json.dumps(settings)
        result = server.load_import_preset(10, 1, "Import")
        self.assertEqual(result["presetData"], settings)
        self.assertEqual(self.requests[-1].url.params["oper"], "presetManage")
        self.assertEqual(self.requests[-1].url.params["type"], "0")
        server.load_import_preset(10, 1, previous=True)
        self.assertEqual(self.requests[-1].url.params["type"], "1")

    def test_apply_and_delete_presets(self):
        server.apply_field_preset(10, 1, "Fields")
        self.assertEqual(self.requests[-1].url.params["action"], "load")
        server.delete_preset(10, 1, "Import", "import", global_preset=True)
        request = self.requests[-1]
        self.assertEqual(request.url.params["action"], "delete")
        self.assertEqual(request.url.params["cat"], "2")
        self.assertEqual(parse_qs(request.content.decode())["global"], ["1"])

    def test_copy_and_import_json_field_presets(self):
        server.copy_field_preset(5, 6, 1, "Fields", "Copy")
        request = self.requests[-1]
        self.assertEqual(request.url.params["srcPid"], "5")
        self.assertEqual(request.url.params["pid"], "6")
        payload = {"_format": "velikie-preset-docfields", "version": 1, "dtype": 1,
            "data": [{"dtTitle": "People", "dc": [{"dbColNum": 1, "fieldTitle": "Name"}]}]}
        server.import_field_preset(6, 1, payload, title="Imported")
        self.assertEqual(json.loads(self.requests[-1].content), payload)
        self.assertEqual(self.requests[-1].url.params["action"], "import")
        server.import_field_preset(6, 1, payload, target_id=10)
        self.assertEqual(self.requests[-1].url.params["action"], "applyFile")

    def test_invalid_configuration_parameters_do_not_issue_requests(self):
        with self.assertRaises(ApiError):
            server.configure_document_types(10, "delete", [{}])
        with self.assertRaises(ApiError):
            server.save_preset(10, 0, "Import", "import", {"cfg": {}})
        with self.assertRaises(ApiError):
            server.import_field_preset(5, 1, {})
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()
