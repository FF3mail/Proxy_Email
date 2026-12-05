"""Process-wide concurrency gate for messages larger than NFR-2 threshold (issue #210)."""

from __future__ import annotations

import logging
import os
import threading
from typing import Optional

logger = logging.getLogger(__name__)

_DEFAULT_THRESHOLD_BYTES = 20 * 1024 * 1024
_DEFAULT_MAX_CONCURRENT = 2


def _parse_int_setting(
    environ: dict,
    key: str,
    default: int,
    *,
    min_value: Optional[int] = None,
) -> int:
    raw = environ.get(key)
    if raw is None or str(raw).strip() == '':
        return default
    try:
        value = int(str(raw).strip(), 10)
    except (TypeError, ValueError):
        logger.warning(
            'Invalid %s=%r — using default %s', key, raw, default
        )
        return default
    if min_value is not None and value < min_value:
        logger.warning(
            'Invalid %s=%r (must be >= %s) — using default %s',
            key,
            raw,
            min_value,
            default,
        )
        return default
    return value


def parse_large_message_threshold_bytes(
    environ: Optional[dict] = None,
) -> int:
    env = environ if environ is not None else os.environ
    return _parse_int_setting(
        env, 'LARGE_MESSAGE_THRESHOLD_BYTES', _DEFAULT_THRESHOLD_BYTES
    )


def parse_large_message_max_concurrent(
    environ: Optional[dict] = None,
) -> int:
    env = environ if environ is not None else os.environ
    return _parse_int_setting(
        env,
        'LARGE_MESSAGE_MAX_CONCURRENT',
        _DEFAULT_MAX_CONCURRENT,
        min_value=1,
    )


def is_large_message(size_bytes: int, threshold_bytes: int) -> bool:
    """Large means strictly greater than threshold (exactly threshold is not large)."""
    return size_bytes > threshold_bytes


class LargeMessageGate:
    """Non-blocking admission for at most N concurrent large message processors."""

    def __init__(
        self,
        threshold_bytes: int,
        max_concurrent: int,
    ) -> None:
        self.threshold_bytes = int(threshold_bytes)
        self._semaphore = threading.BoundedSemaphore(int(max_concurrent))

    def is_large(self, size_bytes: int) -> bool:
        return is_large_message(size_bytes, self.threshold_bytes)

    def try_acquire(self) -> bool:
        return self._semaphore.acquire(blocking=False)

    def release(self) -> None:
        self._semaphore.release()


def build_large_message_gate(
    environ: Optional[dict] = None,
) -> LargeMessageGate:
    threshold = parse_large_message_threshold_bytes(environ)
    max_concurrent = parse_large_message_max_concurrent(environ)
    return LargeMessageGate(threshold, max_concurrent)
