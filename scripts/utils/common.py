"""Shared standard-library helpers; third-party HTTP libraries are imported lazily."""
from collections.abc import Mapping
import io
import os
from pathlib import Path
import tempfile
import zipfile
import zlib


def get_proxy_url(env: Mapping[str, str] | None = None) -> str | None:
    source = os.environ if env is None else env
    return (
        source.get("HTTPS_PROXY")
        or source.get("https_proxy")
        or source.get("HTTP_PROXY")
        or source.get("http_proxy")
    )


def build_http_client():
    import certifi
    import urllib3

    proxy_url = get_proxy_url()
    manager_kwargs = {
        "maxsize": 8,
        "cert_reqs": "CERT_REQUIRED",
        "ca_certs": certifi.where(),
        "timeout": urllib3.Timeout(connect=10, read=30),
        "retries": urllib3.Retry(
            total=2, connect=2, read=2, status=2,
            allowed_methods=frozenset({"GET", "HEAD"}),
            status_forcelist=(429, 500, 502, 503, 504),
            backoff_factor=0.5, respect_retry_after_header=False,
        ),
    }
    if proxy_url:
        return urllib3.ProxyManager(proxy_url, **manager_kwargs)
    return urllib3.PoolManager(**manager_kwargs)


def atomic_write(
    path: Path, data: bytes | str, *, prefix: str = ".tmp-", fsync: bool = False,
) -> None:
    descriptor, name = tempfile.mkstemp(prefix=prefix, dir=path.parent)
    temporary = Path(name)
    mode = "wb" if isinstance(data, bytes) else "w"
    kwargs = {} if isinstance(data, bytes) else {"encoding": "utf-8"}
    try:
        with os.fdopen(descriptor, mode, **kwargs) as output:
            output.write(data)
            if fsync:
                output.flush()
                os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_private_file(path: Path, content: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write(content)


def valid_zip_archive(source: bytes | bytearray | memoryview | Path) -> bool:
    target: io.BytesIO | Path = (
        io.BytesIO(source) if isinstance(source, (bytes, bytearray, memoryview)) else source
    )
    try:
        with zipfile.ZipFile(target) as archive:
            return bool(archive.namelist()) and archive.testzip() is None
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, ValueError, zlib.error):
        return False
