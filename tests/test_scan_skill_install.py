import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from velikie_opisi_mcp.scan_skill import RECEIPT, SCAN_SKILL, SCAN_SKILL_FILES, scan_skill_edits
from velikie_opisi_mcp.setup import CLIENTS, SERVER, asset, configuration, replace_file


class ScanSkillInstallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.executable = self.home / "MCP environment" / "python"
        self.url = "https://example.test"
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def apply(self, edits):
        for path, data in edits.items():
            replace_file(path, data)

    def test_installs_and_updates_the_shared_skill_for_each_client(self):
        roots = {
            "antigravity": self.home / ".gemini/config/skills",
            "codex": self.home / ".agents/skills",
            "claude": self.home / ".claude/skills",
        }
        edits = configuration(self.home, self.executable, CLIENTS, self.url)
        for name, root in roots.items():
            self.assertIn(root / "recognize-inventory/SKILL.md", edits, name)
            for file in SCAN_SKILL_FILES:
                self.assertEqual(edits[root / SCAN_SKILL / file], asset(f"{SCAN_SKILL}/{file}").encode("utf-8"))
        self.apply(edits)
        self.assertEqual(configuration(self.home, self.executable, CLIENTS, self.url), {})
        claude = json.loads((self.home / ".claude.json").read_text(encoding="utf-8"))
        self.assertEqual(claude["mcpServers"][SERVER]["command"], str(self.executable))
        self.assertEqual(claude["mcpServers"][SERVER]["type"], "stdio")

        destination = roots["claude"] / SCAN_SKILL
        def next_asset(relative):
            data = asset(relative)
            return data + "\nUpdated instructions.\n" if relative.endswith("/SKILL.md") else data

        self.apply(scan_skill_edits(destination, next_asset))
        self.assertTrue((destination / "SKILL.md").read_text(encoding="utf-8").endswith("Updated instructions.\n"))

    def test_metric_setup_is_installed_with_the_scan_skill(self):
        destination = self.home / SCAN_SKILL
        edits = scan_skill_edits(destination, asset)
        main = edits[destination / "SKILL.md"].decode()
        guide = edits[destination / "references/metric-books.md"].decode()
        for term in ("references/metric-books.md", "docInstruction", "fieldMeaning=2", "document_fields"):
            self.assertIn(term, main)
        for term in ("dbColNum", "fieldMeaning=1", "fieldMeaning=2", "ДД.ММ.ГГГГ", "№+пол"):
            self.assertIn(term, guide)
        self.assertEqual(sum(line.startswith("[МК dtid=") for line in guide.splitlines()), 3)

    def test_installs_the_recognition_prompt_linked_from_the_scan_skill(self):
        destination = self.home / SCAN_SKILL
        edits = scan_skill_edits(destination, asset)
        self.apply(edits)
        reference = "references/inventory-recognition-system-prompt.md"
        self.assertIn(f"({reference})", (destination / "SKILL.md").read_text(encoding="utf-8"))
        self.assertEqual(
            (destination / reference).read_text(encoding="utf-8"), asset(f"{SCAN_SKILL}/{reference}")
        )

    def test_preserves_personal_codex_copy_and_uses_claude_profile_override(self):
        codex = self.home / "codex-config"
        claude = self.home / "claude-config"
        private = codex / "skills" / SCAN_SKILL
        private.mkdir(parents=True)
        (private / "SKILL.md").write_text("Personal instructions\n", encoding="utf-8")
        with patch.dict(os.environ, {"CODEX_HOME": str(codex), "CLAUDE_CONFIG_DIR": str(claude)}):
            edits = configuration(self.home, self.executable, ("codex", "claude"), self.url)
        self.assertTrue(all(SCAN_SKILL not in path.parts or path.is_relative_to(claude) for path in edits))
        self.apply(edits)
        self.assertTrue((claude / ".claude.json").exists())
        self.assertTrue((claude / "skills" / SCAN_SKILL / "references/site-operations.md").is_file())
        self.assertFalse((self.home / ".gemini").exists())

    def test_preserves_personal_edit_after_managed_install(self):
        destination = self.home / SCAN_SKILL
        self.apply(scan_skill_edits(destination, asset))
        (destination / "references/site-operations.md").write_text("Personal notes\n", encoding="utf-8")
        self.assertTrue((destination / RECEIPT).is_file())
        self.assertEqual(scan_skill_edits(destination, asset), {})
