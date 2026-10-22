"""Use the same module search path as the scripts/worker.py entrypoint."""
from pathlib import Path
import sys

SCRIPTS_DIR = str(Path(__file__).resolve().parents[1])
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)
