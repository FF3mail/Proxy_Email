#!/usr/bin/env python3
"""Issue #220 / DEV-64 — monitor and dashboard log parser (OPS-4, ACC-107)."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

_TESTS_DIR = Path(__file__).parent
PHP_TEST = _TESTS_DIR / 'test_issue_220_log_parser_monitor.php'


class TestPhpLogParserMonitor(unittest.TestCase):
    def test_php_suite(self) -> None:
        php = shutil.which('php')
        if php is None:
            self.skipTest('php CLI not available')
        if not PHP_TEST.is_file():
            self.fail(f'missing {PHP_TEST}')
        proc = subprocess.run(
            [php, str(PHP_TEST)],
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