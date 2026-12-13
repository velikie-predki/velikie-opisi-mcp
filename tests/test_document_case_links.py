import unittest
from unittest.mock import Mock, patch

from mcp.server.mcpserver.exceptions import ToolError

from velikie_opisi_mcp import server
from velikie_opisi_mcp.client import ApiError


class DocumentCaseLinkTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        client = patch.object(server, "client", self.api)
        client.start()
        self.addCleanup(client.stop)

    def test_list_passes_page_and_uses_server_total(self):
        self.api.ajax.return_value = {"totalCount": 3, "table": [{"id": 9, "cid": 42}]}
        result = server.list_document_case_links(12, limit=1, offset=1)
        self.api.ajax.assert_called_once_with("crudDocumentCase", {"did": 12, "crud": "r", "start": 1, "limit": 1}, rows=None)
        self.assertEqual(result["items"], [{"id": 9, "cid": 42}])
        self.assertEqual(result["next_offset"], 2)

    def test_case_id_and_cipher_use_the_same_document_route(self):
        self.api.ajax.return_value = {"changed": False, "table": [{"id": 9, "cid": 42}]}
        receipt = server.link_document_case(12, case_id=42)
        self.api.ajax.assert_called_once_with("crudDocumentCase", {"did": 12, "crud": "c"}, rows=[{"cid": 42}])
        self.assertEqual(receipt, {"document_id": 12, "link_id": 9, "case_id": 42, "changed": False})
        self.api.reset_mock()
        cipher = server.DocumentCaseCipher(archive="Archive", fund="235", inventory="4", case="211", chapter="A")
        self.assertEqual(server.link_document_case(12, cipher=cipher), receipt)
        self.api.ajax.assert_called_once_with("crudDocumentCase", {"did": 12, "crud": "c"}, rows=[{
            "archive": "Archive", "fundNumFull": "235", "invNumFull": "4", "caseNumFull": "211", "chapter": "A",
        }])

    def test_unlink_uses_link_id_and_does_not_retry_writes(self):
        self.api.ajax.side_effect = ApiError("Link belongs to another document")
        with self.assertRaisesRegex(ToolError, "another document"):
            server.unlink_document_case(12, 9)
        self.api.ajax.assert_called_once_with("crudDocumentCase", {"did": 12, "crud": "d"}, rows=[{"id": 9}])

    def test_link_requires_exactly_one_selector(self):
        with self.assertRaises(ToolError):
            server.link_document_case(12)
        cipher = server.DocumentCaseCipher(archive="Archive", fund="235", inventory="4", case="211")
        with self.assertRaises(ToolError):
            server.link_document_case(12, case_id=42, cipher=cipher)
        self.api.ajax.assert_not_called()


if __name__ == "__main__":
    unittest.main()
