import unittest
from unittest.mock import patch

from velikie_opisi_mcp import server


class DisputeTest(unittest.TestCase):
    @patch.object(server, "api")
    def test_check_never_submits(self, api):
        client = api.return_value
        client.request.return_value = {"ok": False, "error_count": 1}
        self.assertFalse(server.job_check(7)["ok"])
        client.request.assert_called_once_with("job_check", post=True, body={"job_id": 7})

    @patch.object(server, "api")
    def test_own_chat_only(self, api):
        client = api.return_value
        client.request.return_value = {"messages": []}
        self.assertEqual(server.job_dispute(), {"messages": []})
        client.ready.assert_called_once_with()
        client.request.assert_called_once_with("job_dispute", post=True, body={"body": ""})
        server.job_dispute("test")
        client.request.assert_called_with("job_dispute", post=True, body={"body": "test"})
