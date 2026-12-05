#!/usr/bin/env python3
"""Issue #218 / DEV-58 — UTC log timestamps with +00:00 offset."""

from __future__ import annotations

import importlib.util
import logging
import os
import subprocess
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock  # pragma: allowlist secret

_TESTS_DIR = Path(__file__).parent
DAEMON_PY = _TESTS_DIR / '..' / 'mail-proxy-daemon.py'
PHP_TEST = _TESTS_DIR / 'test_issue_218_log_utc_timestamps.php'


def _import_fresh_daemon_module():
    name = f'_issue218_daemon_{os.getpid()}_{id(object())}'
    spec = importlib.util.spec_from_file_location(name, str(DAEMON_PY.resolve()))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class TestDaemonUtcLogFormatter(unittest.TestCase):
    def test_iso_utc_offset_shape_independent_of_tz(self) -> None:
        mod = _import_fresh_daemon_module()
        fmt = mod._UtcOffsetLogFormatter(
            '%(asctime)s [%(levelname)s] (%(threadName)s) %(message)s',
        )
        fixed = datetime(2026, 6, 15, 14, 21, 55, tzinfo=timezone.utc)
        record = logging.LogRecord(
            name='mail-proxy',
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg='hello',
            args=(),
            exc_info=None,
        )
        record.created = fixed.timestamp()

        prior_tz = os.environ.get('TZ')
        try:
            os.environ['TZ'] = 'Europe/Moscow'
            if hasattr(time, 'tzset'):
                time.tzset()
            line_moscow = fmt.format(record)
        finally:
            if prior_tz is None:
                os.environ.pop('TZ', None)
            else:
                os.environ['TZ'] = prior_tz
            if hasattr(time, 'tzset'):
                time.tzset()

        os.environ['TZ'] = 'UTC'
        if hasattr(time, 'tzset'):
            time.tzset()
        line_utc = fmt.format(record)

        pattern = (
            r'^2026-06-15T14:21:55\+00:00 \[INFO\] \([^)]+\) hello$'
        )
        self.assertRegex(line_utc, pattern)
        self.assertEqual(line_moscow, line_utc)

    def test_setup_logging_uses_rotating_handler(self) -> None:
        mod = _import_fresh_daemon_module()
        rotating_mock = mock.Mock()
        stream_mock = mock.Mock()
        with mock.patch('os.makedirs'):
            with mock.patch(
                'logging.handlers.RotatingFileHandler', rotating_mock
            ):
                with mock.patch('logging.StreamHandler', stream_mock):
                    mod.setup_logging()
        rotating_mock.assert_called_once()


class TestPhpLogUtc(unittest.TestCase):
    def test_php_suite(self) -> None:
        php_test = PHP_TEST.resolve()
        if not php_test.is_file():
            self.fail(f'missing {php_test}')
        proc = subprocess.run(
            ['php', str(php_test)],
            cwd=str(_TESTS_DIR.parent),
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=proc.stdout + proc.stderr,
        )


if __name__ == '__main__':
    unittest.main()