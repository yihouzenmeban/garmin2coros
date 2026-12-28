import base64
import hashlib
import os


GARTH_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class GarthOAuthConsumerError(RuntimeError):
    def __init__(self, detail: str):
        super().__init__(
            f"Garmin OAuth 参数下载失败：{detail}；"
            "请检查 thegarth.s3.amazonaws.com 的 HTTPS 连通性，"
            "以及 config.local.json 的 HTTPS_PROXY/NO_PROXY 设置。"
        )


class GarthTokenStoreError(Exception):
    """Raised when the encrypted GARTH_TOKEN cannot be processed."""


def resolve_domain(auth_domain: str) -> str:
    if auth_domain and str(auth_domain).upper() == "CN":
        return "garmin.cn"
    return "garmin.com"


def load_garth():
    os.environ["GARTH_TELEMETRY_ENABLED"] = "false"
    os.environ["GARTH_TELEMETRY_SEND_TO_LOGFIRE"] = "false"
    import garth

    garth.configure(telemetry_enabled=False, telemetry_send_to_logfire=False, timeout=30, retries=2)
    return garth


def configure_domain(garth_module, auth_domain: str) -> str:
    domain = resolve_domain(auth_domain)
    garth_module.configure(domain=domain)
    return domain


def apply_browser_user_agent(garth_module) -> None:
    garth_module.client.sess.headers["User-Agent"] = GARTH_BROWSER_USER_AGENT


def remove_garth_user_agent(garth_module) -> None:
    garth_module.client.sess.headers.pop("User-Agent", None)


def _build_fernet(token_salt: str):
    from cryptography.fernet import Fernet

    if not token_salt:
        raise GarthTokenStoreError("GARMIN_TOKEN_SALT is required.")
    key = hashlib.sha256(token_salt.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def has_encrypted_token(token_path: str) -> bool:
    return os.path.exists(token_path)


def read_encrypted_token(token_path: str, token_salt: str) -> str:
    from cryptography.fernet import InvalidToken

    try:
        with open(token_path, "rb") as file:
            encrypted_token = file.read()
        token = _build_fernet(token_salt).decrypt(encrypted_token)
        return token.decode("utf-8")
    except FileNotFoundError as exc:
        raise GarthTokenStoreError(
            f"Encrypted GARTH_TOKEN file is missing: {token_path}"
        ) from exc
    except InvalidToken as exc:
        raise GarthTokenStoreError(
            "Unable to decrypt GARTH_TOKEN with GARMIN_TOKEN_SALT."
        ) from exc


def write_encrypted_token(token_path: str, token_salt: str, garth_token: str) -> None:
    os.makedirs(os.path.dirname(token_path), exist_ok=True)
    encrypted_token = _build_fernet(token_salt).encrypt(garth_token.encode("utf-8"))
    with open(token_path, "wb") as file:
        file.write(encrypted_token)
