#!/usr/bin/env python3
"""Issue #231 — admin guide OS list aligns with SPEC NFR-15 (DEV-65, ACC-116 step 2)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent  # pragma: allowlist secret
GUIDE_DIR = _REPO / "docs" / "guide"
GUIDE_REQUIREMENTS = GUIDE_DIR / "02-requirements.md"
GUIDE_CHECKLIST = GUIDE_DIR / "10-deployment-checklist.md"
BUILD_ADMIN_GUIDE_PY = _REPO / "docs" / "build_admin_guide.py"
BUILD_ADMIN_GUIDE_SH = _REPO / "docs" / "build_admin_guide.sh"
ADMIN_GUIDE_HTML = _REPO / "docs" / "src" / "DELTA_transit_admin_guide.html"
README = _REPO / "README.md"
SRC_DIR = _REPO / "docs" / "src"

# Wider-than-NFR-15 OS claims (Debian, older Ubuntu LTS, RHEL family).
_UNSUPPORTED_OS_RE = re.compile(
    r"(?i)\bdebian\b|\bubuntu\s*20\.04|\bubuntu\s*22\.04|\bcentos\b|\brhel\b|\brocky\b|\balma\b"
)

_GUIDE_SOURCE_PATHS = (
    *sorted(GUIDE_DIR.glob("*.md")),
    BUILD_ADMIN_GUIDE_PY,
    BUILD_ADMIN_GUIDE_SH,
    README,
    *sorted(SRC_DIR.glob("*")),
)


class Issue231GuideSupportedOsTests(unittest.TestCase):
    def test_guide_sources_do_not_name_unsupported_os(self) -> None:
        for path in _GUIDE_SOURCE_PATHS:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            match = _UNSUPPORTED_OS_RE.search(text)
            if match is not None:
                self.fail(
                    f"{path.relative_to(_REPO)} still names unsupported OS: {match.group(0)!r}"
                )

    def test_requirements_names_ubuntu_24_04_lts(self) -> None:
        text = GUIDE_REQUIREMENTS.read_text(encoding="utf-8")
        self.assertIn("Ubuntu 24.04 LTS", text)
        self.assertIn("Другие дистрибутивы не поддерживаются", text)
        self.assertRegex(
            text,
            r"\|\s*ОС\s*\|\s*Ubuntu 24\.04 LTS\s*\|\s*Ubuntu 24\.04 LTS\s*\|",
        )

    def test_deployment_checklist_ubuntu_24_04_lts_only(self) -> None:
        text = GUIDE_CHECKLIST.read_text(encoding="utf-8")
        self.assertIn("Ubuntu 24.04 LTS", text)
        self.assertNotRegex(text, _UNSUPPORTED_OS_RE)


if __name__ == "__main__":
    unittest.main()
