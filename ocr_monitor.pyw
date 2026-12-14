"""Double-click to open the local monitor from a source checkout, without a console window."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
from velikie_opisi_mcp.ocr_monitor import main

if __name__ == "__main__":
    main()
