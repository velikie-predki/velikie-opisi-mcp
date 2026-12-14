"""Double-click to control the local monitor without a console window."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
from velikie_opisi_mcp.ocr_monitor import app

if __name__ == "__main__":
    app()
