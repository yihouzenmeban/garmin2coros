"""Compatibility CLI for the shared sync service."""
from pathlib import Path
import sys
import time

MODULE_STARTED = time.monotonic()
SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.append(str(SCRIPTS_DIR))

from config import dispatch_cli

if __name__ == "__main__":
    dispatch_cli(sync=True)

from garmin.garmin_db import GarminDB
from coros.coros_client import CorosClient
from oss.factory import create_storage_client


def main() -> int:
    from sync.service import main as sync_main
    return sync_main(time.monotonic() - MODULE_STARTED)


if __name__ == "__main__":
    raise SystemExit(main())
