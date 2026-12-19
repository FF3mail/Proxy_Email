#!/usr/bin/env python3
"""Issue #292 — installer applies migrations/011 on Database phase upgrade path."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / 'delta-transit-install.sh'

_FUNC_011_BODY = re.compile(
    r'(?m)^ensure_subject_templates_table\(\) \{\n(?P<body>.*?)\n\}',
    re.S,
)


def _read_installer() -> str:
    return INSTALLER.read_text(encoding='utf-8')


def _ensure_011_body(text: str) -> str:
    found = _FUNC_011_BODY.search(text)
    if not found:
        raise AssertionError('function ensure_subject_templates_table not found')
    return found.group('body')


def _named_function_body(text: str, name: str) -> str:
    pattern = rf'(?m)^{re.escape(name)}\(\) \{{\n(?P<body>.*?)\n\}}'
    found = re.search(pattern, text, re.S)
    if not found:
        raise AssertionError(f'function {name} not found')
    return found.group('body')


class InstallerMigration011Tests(unittest.TestCase):
    def test_required_files_includes_migration_sql(self) -> None:
        text = _read_installer()
        self.assertIn('"./migrations/011_subject_templates.sql"', text)

    def test_runtime_modules_include_subject_templates(self) -> None:
        text = _read_installer()
        self.assertIn('"./subject_templates.py"', text)

    def test_migrate_panel_auth_calls_011_helper(self) -> None:
        body = _named_function_body(_read_installer(), 'migrate_panel_auth')
        self.assertIn('ensure_subject_templates_table', body)
        self.assertLess(
            body.find('ensure_clients_display_name_column'),
            body.find('ensure_subject_templates_table'),
        )
        self.assertLess(
            body.find('ensure_subject_templates_table'),
            body.find('seed_panel_master'),
        )

    def test_011_applied_via_mysql_client(self) -> None:
        body = _ensure_011_body(_read_installer())
        self.assertIn('./migrations/011_subject_templates.sql', body)
        self.assertIn('mysql_', body)
        self.assertIn('"${DB_NAME}"', body)
        self.assertNotIn('-p${', body)

    def test_migration_sql_idempotent(self) -> None:
        migration = (ROOT / 'migrations/011_subject_templates.sql').read_text(
            encoding='utf-8'
        )
        upper = migration.upper()
        self.assertIn('SUBJECT_TEMPLATES', upper)
        self.assertIn('CREATE TABLE IF NOT EXISTS', upper)
        self.assertIn('ON DUPLICATE KEY', upper)
        for seed in ('Re:', 'RE:', 'Re_', 'Re :', 'RE :'):
            self.assertIn(f"('{seed}')", migration)
        self.assertIn('utf8mb4_bin', migration.lower())

    def test_schema_sql_has_subject_templates_table(self) -> None:
        schema = (ROOT / 'schema.sql').read_text(encoding='utf-8')
        self.assertRegex(schema, r'(?i)CREATE TABLE IF NOT EXISTS subject_templates')
        self.assertIn("'Re:'", schema)
        self.assertIn('utf8mb4_bin', schema.lower())


if __name__ == '__main__':
    unittest.main()