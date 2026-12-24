"""Discover the App and bootstrap Google's subscription CLI for OCR."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from .monitor_setup import confirm


def installed_app(home):
    if any(shutil.which(name) for name in ("antigravity-app", "antigravity")):
        return True
    if any((home / ".config/Antigravity" / name).exists() for name in ("bin", "logs")):
        return True
    roots = [home / "Applications", Path("/Applications"), home / ".local", Path("/opt")]
    roots.extend(Path(os.environ[k]) for k in ("LOCALAPPDATA", "ProgramFiles", "APPDATA") if os.environ.get(k))
    return any((root / rel).exists() for root in roots for rel in (
        "Antigravity.app", "Google Antigravity.app", "Antigravity App.app",
        "google-antigravity/antigravity", "antigravity/antigravity", "Antigravity/antigravity",
        "Programs/Antigravity/Antigravity.exe", "Programs/Antigravity App/Antigravity App.exe",
        "Antigravity/Antigravity.exe", "Antigravity/logs", "share/applications/google-antigravity.desktop"))


def binary():
    home = Path.home()
    name = "agy.exe" if os.name == "nt" else "agy"
    override = os.environ.get("VO_AGY")
    paths = [home / ".velikie-opisi-mcp" / name, home / ".local/bin" / name]
    if os.name == "nt":
        paths.append(Path(os.getenv("LOCALAPPDATA") or home / "AppData/Local") / "agy/bin" / name)
    else:
        paths.extend(Path(folder) / name for folder in ("/usr/local/bin", "/usr/bin", "/opt/homebrew/bin"))
    if override:
        paths = [Path(override).expanduser()]
    elif found := shutil.which(name):
        paths.insert(0, Path(found))
    for path in paths:
        if path.is_absolute() and path.is_file() and os.access(path, os.X_OK):
            return str(path)
    if override:
        raise RuntimeError("Проверьте VO_AGY. Нужен абсолютный путь к исполняемому файлу agy.")
    raise FileNotFoundError("Antigravity CLI не найден. Повторите установку с --client antigravity --install-agy.")


def install():
    # Use Google's platform installer, including its release checksum check.
    windows = os.name == "nt"
    script = "install.ps1" if windows else "install.sh"
    with tempfile.TemporaryDirectory() as directory:
        file = Path(directory) / script
        subprocess.run(["curl.exe" if windows else "curl", "--proto", "=https", "-fsSL", "--retry", "2",
                        "--connect-timeout", "15", "-o", str(file), "https://antigravity.google/cli/" + script],
                       check=True, timeout=100)
        command = ["powershell.exe", "-NoProfile", "-File"] if windows else ["bash"]
        subprocess.run([*command, str(file)], check=True, timeout=1200, stdin=subprocess.DEVNULL)


def configure(home, *, force=False, dry_run=False, login=False):
    if not (force or login or installed_app(home)):
        return
    try:
        try:
            command = binary()
        except FileNotFoundError:
            if dry_run:
                print("Would install Antigravity CLI (agy).")
                return
            print("Устанавливаю Antigravity CLI с antigravity.google.")
            install()
            command = binary()
        if dry_run:
            print("Would check Antigravity CLI login.")
            return
        from . import ocr_agent as agent
        env = agent.environment()
        if agent.login_status(env):
            print("Antigravity CLI: вход подтверждён.")
            return
        if not sys.stdin or not sys.stdin.isatty() or not (login or confirm("Войти в Antigravity CLI через Google сейчас?")):
            print("Для входа повторите установку с --login-agy в терминале пользователя Antigravity.")
            return
        flags = ["--no-browser"] if os.environ.get("SSH_CONNECTION") or (
            sys.platform.startswith("linux") and not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))) else []
        subprocess.run([command, "login", *flags], env=env, check=True)
        if not agent.login_status(env):
            raise RuntimeError("Вход не подтверждён")
        print("Antigravity CLI: вход подтверждён.")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Не удалось настроить Antigravity CLI ({type(exc).__name__}). "
              "Проверьте VO_AGY, доступ к antigravity.google и повторите установку с --login-agy.",
              file=sys.stderr)
