import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from velikie_opisi_mcp import monitor_setup as monitor, setup


class MonitorSetupTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(directory)
        self.python = self.home / "OCR Tools" / "python"
        self.enterContext(patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.home / "run")}, clear=True))
        self.enterContext(patch.object(os, "getuid", return_value=1000, create=True))
        self.enterContext(patch.object(Path, "home", return_value=self.home))

    def configure(self):
        monitor.configure_monitor(self.home, self.python,
                                  lambda: setup.package_asset(f"systemd/{monitor.APP_ID}.service"), setup.replace_file)

    def test_linux_registers_service_and_shortcuts_only_after_consent(self):
        desktop = self.home / "Desktop"
        desktop.mkdir()
        self.enterContext(patch.object(sys, "platform", "linux"))
        self.enterContext(patch.object(os, "geteuid", return_value=1000, create=True))
        available = {"apt-get", "sudo", "systemctl"}
        self.enterContext(patch.object(monitor.shutil, "which", side_effect=lambda name: name if name in available else None))
        self.enterContext(patch.object(monitor, "tkinter_available", side_effect=[False, True]))
        consent = self.enterContext(patch.object(monitor, "confirm", return_value=True))

        commands = []

        def run(command, **kwargs):
            commands.append(tuple(command))
            return subprocess.CompletedProcess(command, 0, b"not-found\n" if "show" in command else b"")

        with patch.object(monitor.subprocess, "run", side_effect=run):
            self.configure()
        self.assertEqual(consent.call_count, 2)
        self.assertEqual(commands, [
            ("sudo", "apt-get", "install", "-y", "--no-install-recommends", "python3-tk"),
            ("systemctl", "--user", "show", "-p", "LoadState", "--value", monitor.APP_ID + ".service"),
            ("systemctl", "--user", "daemon-reload"),
        ])
        unit = self.home / ".config/systemd/user" / (monitor.APP_ID + ".service")
        self.assertIn("Environment=" + monitor.escape_quoted(f"VO_MONITOR_PYTHON={self.python}", '\\\"'),
                      unit.read_text(encoding="utf-8"))
        icon = desktop / (monitor.APP_ID + ".desktop")
        menu = self.home / ".local/share/applications" / icon.name
        self.assertEqual(icon.read_bytes(), menu.read_bytes())
        self.assertIn(f" -m {monitor.MODULE} --app --service", icon.read_text(encoding="utf-8"))

    def test_linux_without_service_consent_installs_standalone_shortcut(self):
        self.enterContext(patch.object(sys, "platform", "linux"))
        self.enterContext(patch.object(monitor.shutil, "which", side_effect=lambda name: name if name == "systemctl" else None))
        self.enterContext(patch.object(monitor, "tkinter_available", return_value=True))
        consent = self.enterContext(patch.object(monitor, "confirm", return_value=False))
        with patch.object(monitor.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"not-found\n")) as systemctl:
            self.configure()
        consent.assert_called_once()
        systemctl.assert_called_once()
        menu = self.home / ".local/share/applications" / (monitor.APP_ID + ".desktop")
        self.assertIn(" --app\n", menu.read_text(encoding="utf-8"))
        self.assertFalse((self.home / ".config").exists())

    def test_linux_uses_existing_service_and_preserves_custom_launcher(self):
        self.enterContext(patch.object(sys, "platform", "linux"))
        self.enterContext(patch.object(monitor.shutil, "which", side_effect=lambda name: name if name == "systemctl" else None))
        self.enterContext(patch.object(monitor, "tkinter_available", return_value=True))
        confirm = self.enterContext(patch.object(monitor, "confirm"))
        menu = self.home / ".local/share/applications" / (monitor.APP_ID + ".desktop")
        desktop = self.home / "Desktop" / menu.name
        setup.replace_file(menu, b"custom launcher\n")
        desktop.parent.mkdir()
        with patch.object(monitor.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"loaded\n")) as systemctl:
            self.configure()
        self.assertEqual(menu.read_bytes(), b"custom launcher\n")
        self.assertIn(" --app --service", desktop.read_text(encoding="utf-8"))
        confirm.assert_not_called()
        systemctl.assert_called_once()

    def test_persistence_on_headless_linux_and_updates(self):
        unit = monitor.APP_ID + ".service"
        for existing, linger, enabled, consent in [
                (False, b"no", b"disabled", True), (True, b"no", b"enabled", True),
                (True, b"yes", b"disabled", True), (True, b"yes", b"enabled", False),
                (True, b"no", b"disabled", False)]:
            with self.subTest(existing=existing, linger=linger, enabled=enabled, consent=consent):
                commands = []

                def run(command, **kwargs):
                    commands.append(command)
                    output = b""
                    if "show" in command:
                        output = b"loaded" if existing else b"not-found"
                    if "show-user" in command:
                        output = b"yes" if any("enable-linger" in c for c in commands) else linger
                    if "is-enabled" in command:
                        output = enabled
                    return subprocess.CompletedProcess(command, 0, output)

                with (patch.object(sys, "platform", "linux"),
                      patch.object(monitor, "tkinter_available", return_value=False),
                      patch.object(monitor, "install_linux_tk", return_value=False),
                      patch.object(monitor.shutil, "which", side_effect=lambda name: name),
                      patch.object(monitor, "confirm", return_value=consent) as ask,
                      patch.object(monitor.subprocess, "run", side_effect=run)):
                    self.configure()
                if linger == b"yes" and enabled == b"enabled":
                    ask.assert_not_called()
                self.assertEqual(["loginctl", "enable-linger", "1000"] in commands, consent and linger == b"no")
                self.assertEqual(["systemctl", "--user", "enable", "--now", unit] in commands, consent)
                self.assertFalse(any("restart" in command for command in commands))

    def test_no_package_install_after_decline_or_without_terminal(self):
        self.enterContext(patch.object(os, "geteuid", return_value=0, create=True))
        self.enterContext(patch.object(monitor.shutil, "which", return_value="apt-get"))
        with patch.object(sys.stdin, "isatty", return_value=False), patch("builtins.input") as input_mock:
            with patch.object(monitor.subprocess, "run") as run:
                self.assertFalse(monitor.install_linux_tk(self.python))
                run.assert_not_called()
            input_mock.assert_not_called()

    def test_macos_launcher_opens_controls(self):
        monitor.mac_shortcut(self.home, self.python, setup.replace_file)
        bundle = self.home / "Desktop" / (monitor.NAME + ".app")
        info = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
        launch = (bundle / "Contents" / "MacOS" / info["CFBundleExecutable"]).read_text(encoding="utf-8")
        self.assertIn("exec ", launch)
        self.assertIn(f"-m {monitor.MODULE} --app", launch)

    def test_windows_shortcut_targets_installed_gui_entry(self):
        launcher = self.python.with_name(monitor.APP_ID + "-app.exe")
        launcher.parent.mkdir()
        launcher.touch()
        with patch.object(monitor.subprocess, "run") as run:
            monitor.windows_shortcut(self.python)
        self.assertEqual(run.call_args.kwargs["env"]["VO_MONITOR_SHORTCUT_TARGET"], str(launcher))
        self.assertIn("$link.Save()", run.call_args.args[0][-1])

    def test_dry_run_and_explicit_skip_do_not_configure_monitor(self):
        args = ("--dry-run", "--no-monitor")
        for flag in args:
            with self.subTest(flag=flag), patch.object(sys, "argv", ["setup", "--no-key", flag]):
                with patch.object(setup, "configuration", return_value={}), patch.object(setup, "configure_monitor") as monitor_setup:
                    setup.main(executable=self.python)
                monitor_setup.assert_not_called()

    def test_normal_installer_configures_monitor_even_without_key_prompt(self):
        with patch.object(sys, "argv", ["setup", "--no-key"]), patch.object(setup, "configuration", return_value={}):
            with patch.object(setup, "configure_monitor") as monitor_setup:
                setup.main(executable=self.python)
        self.assertEqual(monitor_setup.call_args.args[:2], (self.home, self.python))
