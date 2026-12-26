from collections.abc import Callable
from dataclasses import dataclass, field
import threading
from typing import Generic, TypeVar


T = TypeVar("T")
R = TypeVar("R")


@dataclass(frozen=True)
class UploadSession:
    bucket: str
    client: object


@dataclass
class _Generation(Generic[T]):
    value: T
    # One reference while published, plus one per upload. Finishing never waits for STS.
    references: int = 1
    lock: threading.Lock = field(default_factory=threading.Lock)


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
    def __init__(self, loader: Callable[[], T], *, on_close: Callable[[T], None] | None = None):
        self.loader = loader
        self._on_close = on_close
        self._cleanup_failed = False
        self._lock = threading.Lock()
        self._current: _Generation[T] | None = None

    def _get_locked(self) -> _Generation[T]:
        if self._current is None:
            self._current = _Generation(self.loader())
        return self._current

    def get(self, rejected: T | None = None) -> T:
        if rejected is not None:
            self._retire(rejected)
        with self._lock:
            return self._get_locked().value

    def _release(self, generation: _Generation[T]) -> None:
        with generation.lock:
            generation.references -= 1
            if generation.references:
                return
        if self._on_close is not None:
            try:
                self._on_close(generation.value)
            except Exception:
                # Report cleanup separately so a completed upload is never replayed.
                self._cleanup_failed = True

    def _retire(self, rejected: T | None = None) -> None:
        with self._lock:
            generation = self._current
            if generation is None or (rejected is not None and generation.value is not rejected):
                return
            self._current = None
        self._release(generation)

    def close(self) -> None:
        self._retire()
        if self._cleanup_failed:
            raise RuntimeError("上传会话清理失败。")

    def run(self, operation: Callable[[T], R]) -> R:
        for attempt in range(2):
            with self._lock:
                generation = self._get_locked()
                with generation.lock:
                    generation.references += 1
            try:
                return operation(generation.value)
            except Exception as error:
                if not expired_credentials(error):
                    raise
                self._retire(generation.value)
                if attempt:
                    raise
            finally:
                self._release(generation)
        raise AssertionError("Unreachable retry state")
