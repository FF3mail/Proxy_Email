#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mail store path resolution for mail-proxy-daemon (issue #256)."""

from __future__ import annotations

import configparser
import os
from pathlib import Path
from typing import Optional, Tuple

DEFAULT_MAIL_STORE_PATH = '/var/vmail/vmail1'
MAIL_STORE_CONF_FILE = '/etc/mail-proxy/mail-store.conf'

_FALLBACK_WARNING = (
    '[mail-store.conf] Файл %s отсутствует или не содержит mail_store_path; '
    'используется путь по умолчанию %s'
)


def _strip_path_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        value = value[1:-1]
    return value.strip()


def normalize_mail_store_path(path: str) -> str:
    """Validate and normalize an absolute mail store path."""
    if path is None:
        raise ValueError('mail store path must not be None')
    if '\0' in path or '\n' in path or '\r' in path:
        raise ValueError('mail store path must not contain NUL or newlines')
    if not path.startswith('/'):
        raise ValueError('mail store path must be absolute')
    if ' ' in path or '\t' in path:
        raise ValueError('mail store path must not contain whitespace')
    normalized = os.path.normpath(path.rstrip('/'))
    if normalized == '/':
        raise ValueError('mail store path must not be the top-level / directory')
    return normalized


def validate_mail_store_path_for_unit(path: str) -> str:
    """Stricter check for paths embedded in systemd unit files."""
    normalized = normalize_mail_store_path(path)
    if any(ch in normalized for ch in (' ', '\n', '\r', '\t', '\0')):
        raise ValueError('mail store path rejected for systemd unit')
    return normalized


def _read_mail_store_path_from_config(conf_file: str) -> Optional[str]:
    if not os.path.isfile(conf_file):
        return None
    cfg = configparser.ConfigParser()
    try:
        cfg.read(conf_file, encoding='utf-8')
    except configparser.Error as exc:
        raise ValueError(
            f"[mail-store.conf] Не удалось прочитать {conf_file}: {exc}"
        ) from exc
    if 'mail' not in cfg:
        return None
    if not cfg.has_option('mail', 'mail_store_path'):
        return None
    raw = cfg.get('mail', 'mail_store_path', fallback='')
    return _strip_path_value(raw)


def load_mail_store_path(
    conf_file: str = MAIL_STORE_CONF_FILE,
    *,
    logger=None,
) -> Tuple[str, bool]:
    """Return (path, used_fallback). Raises ValueError on invalid config."""
    raw: Optional[str]
    try:
        raw = _read_mail_store_path_from_config(conf_file)
    except ValueError:
        raise
    if raw is None or raw == '':
        if logger is not None:
            logger.warning(
                _FALLBACK_WARNING,
                conf_file,
                DEFAULT_MAIL_STORE_PATH,
            )
        return DEFAULT_MAIL_STORE_PATH, True
    try:
        path = normalize_mail_store_path(raw)
    except ValueError as exc:
        raise ValueError(
            f"[mail-store.conf] Недопустимое значение mail_store_path в {conf_file}: {exc}"
        ) from exc
    return path, False


def resolve_maildir_base(
    conf_file: str = MAIL_STORE_CONF_FILE,
    *,
    logger=None,
) -> str:
    path, _used_fallback = load_mail_store_path(conf_file, logger=logger)
    return path