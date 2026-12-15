import unittest
from unittest.mock import Mock, patch

from mcp.server.mcpserver.exceptions import ToolError

from velikie_opisi_mcp import server
from velikie_opisi_mcp.client import ConnectionFailed


class CaseTrashTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.enterContext(patch.object(server, "client", self.api))

    def test_single_case_uses_exact_inventory_and_is_not_retried(self):
        self.api.ajax.side_effect = ConnectionFailed("Check the case before retrying.")
        with self.assertRaises(ToolError):
            server.trash_cases(12, [42])
        self.api.ajax.assert_called_once_with(
            "crudCaseList", {"crud": "d", "iid": 12}, json_body={"case_ids": [42]})

    def test_preview_alone_is_not_confirmation(self):
        self.api.ajax.return_value = {"preview_token": "preview"}
        self.assertEqual(server.preview_case_trash(12, [42, 43])["preview_token"], "preview")
        self.api.ajax.assert_called_once_with("crudCaseList", {"crud": "r", "action": "previewTrash", "iid": 12},
                                             json_body={"case_ids": [42, 43]})
        self.api.reset_mock()
        with self.assertRaises(ToolError):
            server.trash_cases(12, [42, 43], preview_token="preview")
        with self.assertRaises(ToolError):
            server.trash_cases(12, [42, 43], preview_token="preview", confirmed_case_ids=[42, 44])
        with self.assertRaises(ToolError):
            server.trash_cases(12, [42], preview_token="preview", confirmed_case_ids=[42, 43])
        self.api.ajax.assert_not_called()

    def test_confirmed_bulk_uses_the_original_scope(self):
        self.api.ajax.return_value = {"changed": True, "deleted_ids": [42, 43]}
        receipt = server.trash_cases(12, [42, 43], preview_token="preview", confirmed_case_ids=[43, 42])
        self.assertEqual(receipt["deleted_ids"], [42, 43])
        self.api.ajax.assert_called_once_with("crudCaseList", {"crud": "d", "iid": 12}, json_body={
            "case_ids": [42, 43], "confirmed_case_ids": [43, 42], "preview_token": "preview",
        })
