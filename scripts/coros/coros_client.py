import hashlib
import json

from scripts.utils.common import build_http_client


REGION_CONFIG = {
    1: {
        "hostname": "https://training.coros.com",
        "teamapi": "https://teamapi.coros.com",
        "TOKEN": "CPL-coros-token",
        "CREGION": "CPL-coros-region",
        "bucket": "coros-s3",
        "service": "aws",
    },
    2: {
        "hostname": "https://trainingcn.coros.com",
        "teamapi": "https://teamcnapi.coros.com",
        "TOKEN": "CPL-coros-token",
        "CREGION": "CPL-coros-region",
        "bucket": "coros-oss",
        "service": "aliyun",
    },
    3: {
        "hostname": "https://trainingeu.coros.com",
        "teamapi": "https://teameuapi.coros.com",
        "TOKEN": "CPL-coros-token",
        "CREGION": "CPL-coros-region",
        "bucket": "eu-coros",
        "service": "aws",
    },
    101: {
        "hostname": "https://trainingtest.coros.com",
        "teamapi": "https://teamapitest.coros.com",
        "TOKEN": "CPL-test-coros-token",
        "CREGION": "CPL-test-coros-region",
        "bucket": "test-coros",
        "service": "aws",
    },
    102: {
        "hostname": "https://trainingcntest.coros.com",
        "teamapi": "https://teamcnapitest.coros.com",
        "TOKEN": "CPL-test-coros-token",
        "CREGION": "CPL-test-coros-region",
        "bucket": "coros-test-bj",
        "service": "aliyun",
    },
    103: {
        "hostname": "https://trainingeutest.coros.com",
        "teamapi": "https://teameuapitest.coros.com",
        "TOKEN": "CPL-test-coros-token",
        "CREGION": "CPL-test-coros-region",
        "bucket": "test-eu-coros",
        "service": "aws",
    },
}


class CorosLoginError(Exception):
    pass


class CorosActivityUploadError(Exception):
    pass


class CorosClient:
    def __init__(self, email, password) -> None:
        self.email = email
        self.password = password
        self.req = build_http_client()
        self.accessToken = None
        self.userId = None
        self.regionId = None
        self.teamapi = None

    def close(self) -> None:
        self.req.clear()

    def login(self):
        login_url = "https://teamcnapi.coros.com/account/login"
        login_data = {
            "account": self.email,
            "pwd": hashlib.md5(self.password.encode()).hexdigest(),
            "accountType": 2,
        }
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json;charset=UTF-8",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/92.0.4515.39 Safari/537.36",
            "referer": "https://teamcnapi.coros.com/",
            "origin": "https://teamcnapi.coros.com/",
        }
        response = self.req.request("POST", login_url, body=json.dumps(login_data), headers=headers)
        if response.status != 200:
            raise CorosLoginError(f"COROS login failed: HTTP {response.status}.")
        login_response = json.loads(response.data)
        if login_response["result"] != "0000":
            raise CorosLoginError("COROS login rejected.")
        data = login_response["data"]
        self.accessToken = data["accessToken"]
        self.userId = data["userId"]
        self.regionId = data["regionId"]
        self.teamapi = REGION_CONFIG[self.regionId]["teamapi"]

    def uploadActivity(self, oss_object, md5, fileName, size, *, bucket: str | None = None):
        if self.accessToken is None:
            self.login()
        upload_url = f"{self.teamapi}/activity/fit/import"
        headers = {
            "Accept": "application/json, text/plain, */*",
            "accesstoken": self.accessToken,
        }
        try:
            region = REGION_CONFIG[self.regionId]
            data = {
                "source": 1, "timezone": 32,
                "bucket": f"{bucket or region['bucket']}",
                "md5": f"{md5}", "size": size,
                "object": f"{oss_object}",
                "serviceName": f"{region['service']}",
                "oriFileName": f"{fileName}",
            }
            response = self.req.request(
                method="POST", url=upload_url,
                fields={"jsonParameter": json.dumps(data)}, headers=headers,
            )
            if not 200 <= response.status < 300:
                raise CorosActivityUploadError(
                    f"COROS activity import failed: HTTP {response.status}."
                )
            upload_response = json.loads(response.data)
            if not isinstance(upload_response, dict):
                raise CorosActivityUploadError("Invalid COROS activity import response.")
            result = upload_response.get("result")
            response_data = upload_response.get("data")
            status = response_data.get("status") if isinstance(response_data, dict) else None
            if result != "0000" or status != 2:
                raise CorosActivityUploadError(
                    f"COROS activity import rejected: result={result}, status={status}."
                )
            return True
        except CorosActivityUploadError:
            raise
        except Exception as err:
            raise CorosActivityUploadError(
                f"COROS activity import failed ({type(err).__name__})."
            ) from err
