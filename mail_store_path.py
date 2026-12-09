#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mail store path resolution for mail-proxy-daemon (issue #256)."""

from __future__ import annotations

import argparse
import configparser
import os
import re
import stat
import sys
from typing import Optional, Tuple

DEFAULT_MAIL_STORE_PATH = '/var/vmail/vmail1'
MAIL_STORE_CONF_FILE = '/etc/mail-proxy/mail-store.conf'

_UNIT_PATH_RE = re.compile(r'^/[A-Za-z0-9._@+:,/-]+$')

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
    """Validate and normalize an absolute mail store path (daemon / general config)."""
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
    """Strict validation for paths embedded in systemd ReadWritePaths."""
    if path is None:
        raise ValueError('mail store path for systemd unit must not be empty')
    if not path:
        raise ValueError('mail store path for systemd unit must not be empty')
    if not path.isascii():
        raise ValueError(
            'mail store path for systemd unit must not contain non-ASCII characters'
        )
    for index, ch in enumerate(path):
        code = ord(ch)
        if code < 32 or code == 127:
            raise ValueError(
                'mail store path for systemd unit must not contain control characters'
            )
    if any(ch.isspace() for ch in path):
        if ' ' in path:
            raise ValueError(
                'mail store path for systemd unit must not contain space characters'
            )
        if '\t' in path:
            raise ValueError(
                'mail store path for systemd unit must not contain tab characters'
            )
        if '\n' in path:
            raise ValueError(
                'mail store path for systemd unit must not contain newline characters'
            )
        raise ValueError(
            'mail store path for systemd unit must not contain whitespace characters'
        )
    if '|' in path:
        raise ValueError(
            'mail store path for systemd unit must not contain pipe character (|)'
        )
    if '&' in path:
        raise ValueError(
            'mail store path for systemd unit must not contain ampersand (&)'
        )
    if '\\' in path:
        raise ValueError(
            'mail store path for systemd unit must not contain backslash (\\)'
        )
    if '%' in path:
        raise ValueError(
            'mail store path for systemd unit must not contain percent (%)'
        )
    if '$' in path:
        raise ValueError(
            'mail store path for systemd unit must not contain dollar sign ($)'
        )
    if '"' in path or "'" in path:
        raise ValueError(
            'mail store path for systemd unit must not contain quote characters'
        )
    if '`' in path:
        raise ValueError(
            'mail store path for systemd unit must not contain backtick characters'
        )
    if not path.startswith('/'):
        raise ValueError('mail store path for systemd unit must be absolute')
    if path == '/':
        raise ValueError('mail store path for systemd unit must not be /')
    if path.endswith('/'):
        raise ValueError(
            'mail store path for systemd unit must not have a trailing slash'
        )
    if '//' in path:
        raise ValueError(
            'mail store path for systemd unit must not contain //'
        )
    if (
        path.startswith('/..')
        or '/../' in path
        or path.endswith('/..')
        or '/./' in path
        or path.endswith('/.')
    ):
        raise ValueError(
            'mail store path for systemd unit must not contain .. segments'
        )
    normalized = os.path.normpath(path)
    if normalized != path:
        raise ValueError(
            'mail store path for systemd unit must be normalized '
            '(os.path.normpath must equal the path)'
        )
    if not _UNIT_PATH_RE.match(path):
        raise ValueError(
            'mail store path for systemd unit contains disallowed characters '
            '(allowed: A-Za-z0-9._@+:,/- after leading slash)'
        )
    return path


def _read_raw_mail_store_path(conf_file: str) -> Optional[str]:
    """Return stripped value, or None if file missing or no usable key/value."""
    if not os.path.isfile(conf_file):
        return None
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(conf_file, encoding='utf-8')
    if 'mail' not in cfg or not cfg.has_option('mail', 'mail_store_path'):
        return None
    raw = _strip_path_value(cfg.get('mail', 'mail_store_path', fallback=''))
    if not raw:
        return None
    return raw.rstrip('/')


