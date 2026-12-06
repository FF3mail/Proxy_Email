#!/usr/bin/env python3
"""Issue #240 — web_admin.log hardening (SEC-9, SEC-14)."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

_TESTS_DIR = Path(__file__).parent
PHP_TEST = _TESTS_DIR / 'test_issue_240_web_admin_log_hardening.php'


class TestPhpWebAdminLogHardening(unittest.TestCase):
    def test_php_suite(self) -> None:
        if shutil.which('php') is None:
            self.skipTest('php not available')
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