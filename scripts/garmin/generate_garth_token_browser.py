#!/usr/bin/env python3
"""Compatibility command; implementation lives in garmin/cn."""
from pathlib import Path
import sys

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.append(str(SCRIPTS_DIR))
from config import dispatch_cli

if __name__ == "__main__":
    dispatch_cli(refresh_token="browser")

from garmin.cn.generate_garth_token_browser import main

if __name__ == "__main__":
    raise SystemExit(main())
