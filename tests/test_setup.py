import json
import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from velikie_opisi_mcp.ocr_notifications import SIDECAR
from velikie_opisi_mcp.setup import CLIENTS, SERVER, configuration, replace_file


class SetupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.python = self.home / "OCR Tools" / "python.exe"
        self.url = "https://example.test"
        self.enterContext(patch.dict(os.environ, {"VO_API_KEY": "test-token"}, clear=True))

    def test_fresh_profiles_and_repeat_install(self):
        edits = configuration(self.home, self.python, CLIENTS, self.url)
        for name in ("metric-books.md", "inventory-recognition-system-prompt.md"):
            self.assertEqual(sum(path.name == name for path in edits), len(CLIENTS), name)
        self.assertEqual(len(edits), 27)
        self.assertEqual(list(self.home.iterdir()), [])
        ag = self.home / ".gemini" / "config"
        self.assertEqual(SERVER, "velikie-opisi-public")
        self.assertEqual(json.loads(edits[ag / "mcp_config.json"])["mcpServers"][SERVER]["command"], str(self.python))
        self.assertIn("PreInvocation", json.loads(edits[ag / "hooks.json"])["velikie-opisi-queue"])
        self.assertTrue(json.loads(edits[ag / "config.json"])["sidecars"][SIDECAR]["enabled"])
        sidecar = json.loads(edits[ag / "sidecars" / SIDECAR / "sidecar.json"])
        self.assertEqual(sidecar["command"], str(self.python))
        self.assertEqual(sidecar["args"], ["-m", "velikie_opisi_mcp.ocr_notifications"])
        self.assertIn(b"velikie_opisi_mcp.antigravity_queue", edits[ag / "skills/recognize-inventory/SKILL.md"])
        codex = self.home / ".codex"
        server = tomllib.loads(edits[codex / "config.toml"].decode())["mcp_servers"][SERVER]
        self.assertEqual(server["env"], {"VO_URL": self.url})
        self.assertEqual(server["env_vars"], ["VO_API_KEY"])
        self.assertIn(b"velikie_opisi_mcp.codex_usage", edits[codex / "hooks.json"])
        self.assertIn(self.home / ".agents/skills/recognize-inventory/SKILL.md", edits)
        self.assertEqual(json.loads(edits[self.home / ".claude.json"])["mcpServers"][SERVER]["type"], "stdio")
        self.assertIn(self.home / ".claude/skills/recognize-inventory/SKILL.md", edits)
        for path, content in edits.items():
            self.assertNotIn(b"test-token", content)
            replace_file(path, content)
        self.assertEqual(configuration(self.home, self.python, CLIENTS, self.url), {})

    def test_preserves_explicitly_disabled_notification_sidecar(self):
        profile = self.home / ".gemini/config/config.json"
        profile.parent.mkdir(parents=True)
        current = {"sidecars": {SIDECAR: {"enabled": False}, "another": {"enabled": True}}}
        profile.write_text(json.dumps(current), encoding="utf-8")
        self.assertNotIn(profile, configuration(self.home, self.python, ("antigravity",), self.url))

    def test_existing_servers_and_other_hooks_are_preserved(self):
        claude = self.home / ".claude.json"
        existing = b'{"mcpServers":{"velikie-opisi-public-prod":{"env":{"VO_API_KEY":"existing"}}},"theme":"dark"}'
        claude.write_bytes(existing)
        codex = self.home / "codex-config"
        codex.mkdir()
        original = b'# keep this comment\n[features]\nexample = true\n'
        (codex / "config.toml").write_bytes(original)
        other_hook = {"type": "command", "command": "other hook"}
        previous_hook = {"type": "command", "command": "python codex_usage.py"}
        current = {"hooks": {"PreToolUse": [{"matcher": ".*", "hooks": [other_hook, previous_hook]}], "Stop": []}}
        (codex / "hooks.json").write_text(json.dumps(current), encoding="utf-8")
        with patch.dict(os.environ, {"CODEX_HOME": str(codex)}):
            edits = configuration(self.home, self.python, ("codex", "claude"), self.url)
        self.assertNotIn(claude, edits)
        self.assertEqual(claude.read_bytes(), existing)
        self.assertTrue(edits[codex / "config.toml"].startswith(original))
        hooks = json.loads(edits[codex / "hooks.json"])["hooks"]
        self.assertEqual(hooks["Stop"], [])
        self.assertEqual(hooks["PreToolUse"][0]["hooks"], [other_hook])
        self.assertEqual(len(hooks["PreToolUse"]), 2)

    def test_invalid_configuration_is_detected_before_writing(self):
        (self.home / ".claude.json").write_bytes(b'{"mcpServers":}')
        with self.assertRaisesRegex(ValueError, r"\.claude\.json"):
            configuration(self.home, self.python, CLIENTS, self.url)
        self.assertFalse((self.home / ".gemini").exists())
        self.assertFalse((self.home / ".codex").exists())
