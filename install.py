"""Install the MCP and its integrations in the selected user profiles."""

import os
import subprocess
import sys
import venv
from pathlib import Path


def main() -> None:
    if sys.version_info < (3, 11):
        sys.exit("Python 3.11 or newer is required.")
    source = Path(__file__).resolve().parent
    sys.path.insert(0, str(source / "src"))
    from velikie_opisi_mcp.setup import main as configure, parse_args

    args = parse_args()
    environment = Path.home() / ".velikie-opisi-mcp" / "venv"
    executable = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if args.dry_run:
        configure(args, executable)
        return
    if not executable.is_file():
        venv.create(environment, with_pip=True)
    subprocess.run([str(executable), "-m", "pip", "install", str(source)], check=True)
    subprocess.run([str(executable), "-m", "velikie_opisi_mcp.setup", *sys.argv[1:]], check=True)


if __name__ == "__main__":
    main()
