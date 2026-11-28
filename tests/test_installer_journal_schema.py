#!/usr/bin/env python3
"""Issue #190 — clean-install journal in schema.sql; SQL routing-safe; migrations 004+005."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "delta-transit-install.sh"
SCHEMA = ROOT / "schema.sql"


def _read_installer() -> str:
    return INSTALLER.read_text(encoding="utf-8")


def _named_function_body(text: str, name: str) -> str:
    pattern = rf"(?m)^{re.escape(name)}\(\) \{{\n(?P<body>.*?)\n\}}"
    found = re.search(pattern, text, re.S)
    if not found:
        raise AssertionError(f"function {name} not found")
    return found.group("body")


def _has_hardcoded_db_routing(sql: str) -> bool:
    """True if SQL contains CREATE DATABASE / USE that hard-codes mail_proxy."""
    for line in sql.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        upper = stripped.upper()
        if upper.startswith("CREATE DATABASE"):
            return True
        if upper.startswith("USE ") and "MAIL_PROXY" in upper:
            return True
        if upper.startswith("USE `MAIL_PROXY`"):
            return True
    return False


class SchemaJournalAndRoutingTests(unittest.TestCase):
    def test_schema_has_mail_passage_journal_final_shape(self) -> None:
        schema = SCHEMA.read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS mail_passage_journal", schema)
        self.assertRegex(
            schema,
            r"event_type\s+ENUM\('delivered',\s*'disposed',\s*'skipped'\)",
        )
        self.assertRegex(schema, r"detail\s+VARCHAR\(1024\)")
        self.assertNotRegex(schema, r"(?im)^\s*CREATE\s+DATABASE\b")
        self.assertNotRegex(schema, r"(?im)^\s*USE\s+")

    def test_migrations_002_through_007_have_no_hardcoded_routing(self) -> None:
        for name in (
            "002_client_relationship_columns.sql",
            "003_referent_mode_overrides.sql",
            "004_mail_passage_journal.sql",
            "005_mail_passage_journal_skipped.sql",
            "006_referent_local_nullable.sql",
            "007_panel_login_attempts.sql",
        ):
            sql = (ROOT / "migrations" / name).read_text(encoding="utf-8")
            self.assertFalse(
                _has_hardcoded_db_routing(sql),
                f"{name} still hard-codes CREATE DATABASE / USE mail_proxy",
            )

    def test_audit_002_003_006_already_in_schema(self) -> None:
        """Migrations 002/003/006 columns are already present in schema.sql."""
        schema = SCHEMA.read_text(encoding="utf-8")
        for col in (
            "external_client_email",
            "local_client_email",
            "local_referent_email",
            "external_account_id",
            "local_client_maildir",
            "inbound_routing_mode",
            "outbound_routing_mode",
            "outbound_watch_mode",
        ):
            self.assertIn(col, schema)
        self.assertRegex(
            schema,
            r"local_inbox\s+VARCHAR\(255\)\s+UNIQUE\s+NULL\s+DEFAULT\s+NULL",
        )
        self.assertRegex(
            schema,
            r"local_outbox\s+VARCHAR\(255\)\s+UNIQUE\s+NULL\s+DEFAULT\s+NULL",
        )


class InstallerJournalMigrationTests(unittest.TestCase):
    def test_required_files_includes_004_005(self) -> None:
        text = _read_installer()
        self.assertIn('"./migrations/004_mail_passage_journal.sql"', text)
        self.assertIn('"./migrations/005_mail_passage_journal_skipped.sql"', text)

    def test_migrate_panel_auth_calls_journal_helper_before_007(self) -> None:
        body = _named_function_body(_read_installer(), "migrate_panel_auth")
        self.assertIn("ensure_mail_passage_journal_table", body)
        self.assertIn("ensure_panel_login_attempts_table", body)
        self.assertLess(
            body.find("ensure_mail_passage_journal_table"),
            body.find("ensure_panel_login_attempts_table"),
        )
        self.assertLess(
            body.find("ensure_mail_passage_journal_table"),
            body.find("seed_panel_master"),
        )

    def test_ensure_journal_applies_004_then_005_with_db_name(self) -> None:
        body = _named_function_body(_read_installer(), "ensure_mail_passage_journal_table")
        self.assertIn("./migrations/004_mail_passage_journal.sql", body)
        self.assertIn("./migrations/005_mail_passage_journal_skipped.sql", body)
        self.assertIn('mysql_root_client "${DB_NAME}"', body)
        self.assertLess(
            body.find("./migrations/004_mail_passage_journal.sql"),
            body.find("./migrations/005_mail_passage_journal_skipped.sql"),
        )
        self.assertNotIn("-p${", body)
        self.assertNotIn('-u "${DB_USER}"', body)

    def test_ensure_007_also_passes_db_name(self) -> None:
        body = _named_function_body(_read_installer(), "ensure_panel_login_attempts_table")
        self.assertIn('mysql_root_client "${DB_NAME}"', body)

    def test_validate_panel_auth_checks_journal(self) -> None:
        body = _named_function_body(_read_installer(), "validate_panel_auth")
        self.assertIn("mail_passage_journal_table_exists", body)

    def test_import_schema_uses_db_name(self) -> None:
        body = _named_function_body(_read_installer(), "import_schema")
        self.assertIn('mysql_root_client "${DB_NAME}"', body)
        self.assertIn("./schema.sql", body)


if __name__ == "__main__":
    unittest.main()
