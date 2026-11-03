"""
studio/jev.py - Module entry point for studio.jev CLI.
"""

import sys
from pathlib import Path

# Forward execution to tools/jev.py
TOOLS_JEV = Path(__file__).resolve().parent.parent / "tools" / "jev.py"

if __name__ == "__main__":
    import runpy
    runpy.run_path(str(TOOLS_JEV), run_name="__main__")
