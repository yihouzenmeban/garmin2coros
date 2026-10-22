"""Read-only Garmin authentication check for either backend."""
from pathlib import Path
import sys

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.append(str(SCRIPTS_DIR))

from config import dispatch_cli, load_sync_config

if __name__ == "__main__":
    dispatch_cli(check_auth=True)

from garmin.backend import GarminApiError
from garmin.factory import create_garmin_client
from utils.sync_errors import GARMIN_AUTH_EXIT_CODE, is_garmin_auth_error, network_error_detail


DEFAULTS = {
    "GARMIN_BACKEND": "garth", "GARMIN_AUTH_DOMAIN": "",
    "GARMIN_EMAIL": "", "GARMIN_PASSWORD": "", "GARMIN_TOKEN_SALT": "",
    "GARMIN_PERSONAL_API_KEY": "",
}


def main() -> int:
    client = None
    try:
        client = create_garmin_client(load_sync_config(DEFAULTS))
        client.ensure_login()
        activities = client.getActivities(0, 1)
        print("Garmin 认证与运动读取检查通过。", flush=True)
        if activities:
            print(f"最近运动 ID：{activities[0]['activityId']}；请在 Garmin Connect 中核对账号。", flush=True)
        else:
            print("当前账号没有运动记录，无法通过运动 ID 核对账号。", flush=True)
        return 0
    except Exception as error:
        detail = str(error) if isinstance(error, GarminApiError) else network_error_detail(error)
        print(f"Garmin 认证检查失败：{detail}", file=sys.stderr, flush=True)
        return GARMIN_AUTH_EXIT_CODE if is_garmin_auth_error(error) else 1
    finally:
        if client is not None:
            client.close_downloads()


if __name__ == "__main__":
    raise SystemExit(main())
