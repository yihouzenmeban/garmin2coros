from collections.abc import Callable
from dataclasses import dataclass
import threading
from typing import Generic, TypeVar


T = TypeVar("T")
R = TypeVar("R")


@dataclass(frozen=True)
class UploadSession:
    bucket: str
    client: object


def expired_credentials(error: Exception) -> bool:
    pending = [error]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        code = getattr(current, "code", None)
        response = getattr(current, "response", None)
        if isinstance(response, dict) and isinstance(response.get("Error"), dict):
            code = response["Error"].get("Code", code)
        if isinstance(code, str) and code in {"SecurityTokenExpired", "ExpiredToken", "ExpiredTokenException"}:
            return True
        pending.extend(value for value in (current.__cause__, current.__context__)
                       if isinstance(value, BaseException))
    return False


class CredentialManager(Generic[T]):
    """Publish one credential generation and share refreshes between workers."""
    def __init__(self, loader: Callable[[], T]):
        self.loader = loader
        self._lock = threading.Lock()
        self._value: T | None = None

    def get(self, rejected: T | None = None) -> T:
        with self._lock:
            if self._value is rejected:
                # A failed refresh must not publish the rejected session again.
                self._value = None
            if self._value is None:
                self._value = self.loader()
            return self._value

    def run(self, operation: Callable[[T], R]) -> R:
        value = self.get()
        try:
            return operation(value)
        except Exception as error:
            if not expired_credentials(error):
                raise
        refreshed = self.get(rejected=value)
        try:
            return operation(refreshed)
        except Exception as error:
            if expired_credentials(error):
                with self._lock:
                    if self._value is refreshed:
                        self._value = None
            raise
