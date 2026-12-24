#!/usr/bin/env python3
"""Issue #229 — panel HTTP request limits align with SPEC LIM-5 (DEV-50)."""

from __future__ import annotations

import importlib.util
import re
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent  # pragma: allowlist secret
CONFIGURE_LIMITS = _REPO / "configure_limits.sh"
INSTALLER = _REPO / "delta-transit-install.sh"
VERIFY_REGRESSION = _REPO / "scripts" / "verify-install-regression.sh"
GUIDE_CONFIG = _REPO / "docs" / "guide" / "04-configuration.md"
GUIDE_REQUIREMENTS = _REPO / "docs" / "guide" / "02-requirements.md"
BUILD_ADMIN_GUIDE = _REPO / "docs" / "build_admin_guide.py"
GUIDE_DIR = _REPO / "docs" / "guide"

# LIM-5 panel body limits (not Postfix message_size_limit, MariaDB packet, etc.).
LIM5_NGINX = "2M"
LIM5_PHP_UPLOAD = "2M"
LIM5_PHP_POST = "2M"
LIM5_PHP_MEMORY = "256M"
LIM5_PHP_EXEC = "60"
LIM5_PHP_INPUT = "60"

PANEL_LIMIT_LITERALS = (
    "210M",
    "200M",
    'PHP_UPLOAD="200M"',
    'PHP_POST="210M"',
    'PHP_MEMORY="512M"',
    'PHP_EXEC_TIME="600"',
    'PHP_INPUT_TIME="600"',
    'PHP_UPLOAD_LIMIT="200M"',
    'PHP_POST_LIMIT="210M"',
    'PHP_MEMORY_LIMIT="512M"',
    'PHP_MAX_EXECUTION_TIME="600"',
    'NGINX_BODY_LIMIT="210M"',
    "client_max_body_size 210M",
)


def _non_comment_text(path: Path) -> str:
    lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]
    return "\n".join(lines)


def _load_build_admin_guide_module():
    spec = importlib.util.spec_from_file_location("build_admin_guide", BUILD_ADMIN_GUIDE)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load build_admin_guide.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _assignments(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for match in re.finditer(
        r'^(NGINX_BODY_LIMIT|PHP_UPLOAD|PHP_POST|PHP_MEMORY|PHP_EXEC_TIME|PHP_INPUT_TIME|'
        r"PHP_UPLOAD_LIMIT|PHP_POST_LIMIT|PHP_MEMORY_LIMIT|PHP_MAX_EXECUTION_TIME|PHP_MAX_INPUT_TIME)"
        r'="([^"]+)"',
        text,
        re.M,
    ):
        out[match.group(1)] = match.group(2)
    return out


class Issue229RequestLimitsTests(unittest.TestCase):
    def test_configure_limits_defines_lim5_constants(self) -> None:
        text = CONFIGURE_LIMITS.read_text(encoding="utf-8")
        values = _assignments(text)
        self.assertEqual(values["NGINX_BODY_LIMIT"], LIM5_NGINX)
        self.assertEqual(values["PHP_UPLOAD"], LIM5_PHP_UPLOAD)
        self.assertEqual(values["PHP_POST"], LIM5_PHP_POST)
        self.assertEqual(values["PHP_MEMORY"], LIM5_PHP_MEMORY)
        self.assertEqual(values["PHP_EXEC_TIME"], LIM5_PHP_EXEC)
        self.assertEqual(values["PHP_INPUT_TIME"], LIM5_PHP_INPUT)

    def test_installer_defines_lim5_constants(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        values = _assignments(text)
        self.assertEqual(values["NGINX_BODY_LIMIT"], LIM5_NGINX)
        self.assertEqual(values["PHP_UPLOAD_LIMIT"], LIM5_PHP_UPLOAD)
        self.assertEqual(values["PHP_POST_LIMIT"], LIM5_PHP_POST)
        self.assertEqual(values["PHP_MEMORY_LIMIT"], LIM5_PHP_MEMORY)
        self.assertEqual(values["PHP_MAX_EXECUTION_TIME"], LIM5_PHP_EXEC)
        self.assertEqual(values["PHP_MAX_INPUT_TIME"], LIM5_PHP_INPUT)

    def test_installer_sets_max_input_time_in_configure_php_ini(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        self.assertIn(
            'set_php_parameter "$file" max_input_time       "$PHP_MAX_INPUT_TIME"',
            text,
        )

    def test_no_stale_panel_limit_literals_in_scripts(self) -> None:
        for path in (CONFIGURE_LIMITS, INSTALLER):
            text = _non_comment_text(path)
            for literal in PANEL_LIMIT_LITERALS:
                self.assertNotIn(
                    literal,
                    text,
                    f"{path.name} still contains stale panel limit {literal!r}",
                )

    def test_verify_install_regression_expects_2m_nginx(self) -> None:
        text = VERIFY_REGRESSION.read_text(encoding="utf-8")
        self.assertIn("client_max_body_size 2M", text)
        self.assertNotIn("client_max_body_size 210M", text)
        self.assertIn("${NGINX_BODY_LIMIT:-2M}", text)

    def test_guide_sources_have_lim5_table_values(self) -> None:
        config = GUIDE_CONFIG.read_text(encoding="utf-8")
        self.assertIn("| Nginx | `client_max_body_size` | 2M |", config)
        self.assertIn("| PHP | `upload_max_filesize` | 2M |", config)
        self.assertIn("| PHP | `post_max_size` | 2M |", config)
        self.assertIn("| PHP | `memory_limit` | 256M |", config)
        self.assertNotIn("| 210M |", config)
        self.assertNotIn("| 512M |", config)

        requirements = GUIDE_REQUIREMENTS.read_text(encoding="utf-8")
        self.assertIn("**256M**", requirements)
        self.assertNotIn("**512M**", requirements)

        build_py = BUILD_ADMIN_GUIDE.read_text(encoding="utf-8")
        self.assertIn('GUIDE_DIR = ROOT / "docs" / "guide"', build_py)
        self.assertIn('"04-configuration.md"', build_py)
        self.assertTrue(GUIDE_DIR.is_dir())
        self.assertTrue((GUIDE_DIR / "04-configuration.md").is_file())

        build_mod = _load_build_admin_guide_module()
        self.assertEqual(build_mod.GUIDE_DIR.resolve(), GUIDE_DIR.resolve())
        self.assertIn("04-configuration.md", build_mod.CHAPTERS)
        corpus = build_mod._load_markdown_corpus()
        self.assertIn(
            "| Nginx | `client_max_body_size` | 2M | Лимит тела HTTP-запроса",
            corpus,
        )

        self.assertIn(
            "| Nginx | `client_max_body_size` | 2M | Лимит тела HTTP-запроса",
            config,
        )
        self.assertIn(
            "| PHP | `upload_max_filesize` | 2M | Лимит загружаемого файла",
            config,
        )
        self.assertIn(
            "| PHP | `memory_limit` | 256M | Лимит памяти PHP-процесса",
            config,
        )


if __name__ == "__main__":
    unittest.main()