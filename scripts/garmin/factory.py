from collections.abc import Mapping

from . import garmin_client


def create_garmin_client(config: Mapping[str, str | int]) -> garmin_client.GarminClient:
    backend = config.get("GARMIN_BACKEND") or "garth"
    if backend == "personal_api":
        if config.get("GARMIN_AUTH_DOMAIN") != "COM":
            raise ValueError("personal_api 当前仅支持 COM 国际区。")
        from .com.personal_api import PersonalApiBackend

        return garmin_client.GarminClient(
            newest_num=config.get("GARMIN_NEWEST_NUM", 0),
            backend=PersonalApiBackend(str(config.get("GARMIN_PERSONAL_API_KEY", ""))),
        )
    if backend == "garth":
        return garmin_client.GarminClient(
            config["GARMIN_EMAIL"], config["GARMIN_PASSWORD"],
            config["GARMIN_AUTH_DOMAIN"], config.get("GARMIN_NEWEST_NUM", 0),
            token_salt=config["GARMIN_TOKEN_SALT"],
        )
    raise ValueError("不支持的 Garmin backend。")
