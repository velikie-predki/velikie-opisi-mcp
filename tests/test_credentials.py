import getpass
import io
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from velikie_opisi_mcp.client import Client
from velikie_opisi_mcp.credentials import (
    DEFAULT_URL, SERVICE, CredentialStoreUnavailable, prompt_for_key, saved_key,
)


class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.key = "vo_mcp_" + "a" * 48
        self.store = Mock()
        self.store.get_password.return_value = None
        environment = patch.dict(os.environ, {}, clear=True)
        terminal = patch("sys.stdin.isatty", return_value=True)
        keyring = patch("velikie_opisi_mcp.credentials.native_store", return_value=self.store)
        for patcher in (environment, terminal, keyring):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_hidden_prompt_saves_key_for_selected_site(self):
        url = "https://example.com/vo"
        output = io.StringIO()
        with patch.object(getpass, "getpass", return_value=self.key), redirect_stdout(output):
            prompt_for_key(url)
        self.store.set_password.assert_called_once_with(SERVICE, url, self.key)
        self.assertNotIn(self.key, output.getvalue())

    def test_hidden_prompt_can_be_skipped(self):
        with patch.object(getpass, "getpass", return_value=""), redirect_stdout(io.StringIO()):
            prompt_for_key(DEFAULT_URL)
        self.store.set_password.assert_not_called()

    def test_hidden_input_failure_never_saves_key(self):
        with patch.object(getpass, "getpass", side_effect=getpass.GetPassWarning), redirect_stdout(io.StringIO()):
            with self.assertRaises(CredentialStoreUnavailable):
                prompt_for_key(DEFAULT_URL)
        self.store.set_password.assert_not_called()

    def test_existing_keys_are_skipped_until_explicit_replacement(self):
        self.store.get_password.return_value = "previous key"
        with patch.object(getpass, "getpass", return_value=self.key) as read, redirect_stdout(io.StringIO()):
            prompt_for_key(DEFAULT_URL)
            read.assert_not_called()
            prompt_for_key(DEFAULT_URL, replace=True)
        self.store.set_password.assert_called_once_with(SERVICE, DEFAULT_URL, self.key)

    def test_client_scopes_key_to_site_and_prefers_environment(self):
        self.store.get_password.return_value = self.key
        client = Client("https://EXAMPLE.com/vo/")
        self.addCleanup(client.close)
        with patch.dict(os.environ, {"VO_API_KEY": "configured"}):
            self.assertEqual(client._api_key(), "configured")
            self.store.get_password.assert_not_called()
        self.assertEqual(client._api_key(), self.key)
        self.store.get_password.assert_called_once_with(SERVICE, "https://example.com/vo")

    def test_unavailable_store_preserves_anonymous_access(self):
        self.store.get_password.side_effect = RuntimeError
        self.assertIsNone(saved_key(DEFAULT_URL))


if __name__ == "__main__":
    unittest.main()