def _read_mail_store_path_from_config(conf_file: str) -> Optional[str]:
    if not os.path.isfile(conf_file):
        return None
    cfg = configparser.ConfigParser(interpolation=None)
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


def read_effective_mail_store_path(conf_file: str, legacy_default: str) -> str:
    raw = _read_raw_mail_store_path(conf_file)
    if raw is None:
        return legacy_default.rstrip('/')
    return raw


def _atomic_write_mail_store_conf(conf_file: str, path: str) -> None:
    validate_mail_store_path_for_unit(path)
    cfg = configparser.ConfigParser(interpolation=None)
    cfg['mail'] = {'mail_store_path': path}
    directory = os.path.dirname(conf_file)
    if directory:
        os.makedirs(directory, exist_ok=True)
    prev: Optional[os.stat_result] = None
    if os.path.isfile(conf_file):
        prev = os.stat(conf_file)
    tmp = conf_file + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        cfg.write(fh)
    if prev is not None:
        os.chmod(tmp, stat.S_IMODE(prev.st_mode))
        if hasattr(os, 'chown') and os.geteuid() == 0:
            os.chown(tmp, prev.st_uid, prev.st_gid)
    else:
        os.chmod(tmp, 0o644)
        if hasattr(os, 'chown') and os.geteuid() == 0:
            os.chown(tmp, 0, 0)
    os.replace(tmp, conf_file)


def provision_mail_store_config(conf_file: str, detected_path: str) -> str:
    """
    Apply installer mail-store.conf rules.

    Returns action token: written | kept | unchanged | provisioned.
  Raises SystemExit(2) when existing value is invalid (message on stderr).
    """
    detected = detected_path.rstrip('/')
    validate_mail_store_path_for_unit(detected)
    raw = _read_raw_mail_store_path(conf_file)
    if raw is None:
        existed = os.path.isfile(conf_file)
        _atomic_write_mail_store_conf(conf_file, detected)
        return 'written' if not existed else 'provisioned'
    try:
        validate_mail_store_path_for_unit(raw)
    except ValueError as exc:
        print(
            f'[ERROR] mail-store.conf has invalid mail_store_path={raw!r}: {exc}',
            file=sys.stderr,
        )
        raise SystemExit(2) from exc
    if raw == detected:
        return 'unchanged'
    print(
        f'[WARN] mail-store.conf keeps existing mail_store_path={raw} '
        f'(newly detected: {detected})',
        file=sys.stderr,
    )
    return 'kept'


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


def _cli_check_unit(path: str) -> int:
    try:
        validate_mail_store_path_for_unit(path)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


def _cli_read_raw(conf_file: str) -> int:
    try:
        raw = _read_raw_mail_store_path(conf_file)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if raw is None:
        return 3
    print(raw)
    return 0


def _cli_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog='mail_store_path.py')
    sub = parser.add_subparsers(dest='command', required=True)

    check = sub.add_parser('check-unit', help='Validate path for systemd unit')
    check.add_argument('path')

    read_eff = sub.add_parser('read-effective')
    read_eff.add_argument('--conf', required=True)
    read_eff.add_argument('--legacy', required=True)

    prov = sub.add_parser('provision')
    prov.add_argument('--conf', required=True)
    prov.add_argument('--detected', required=True)

    read_raw = sub.add_parser(
        'read-raw',
        help='Print mail_store_path from conf, exit 3 if missing or empty',
    )
    read_raw.add_argument('--conf', required=True)

    args = parser.parse_args(argv)
    if args.command == 'check-unit':
        return _cli_check_unit(args.path)
    if args.command == 'read-raw':
        return _cli_read_raw(args.conf)
    if args.command == 'read-effective':
        print(read_effective_mail_store_path(args.conf, args.legacy))
        return 0
    if args.command == 'provision':
        try:
            action = provision_mail_store_config(args.conf, args.detected)
        except SystemExit as exc:
            return int(exc.code) if exc.code is not None else 2
        print(action)
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(_cli_main(sys.argv[1:]))
