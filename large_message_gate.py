"""Process-wide concurrency gate for messages larger than NFR-2 threshold (issue #210)."""

from __future__ import annotations

import logging
import os
import re
import threading
from typing import List, Optional

logger = logging.getLogger(__name__)

_DEFAULT_THRESHOLD_BYTES = 20 * 1024 * 1024
_DEFAULT_MAX_CONCURRENT = 2
MIN_LARGE_MESSAGE_THRESHOLD_BYTES = 1048576

_PENDING_CONFIGURATION_WARNINGS: List[str] = []
_CONTROL_CHARS_RE = re.compile(r'[\x00-\x1f\x7f]')


def _sanitize_env_value_display(raw: object) -> str:
    text = '' if raw is None else str(raw)
    text = _CONTROL_CHARS_RE.sub('', text)
    if len(text) > 64:
        text = text[:64] + '…'
    return text


def pending_configuration_warnings() -> list[str]:
    """Return a copy of warnings not yet emitted via emit_pending_configuration_warnings."""
    return list(_PENDING_CONFIGURATION_WARNINGS)


def clear_pending_configuration_warnings() -> None:
    _PENDING_CONFIGURATION_WARNINGS.clear()


def emit_pending_configuration_warnings(
    target_logger: Optional[logging.Logger] = None,
) -> None:
    """Replay configuration warnings after daemon file logging is configured."""
    if not _PENDING_CONFIGURATION_WARNINGS:
        return
    log = target_logger if target_logger is not None else logger
    while _PENDING_CONFIGURATION_WARNINGS:
        log.warning(_PENDING_CONFIGURATION_WARNINGS.pop(0))


def _record_configuration_warning(message: str) -> None:
    _PENDING_CONFIGURATION_WARNINGS.append(message)
    logger.warning(message)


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
        display = _sanitize_env_value_display(raw)
        _record_configuration_warning(
            f'Invalid {key}={display!r} — using default {default}'
        )
        return default
    if min_value is not None and value < min_value:
        display = _sanitize_env_value_display(raw)
        _record_configuration_warning(
            f'Invalid {key}={display!r} (must be >= {min_value}) — using default {default}'
        )
        return default
    return value


def parse_large_message_threshold_bytes(
    environ: Optional[dict] = None,
) -> int:
    env = environ if environ is not None else os.environ
    return _parse_int_setting(
        env,
        'LARGE_MESSAGE_THRESHOLD_BYTES',
        _DEFAULT_THRESHOLD_BYTES,
        min_value=MIN_LARGE_MESSAGE_THRESHOLD_BYTES,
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