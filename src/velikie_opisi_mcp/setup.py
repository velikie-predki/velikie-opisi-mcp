"""Register the MCP, skills and usage hooks in user-level client profiles."""

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
import tomllib
from importlib import metadata
from pathlib import Path

from . import agy_setup
from .credentials import DEFAULT_URL, CredentialStoreUnavailable, prompt_for_key, site_url
from .monitor_setup import configure_monitor
from .ocr_notifications import SIDECAR
from .scan_skill import SCAN_SKILL, scan_skill_edits

PACKAGE = "velikie-opisi-mcp"
SERVER = "velikie-opisi-public"
SERVER_NAMES = (SERVER, "velikie-opisi-public-prod")
CLIENTS = ("antigravity", "codex", "claude")


def asset(relative: str) -> str:
    return package_asset(f"skills/{relative}")


def package_asset(relative: str) -> str:
    source = Path(__file__).resolve().parents[2] / relative
    if source.is_file():
        return source.read_text(encoding="utf-8")
    distribution = metadata.distribution(PACKAGE)
    suffix = f"share/{PACKAGE}/{relative}"
    for file in distribution.files or ():
        if file.as_posix().endswith(suffix):
            return distribution.locate_file(file).read_text(encoding="utf-8")
    raise FileNotFoundError(suffix)


