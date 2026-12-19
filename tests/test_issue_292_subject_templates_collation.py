#!/usr/bin/env python3
"""Issue #292 audit blocker 1 — case-sensitive subject_templates.template key."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SEED_VALUES = ('Re:', 'RE:', 'Re_', 'Re :', 'RE :')


def _subject_templates_ddl_slice(text: str) -> str:
    match = re.search(
        r'CREATE TABLE IF NOT EXISTS subject_templates\s*\((.*?)\)\s*ENGINE',
        text,
        re.S | re.I,
    )
    if not match:
        raise AssertionError('subject_templates CREATE TABLE not found')
    return match.group(1)


class Issue292SubjectTemplatesSqlStaticTest(unittest.TestCase):
    def test_schema_sql_binary_collation_and_five_seeds(self) -> None:
        path = ROOT / 'schema.sql'
        body = path.read_text(encoding='utf-8')
        ddl = _subject_templates_ddl_slice(body)
        self.assertIn('utf8mb4_bin', ddl.lower())
        for seed in SEED_VALUES:
            self.assertIn(f"('{seed}')", body)

    def test_migration_011_binary_collation_and_five_seeds(self) -> None:
        path = ROOT / 'migrations/011_subject_templates.sql'
        body = path.read_text(encoding='utf-8')
        ddl = _subject_templates_ddl_slice(body)
        self.assertIn('utf8mb4_bin', ddl.lower())
        self.assertIn('ALTER TABLE subject_templates', body)
        for seed in SEED_VALUES:
            self.assertIn(f"('{seed}')", body)


def _mysql_client_cmd(socket_path: str) -> list[str]:
    client = shutil.which('mariadb') or shutil.which('mysql')
    if not client:
        raise unittest.SkipTest('mariadb/mysql client not installed')
    return [client, f'--protocol=socket', f'--socket={socket_path}']


class Issue292SubjectTemplatesMariaDbIntegrationTest(unittest.TestCase):
    """Runs when ISSUE_292_MARIADB_SOCKET points at a live server socket."""

    @classmethod
    def setUpClass(cls) -> None:
        sock = os.environ.get('ISSUE_292_MARIADB_SOCKET', '').strip()
        if not sock:
            raise unittest.SkipTest('ISSUE_292_MARIADB_SOCKET not set')
        if not Path(sock).exists():
            raise unittest.SkipTest(f'mariadb socket missing: {sock}')
        cls._client = _mysql_client_cmd(sock)
        cls._db = 'mail_proxy_292_test'
        subprocess.run(
            cls._client + ['-e', f'CREATE DATABASE IF NOT EXISTS {cls._db};'],
            check=True,
            capture_output=True,
            text=True,
        )

    def _apply_migration_twice(self) -> None:
        sql = (ROOT / 'migrations/011_subject_templates.sql').read_text(
            encoding='utf-8'
        )
        subprocess.run(
            self._client + [self._db],
            input=sql,
            text=True,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            self._client + [self._db],
            input=sql,
            text=True,
            check=True,
            capture_output=True,
        )

    def test_migration_twice_yields_five_distinct_templates(self) -> None:
        subprocess.run(
            self._client + ['-e', f'DROP DATABASE IF EXISTS {self._db};'],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            self._client + ['-e', f'CREATE DATABASE {self._db};'],
            check=True,
            capture_output=True,
            text=True,
        )
        self._apply_migration_twice()
        proc = subprocess.run(
            self._client
            + [
                self._db,
                '-N',
                '-e',
                'SELECT HEX(template) FROM subject_templates ORDER BY template;',
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 5)
        expected_hex = {
            val.encode('utf-8').hex().upper() for val in SEED_VALUES
        }
        self.assertEqual(set(lines), expected_hex)


if __name__ == '__main__':
    unittest.main()