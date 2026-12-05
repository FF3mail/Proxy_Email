#!/usr/bin/env python3
"""Issue #230 — installer must not pip-install packages outside requirements.txt (DEV-67, NFR-15)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent  # pragma: allowlist secret
INSTALLER = _REPO / "delta-transit-install.sh"
REQUIREMENTS = _REPO / "requirements.txt"

FORBIDDEN_IN_INSTALLER = (
    "dnspython",
    "requests-toolbelt",
    "requests_toolbelt",
)

# Every non-comment `"${VENV_PATH}/bin/pip" install ...` in the installer after #230.
_EXPLICIT_PIP_INSTALL_ALLOWLIST: tuple[tuple[str, ...], ...] = (
    ("pip", "setuptools", "wheel"),
    ("-r", "./requirements.txt"),
)

_PIP_INSTALL_RE = re.compile(
    r'"\$\{VENV_PATH\}/bin/pip"\s+install\s+(.+)$',
)

_VERIFY_MODULES_RE = re.compile(
    r'modules\s*=\s*\[(.*?)\]',
    re.DOTALL,
)


def _installer_non_comment_lines() -> list[str]:
    return [
        line
        for line in INSTALLER.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]


def _normalize_pip_install_tail(tail: str) -> tuple[str, ...]:
    """Tokenize a pip install argument tail, ignoring optional mirror and flags."""
    tail = tail.split("||", 1)[0].strip()
    tail = tail.split(";", 1)[0].strip()
    tokens: list[str] = []
    for part in tail.split():
        if part in ("--upgrade",) or part.startswith("-i"):
            continue
        if part == "$mirror_arg":
            continue
        tokens.append(part)
    return tuple(tokens)


def _collect_pip_install_targets() -> list[tuple[str, ...]]:
    targets: list[tuple[str, ...]] = []
    for line in _installer_non_comment_lines():
        match = _PIP_INSTALL_RE.search(line)
        if not match:
            continue
        targets.append(_normalize_pip_install_tail(match.group(1).rstrip()))
    return targets


class Issue230NoExtraPipPackagesTests(unittest.TestCase):
    def test_installer_does_not_mention_extra_packages(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        for needle in FORBIDDEN_IN_INSTALLER:
            self.assertNotIn(needle, text, msg=f"installer must not reference {needle!r}")

    def test_requirements_txt_has_no_extra_packages(self) -> None:
        text = REQUIREMENTS.read_text(encoding="utf-8").lower()
        self.assertNotIn("dnspython", text)
        self.assertNotIn("requests-toolbelt", text)
        self.assertNotIn("requests_toolbelt", text)

    def test_every_pip_install_matches_explicit_allowlist(self) -> None:
        targets = _collect_pip_install_targets()
        self.assertGreater(len(targets), 0, "expected pip install lines in installer")
        allow = set(_EXPLICIT_PIP_INSTALL_ALLOWLIST)
        for target in targets:
            self.assertIn(
                target,
                allow,
                msg=f"unexpected pip install target tuple {target!r}; allowlist={sorted(allow)!r}",
            )

    def test_verify_required_python_packages_lists_nfr15_modules(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        match = _VERIFY_MODULES_RE.search(text)
        self.assertIsNotNone(match, "verify_required_python_packages modules list not found")
        modules_blob = match.group(1)
        for mod in ("cryptography", "watchdog", "mysql.connector", "requests"):
            self.assertIn(f'"{mod}"', modules_blob)


if __name__ == "__main__":
    unittest.main()