def read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        content = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(content, dict):
            raise ValueError("expected a JSON object")
        return content
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def json_bytes(content: dict) -> bytes:
    return (json.dumps(content, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def json_server(path: Path, server: dict) -> bytes | None:
    content = read_json(path)
    servers = content.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"{path}: mcpServers must be an object")
    if any(name in servers for name in SERVER_NAMES):
        return None
    servers[SERVER] = server
    return json_bytes(content)


def codex_server(path: Path, executable: str, url: str) -> bytes | None:
    original = path.read_bytes() if path.exists() else b""
    try:
        existing = tomllib.loads(original.decode("utf-8-sig"))
        if any(name in existing.get("mcp_servers", {}) for name in SERVER_NAMES):
            return None
        suffix = (
            f"\n\n[mcp_servers.{SERVER}]\n"
            f"command = {json.dumps(executable, ensure_ascii=False)}\n"
            'args = ["-m", "velikie_opisi_mcp.server"]\n'
            'env_vars = ["VO_API_KEY"]\n'
            f"\n[mcp_servers.{SERVER}.env]\n"
            f"VO_URL = {json.dumps(url, ensure_ascii=False)}\n"
        ).encode("utf-8")
        updated = original + suffix if original else suffix.lstrip()
        tomllib.loads(updated.decode("utf-8-sig"))
        return updated
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


def command(executable: str, module: str, *args: str) -> str:
    argv = [executable, "-m", f"velikie_opisi_mcp.{module}", *args]
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def skill_command(executable: str, module: str) -> str:
    if os.name == "nt":
        return "& '" + executable.replace("'", "''") + f"' -m velikie_opisi_mcp.{module}"
    return command(executable, module)


def antigravity_hooks(path: Path, executable: str) -> bytes:
    content = read_json(path)
    usage = command(executable, "antigravity_usage", "pre-tool-use")
    queue = command(executable, "antigravity_queue", "hook")
    content.setdefault("velikie-opisi-usage", {})["PreToolUse"] = [{
        "matcher": r"^(call_mcp_tool|.*inventory_(recognition_(images|submit|exchange|empty)|benchmark_exchange))$",
        "hooks": [{"command": usage}],
    }]
    queue_hooks = content.setdefault("velikie-opisi-queue", {})
    queue_hooks["PreInvocation"] = [{"command": queue}]
    queue_hooks["Stop"] = [{"command": queue}]
    return json_bytes(content)


def codex_hooks(path: Path, executable: str) -> bytes:
    content = read_json(path)
    pre_tool = content.setdefault("hooks", {}).setdefault("PreToolUse", [])
    template = json.loads(asset("codex/hooks.json"))["hooks"]["PreToolUse"][0]
    template["hooks"][0]["command"] = command(executable, "codex_usage")
    for group in pre_tool:
        handlers = group["hooks"]
        for handler in handlers[:]:
            if any(marker in handler.get("command", "") for marker in ("codex_usage.py", "velikie_opisi_mcp.codex_usage")):
                handlers.remove(handler)
    pre_tool[:] = [group for group in pre_tool if group["hooks"]]
    pre_tool.append(template)
    return json_bytes(content)


def configuration(home: Path, executable: Path, clients: tuple[str, ...], url: str) -> dict[Path, bytes]:
    edits = {}
    python = str(executable)
    server = {"command": python, "args": ["-m", "velikie_opisi_mcp.server"], "env": {"VO_URL": url}}
    if "antigravity" in clients:
        profile = home / ".gemini" / "config"
        edits[profile / "mcp_config.json"] = json_server(profile / "mcp_config.json", server)
        edits[profile / "hooks.json"] = antigravity_hooks(profile / "hooks.json", python)
        config = profile / "config.json"
        settings = read_json(config)
        sidecar = settings.setdefault("sidecars", {}).setdefault(SIDECAR, {})
        if "enabled" not in sidecar:
            sidecar["enabled"] = True
            edits[config] = json_bytes(settings)
        edits[profile / "sidecars" / SIDECAR / "sidecar.json"] = json_bytes({
            "display_name": "Великие описи: завершение распознавания",
            "command": python,
            "args": ["-m", "velikie_opisi_mcp.ocr_notifications"],
        })
        for name, module, placeholder in (
            ("recognize-inventory", "antigravity_queue", "velikie-opisi-antigravity-queue"),
            ("vo_getlimits", "antigravity_usage", "velikie-opisi-antigravity-usage"),
        ):
            relative = f"{name}/SKILL.md"
            content = asset(relative).replace(f"\n{placeholder} ", f"\n{skill_command(python, module)} ")
            edits[profile / "skills" / relative] = content.encode("utf-8")
        edits.update(scan_skill_edits(profile / "skills" / SCAN_SKILL, asset))
    if "codex" in clients:
        profile = Path(os.environ.get("CODEX_HOME") or home / ".codex").expanduser()
        edits[profile / "config.toml"] = codex_server(profile / "config.toml", python, url)
        edits[profile / "hooks.json"] = codex_hooks(profile / "hooks.json", python)
        for name in ("recognize-inventory", "vo-getlimits"):
            relative = f"{name}/SKILL.md"
            legacy = profile / "skills" / relative
            destination = legacy if legacy.is_file() else home / ".agents" / "skills" / relative
            edits[destination] = asset(f"codex/{relative}").encode("utf-8")
        legacy_scan = profile / "skills" / SCAN_SKILL
        scan_dest = (
            legacy_scan if (legacy_scan / "SKILL.md").is_file()
            else home / ".agents" / "skills" / SCAN_SKILL
        )
        edits.update(scan_skill_edits(scan_dest, asset))
    if "claude" in clients:
        override = os.environ.get("CLAUDE_CONFIG_DIR")
        profile = Path(override).expanduser() if override else home / ".claude"
        config = (profile if override else home) / ".claude.json"
        edits[config] = json_server(config, {"type": "stdio", **server})
        relative = "recognize-inventory/SKILL.md"
        edits[profile / "skills" / relative] = asset(f"claude/{relative}").encode("utf-8")
        edits.update(scan_skill_edits(profile / "skills" / SCAN_SKILL, asset))
    return {path: data for path, data in edits.items() if data is not None and (
        not path.is_file() or path.read_bytes() != data
    )}


def replace_file(path: Path, data: bytes) -> None:
    if path.is_symlink():
        path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(data)
    try:
        if path.is_file():
            temporary.chmod(path.stat().st_mode & 0o777)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", action="append", choices=CLIENTS, help="Repeat to choose multiple clients. Default: all.")
    parser.add_argument("--url", default=DEFAULT_URL, help="Site URL for newly registered servers and the saved key.")
    key = parser.add_mutually_exclusive_group()
    key.add_argument("--set-key", action="store_true", help="Enter or replace the saved key.")
    key.add_argument("--no-key", action="store_true", help="Skip the key prompt.")
    parser.add_argument("--no-monitor", action="store_true", help="Skip OCR monitor setup and shortcuts.")
    cli = parser.add_mutually_exclusive_group()
    cli.add_argument("--no-agy", action="store_true", help="Skip Antigravity CLI setup.")
    cli.add_argument("--install-agy", action="store_true", help="Check/install CLI even for a custom App location.")
    cli.add_argument("--login-agy", action="store_true", help="Install if missing and sign in interactively.")
    parser.add_argument("--dry-run", action="store_true", help="List pending profile changes without writing files.")
    return parser.parse_args()


def main(args: argparse.Namespace | None = None, executable: Path | None = None) -> None:
    args = args or parse_args()
    try:
        url = site_url(args.url)
        home = Path.home()
        executable = executable or Path(sys.executable)
        clients = tuple(args.client or CLIENTS)
        edits = configuration(home, executable, clients, url)
        if "antigravity" in clients and not args.no_agy:
            agy_setup.configure(home, force=args.install_agy, dry_run=args.dry_run, login=args.login_agy)
        for path, data in edits.items():
            if not args.dry_run:
                replace_file(path, data)
            print(f"{'Would update' if args.dry_run else 'Updated'} {path}")
        if not args.dry_run and not args.no_key:
            try:
                prompt_for_key(url, replace=args.set_key)
            except CredentialStoreUnavailable as exc:
                if args.set_key:
                    sys.exit(str(exc))
                print(exc, file=sys.stderr)
        if not args.dry_run and not args.no_monitor:
            configure_monitor(home, executable,
                              lambda: package_asset("systemd/velikie-opisi-ocr-monitor.service"), replace_file)
    except (OSError, TypeError, ValueError) as exc:
        sys.exit(str(exc))
    if not edits:
        print("Profiles are up to date.")


if __name__ == "__main__":
    main()
