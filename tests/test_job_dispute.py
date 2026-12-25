import unittest
from unittest.mock import patch

from velikie_opisi_mcp import server


class DisputeTest(unittest.TestCase):
    @patch.object(server, "api")
    def test_review_without_taking_assignment(self, api):
        client = api.return_value
        server.review_published_ai_cases(1)
        client.request.assert_called_once_with("review_published_ai_cases", post=True,
                                               body={"did": 1, "after_id": 0, "limit": 20})
        with self.assertRaises(ValueError):
            server.review_published_ai_cases(1, 5, changes={"caseTitle": "edit"})
        server.review_published_ai_cases(1, 5, changes={"caseTitle": "edit"}, model="test", revision="one")
        self.assertEqual(client.request.call_count, 2)
        self.assertEqual(client.request.call_args.kwargs["body"]["model"], "test")

    @patch.object(server, "api")
    def test_suggest_fix_requires_model(self, api):
        with self.assertRaises(ValueError):
            server.suggest_fix(1, 2, 3, changes={"col1": "edit"}, revision="one")
        server.suggest_fix(1, 2, 3, changes={"col1": "edit"}, revision="one", model="test")
        api.return_value.request.assert_called_once_with("suggest_fix", post=True, body={
            "dtype": 1, "did": 2, "row_id": 3, "changes": {"col1": "edit"},
            "model": "test", "revision": "one", "remark": ""})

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
