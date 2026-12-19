#!/usr/bin/env python3
"""
REB-6 / issue #292: subject template matching and cached DB loader (DMN-8).
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from email import message_from_bytes
from email import policy as email_policy
from typing import Callable, List, Optional, Protocol, Sequence

from attachment_policy import _decode_rfc2047_text, sanitize_header_filename

logger = logging.getLogger(__name__)

DEFAULT_TEMPLATE_CACHE_TTL_SEC = 30.0

PASSTHROUGH_NO_MATCH = 'no_match'
PASSTHROUGH_DELIVERED = 'delivered'
PASSTHROUGH_RETRY = 'retry'
PASSTHROUGH_TEMPLATE_DB_ERROR = 'template_db_error'

INITIAL_SUBJECT_TEMPLATES: tuple[str, ...] = (
    'Re:',
    'RE:',
    'Re_',
    'Re :',
    'RE :',
)


def unfold_header_value(raw: str) -> str:
    """RFC 822/5322 header unfolding only — no trim or whitespace collapse."""
    text = raw or ''
    return re.sub(r'(?:\r\n|\r|\n)[ \t]+', '', text)


def decode_subject_for_template_match(raw_subject: str) -> str:
    """
    Subject for REB-6 template compare: RFC 2047 decode after unfold.
    Case and internal spaces are preserved; no NFC or strip.
    """
    unfolded = unfold_header_value(raw_subject)
    return _decode_rfc2047_text(unfolded)


def subject_starts_with_template(
    decoded_subject: str, templates: Sequence[str]
) -> Optional[str]:
    """Return the first matching template (exact prefix, case-sensitive)."""
    for template in templates:
        if decoded_subject.startswith(template):
            return template
    return None


def raw_subject_from_message_bytes(raw_bytes: bytes) -> str:
    msg = message_from_bytes(raw_bytes, policy=email_policy.default)
    return str(msg.get('Subject', '') or '')


def delivery_subject_from_raw(raw_subject: str) -> str:
    """Full logical subject with control characters removed (REB-6 delivery)."""
    decoded = decode_subject_for_template_match(raw_subject)
    return sanitize_header_filename(decoded)


class DatabaseConnectionProvider(Protocol):
    def get_connection(self):
        ...


def load_subject_templates_from_connection(conn) -> List[str]:
    cursor = conn.cursor()
    try:
        cursor.execute(
            'SELECT template FROM subject_templates ORDER BY template'
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()
    return [str(row[0]) for row in rows]


class SubjectTemplateLoadError(Exception):
    """Database read for subject_templates failed."""


@dataclass
class _CacheEntry:
    templates: tuple[str, ...]
    loaded_mono: float


class SubjectTemplateStore:
    """
    Cached subject_templates reader. TTL defaults to 30s (stricter than DMN-8 60s).
    """

    def __init__(
        self,
        db: DatabaseConnectionProvider,
        *,
        ttl_sec: float = DEFAULT_TEMPLATE_CACHE_TTL_SEC,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._db = db
        self._ttl_sec = ttl_sec
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: Optional[_CacheEntry] = None

    def get_templates(self) -> tuple[str, ...]:
        now = self._clock()
        with self._lock:
            if self._cache is not None:
                if now - self._cache.loaded_mono < self._ttl_sec:
                    return self._cache.templates
        templates = self._load_fresh()
        with self._lock:
            self._cache = _CacheEntry(
                templates=tuple(templates), loaded_mono=self._clock()
            )
            return self._cache.templates

    def invalidate(self) -> None:
        with self._lock:
            self._cache = None

    def _load_fresh(self) -> List[str]:
        try:
            conn = self._db.get_connection()
        except Exception as exc:
            logger.error(
                '[SUBJECT_TEMPLATES] database connection failed: %s', exc
            )
            raise SubjectTemplateLoadError(str(exc)) from exc
        try:
            return load_subject_templates_from_connection(conn)
        except Exception as exc:
            logger.error('[SUBJECT_TEMPLATES] query failed: %s', exc)
            raise SubjectTemplateLoadError(str(exc)) from exc
        finally:
            try:
                conn.close()
            except Exception:
                pass


class SubjectTemplateSource(Protocol):
    def get_templates(self) -> tuple[str, ...]:
        ...


def match_subject_template(
    raw_bytes: bytes, template_source: SubjectTemplateSource
) -> Optional[str]:
    """
    Return matched template string or None.
    Raises SubjectTemplateLoadError when templates cannot be read.
    """
    templates = template_source.get_templates()
    if not templates:
        return None
    raw_subject = raw_subject_from_message_bytes(raw_bytes)
    decoded = decode_subject_for_template_match(raw_subject)
    return subject_starts_with_template(decoded, templates)
