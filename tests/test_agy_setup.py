import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from velikie_opisi_mcp import agy_setup as setup, ocr_agent as agent


class AgySetupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        for mock in (patch.object(Path, "home", return_value=self.home),
                     patch.dict(os.environ, {}, clear=True),
                     patch.object(setup.shutil, "which", return_value=None)):
            mock.start()
            self.addCleanup(mock.stop)

    def test_discovery_without_path(self):
        (self.home / ".config/Antigravity/logs").mkdir(parents=True)
        self.assertTrue(setup.installed_app(self.home))
        file = self.home / ".local/bin" / ("agy.exe" if os.name == "nt" else "agy")
        file.parent.mkdir(parents=True)
        file.touch(mode=0o700)
        self.assertEqual(setup.binary(), str(file))
        os.environ["VO_AGY"] = "relative"
        with self.assertRaises(RuntimeError):
            setup.binary()

    def test_skip_and_dry_run(self):
        with patch.object(setup, "installed_app", return_value=False), patch.object(setup, "install") as install, \
                patch.object(setup, "binary", side_effect=FileNotFoundError) as binary:
            setup.configure(self.home)
            binary.assert_not_called()
            setup.configure(self.home, force=True, dry_run=True)
            install.assert_not_called()

    def test_install_and_login_over_ssh(self):
        os.environ["SSH_CONNECTION"] = "remote"
        gui = {"DISPLAY": ":9"}
        with patch.object(setup, "binary", side_effect=[FileNotFoundError, "agy"]), \
                patch.object(setup, "installed_app", return_value=True), patch.object(setup, "install") as install, \
                patch.object(agent, "environment", return_value=gui), patch.object(setup.sys, "stdin") as stdin, \
                patch.object(agent, "login_status", side_effect=[False, True]) as status, \
                patch.object(setup, "confirm", return_value=True), patch.object(setup.subprocess, "run") as run:
            stdin.isatty.return_value = True
            setup.configure(self.home)
            install.assert_called_once()
            run.assert_called_once_with(["agy", "login", "--no-browser"], env=gui, check=True)
            self.assertEqual(status.call_count, 2)

    def test_no_prompt_for_existing_login_or_noninteractive_install(self):
        with patch.object(setup, "binary", return_value="agy"), patch.object(setup.sys, "stdin") as stdin, \
                patch.object(agent, "login_status", side_effect=[True, False]), patch.object(setup, "confirm") as ask:
            stdin.isatty.return_value = True
            setup.configure(self.home, force=True)
            stdin.isatty.return_value = False
            setup.configure(self.home, force=True)
            ask.assert_not_called()

    def test_monitor_uses_app_session_and_filters_environment(self):
        bus = "DBUS_SESSION_BUS_ADDRESS"
        os.environ.update({bus: "unix:path=shell", "SSH_CLIENT": "remote", "GOOGLE_TEST": "omit"})
        for index, (name, address) in enumerate([("xfce4-session", "shell"), ("antigravity-app", "app")]):
            folder = self.home / str(index)
            folder.mkdir()
            (folder / "comm").write_bytes(name.encode())
            (folder / "environ").write_bytes(os.fsencode(
                f"HOME={self.home}\0{bus}=unix:path={address}\0DISPLAY=:9\0PRIVATE=omit"))
        with patch.object(agent.sys, "platform", "linux"), \
                patch.object(os, "geteuid", create=True, return_value=self.home.stat().st_uid):
            sessions = list(agent.desktop_sessions(self.home))
        with patch.object(agent, "desktop_sessions", side_effect=lambda: iter(sessions)), \
                patch.object(agent, "login_status", return_value=True):
            env = agent.environment()
            self.assertEqual(env[bus], "unix:path=app")
            self.assertFalse({"SSH_CLIENT", "GOOGLE_TEST", "PRIVATE"} & env.keys())
            self.assertEqual(agent.require_login(use_desktop=True), {bus: "unix:path=app", "DISPLAY": ":9", "SSH_CLIENT": None})
