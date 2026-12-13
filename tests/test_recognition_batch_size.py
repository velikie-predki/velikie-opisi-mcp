import unittest
from unittest.mock import AsyncMock, patch

from mcp.server.mcpserver.exceptions import ToolError

from velikie_opisi_mcp import server


class RecognitionBatchSizeTests(unittest.IsolatedAsyncioTestCase):
    async def test_requested_size_and_server_ceiling_are_forwarded(self):
        with patch.object(server, "_inventory_recognition", new_callable=AsyncMock) as request:
            request.side_effect = lambda *args, **kwargs: {"images": [], "batch_size_limit": 50}
            for action in ("images", "exchange"):
                tool = getattr(server, f"inventory_recognition_{action}")
                response = await tool(12, batch_size=40)
                self.assertIn('"batch_size_limit": 50', response[0].text)
                self.assertEqual(request.await_args.args, (12, action))
                self.assertEqual(request.await_args.kwargs["batch_size"], 40)
                self.assertNotIn("output_token_budget", request.await_args.kwargs)
                await tool(12, limit=10)
                self.assertNotIn("batch_size", request.await_args.kwargs)
                self.assertNotIn("output_token_budget", request.await_args.kwargs)

    async def test_automatic_size_uses_a_budget_unless_disabled(self):
        with patch.object(server, "_inventory_recognition", new_callable=AsyncMock) as request:
            request.side_effect = lambda *args, **kwargs: {"images": [], "adaptive_batch_size": 30}
            for tool in (server.inventory_recognition_images, server.inventory_recognition_exchange):
                response = await tool(12)
                self.assertIn('"adaptive_batch_size": 30', response[0].text)
                self.assertEqual(request.await_args.kwargs["output_token_budget"], 32768)
                await tool(12, output_token_budget=4096)
                self.assertEqual(request.await_args.kwargs["output_token_budget"], 4096)
                await tool(12, output_token_budget=None)
                self.assertNotIn("output_token_budget", request.await_args.kwargs)

    async def test_conflicting_size_arguments_do_not_reach_site(self):
        with patch.object(server, "_inventory_recognition", new_callable=AsyncMock) as request:
            for tool in (server.inventory_recognition_images, server.inventory_recognition_exchange):
                with self.assertRaises(ToolError):
                    await tool(12, limit=20, batch_size=40)
            request.assert_not_awaited()
