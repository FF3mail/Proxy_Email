#!/usr/bin/env python3
"""Issue #228 — DOVECOT_IMAP_MAX_LINE matches LIM-3 (262144) in configure_limits.sh."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent  # pragma: allowlist secret
CONFIGURE_LIMITS = _REPO / "configure_limits.sh"
DELTA_INSTALL = _REPO / "delta-transit-install.sh"

DOVECOT_IMAP_MAX_LINE_RE = re.compile(
    r'^DOVECOT_IMAP_MAX_LINE="(?P<value>\d+)"\s*$',
    re.M,
)


class Issue228ImapMaxLineTests(unittest.TestCase):
    def test_configure_limits_defines_262144(self) -> None:
        text = CONFIGURE_LIMITS.read_text(encoding="utf-8")
        match = DOVECOT_IMAP_MAX_LINE_RE.search(text)
        self.assertIsNotNone(match, "DOVECOT_IMAP_MAX_LINE assignment not found")
        self.assertEqual(match.group("value"), "262144")

    def test_configure_limits_has_no_65536_literal(self) -> None:
        text = CONFIGURE_LIMITS.read_text(encoding="utf-8")
        self.assertNotIn("65536", text)

    def test_configure_limits_still_sets_quota_full_tempfail(self) -> None:
        text = CONFIGURE_LIMITS.read_text(encoding="utf-8")
        self.assertIn('"quota_full_tempfail" "yes"', text)

    def test_delta_install_still_uses_262144_for_imap_max_line_length(self) -> None:
        text = DELTA_INSTALL.read_text(encoding="utf-8")
        self.assertRegex(
            text,
            r'ensure_dovecot_parameter\s+"\$DOVECOT_IMAP_CONF"\s+imap_max_line_length\s+262144',
        )
        self.assertRegex(
            text,
            r'ensure_dovecot_parameter\s+"\$DOVECOT_MAIN_CONF"\s+imap_max_line_length\s+262144',
        )
        self.assertRegex(text, r'verify_dovecot_setting\s+imap_max_line_length\s+"256 k"')


if __name__ == "__main__":
    unittest.main()