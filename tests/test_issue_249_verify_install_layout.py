#!/usr/bin/env python3
"""Issue #249 — verify-install-regression.sh installed layout and installer parity."""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
INSTALLER = _REPO / "delta-transit-install.sh"
VERIFY = _REPO / "scripts" / "verify-install-regression.sh"

_SIBLING_HELPER_NAMES = (
    "php_fpm_intl_verify.sh",
    "mail-store-detect.sh",
)


def _bash() -> str:
    return os.environ.get("DELTA_TEST_BASH", "bash")


def _parse_verify_sibling_helpers(verify_text: str) -> set[str]:
    """Bash helpers resolved beside verify script or ../scripts (sourced)."""
    found: set[str] = set()
    patterns = (
        re.compile(r'\$\{_verify_script_dir\}/(?P<name>[\w.-]+\.sh)'),
        re.compile(r'\$\{_verify_script_dir\}/\.\./scripts/(?P<name>[\w.-]+\.sh)'),
    )
    for pat in patterns:
        for m in pat.finditer(verify_text):
            name = m.group("name")
            if name != "verify-install-regression.sh":
                found.add(name)
    return found


def _parse_installer_verify_bin_basenames(installer_text: str) -> list[str]:
    """Basenames installed by install_verify_regression_scripts (excluding verify main)."""
    m = re.search(
        r"VERIFY_INSTALL_BIN_SOURCES=\(\n(?P<body>.*?)\n\)",
        installer_text,
        re.S,
    )
    if not m:
        raise AssertionError("VERIFY_INSTALL_BIN_SOURCES not found in installer")
    body = m.group("body")
    basenames: list[str] = []
    for line in body.splitlines():
        line = line.strip()
        if not line.startswith('"'):
            continue
        src = line.strip('"')
        base = Path(src).name
        if base != "verify-install-regression.sh":
            basenames.append(base)
    return basenames


def _extract_installer_sources_targets(installer_text: str) -> list[tuple[str, str]]:
    src_m = re.search(
        r"VERIFY_INSTALL_BIN_SOURCES=\(\n(?P<body>.*?)\n\)",
        installer_text,
        re.S,
    )
    tgt_m = re.search(
        r"VERIFY_INSTALL_BIN_TARGETS=\(\n(?P<body>.*?)\n\)",
        installer_text,
        re.S,
    )
    if not src_m or not tgt_m:
        raise AssertionError("VERIFY_INSTALL_BIN_SOURCES/TARGETS not found")


    def _lines(body: str) -> list[str]:
        out: list[str] = []
        for line in body.splitlines():
            line = line.strip()
            if line.startswith('"') and line.endswith('"'):
                out.append(line.strip('"'))
        return out

    sources = _lines(src_m.group("body"))
    targets = _lines(tgt_m.group("body"))
    if len(sources) != len(targets):
        raise AssertionError("installer verify bin source/target length mismatch")
    return list(zip(sources, targets, strict=True))


class VerifyInstallLayoutTests(unittest.TestCase):
  """Installer list vs verify script sibling dependencies."""

  def test_verify_sibling_helpers_in_installer_list(self) -> None:
    verify_text = VERIFY.read_text(encoding="utf-8")
    installer_text = INSTALLER.read_text(encoding="utf-8")
    needed = _parse_verify_sibling_helpers(verify_text)
    installed_helpers = set(_parse_installer_verify_bin_basenames(installer_text))
    self.assertEqual(needed, installed_helpers, f"needed={needed} installed={installed_helpers}")

  def test_installer_sources_exist_in_repo(self) -> None:
    installer_text = INSTALLER.read_text(encoding="utf-8")
    for src, _dest in _extract_installer_sources_targets(installer_text):
      path = _REPO / src.removeprefix("./")
      self.assertTrue(path.is_file(), f"missing repo file for install: {src}")

  def test_mutation_removed_helper_fails_parity_check(self) -> None:
    installer_text = INSTALLER.read_text(encoding="utf-8")
    mutated = re.sub(
        r'\n\s*"./scripts/php_fpm_intl_verify.sh"',
        "",
        installer_text,
        count=1,
    )
    installed_helpers = set(_parse_installer_verify_bin_basenames(mutated))
    needed = _parse_verify_sibling_helpers(VERIFY.read_text(encoding="utf-8"))
    self.assertNotEqual(
        needed,
        installed_helpers,
        "mutation should break parity (php_fpm_intl_verify.sh removed from list)",
    )


@unittest.skipIf(platform.system() == "Windows", "bash layout tests require Unix")
class VerifyInstallBashLayoutTests(unittest.TestCase):
  def _populate_installed_bin(self, dest: Path) -> None:
    installer_text = INSTALLER.read_text(encoding="utf-8")
    for src, tgt in _extract_installer_sources_targets(installer_text):
      self.assertEqual(Path(tgt).name, Path(dest / Path(tgt).name).name)
      shutil.copy2(_REPO / src.removeprefix("./"), dest / Path(tgt).name)

  def test_bash_n_and_sibling_source_resolves(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      inst = Path(tmp) / "usr" / "local" / "bin"
      inst.mkdir(parents=True)
      self._populate_installed_bin(inst)
      verify_copy = inst / "verify-install-regression.sh"
      proc_n = subprocess.run(
          [_bash(), "-n", str(verify_copy)],
          capture_output=True,
          text=True,
          check=False,
      )
      self.assertEqual(proc_n.returncode, 0, proc_n.stderr)
      stub = f"""#!/usr/bin/env bash
set -uo pipefail
_verify_script_dir="{inst}"
_php_fpm_intl_lib=""
if [[ -f "${{_verify_script_dir}}/php_fpm_intl_verify.sh" ]]; then
  _php_fpm_intl_lib="${{_verify_script_dir}}/php_fpm_intl_verify.sh"
elif [[ -f "${{_verify_script_dir}}/../scripts/php_fpm_intl_verify.sh" ]]; then
  _php_fpm_intl_lib="${{_verify_script_dir}}/../scripts/php_fpm_intl_verify.sh"
fi
if [[ -z "$_php_fpm_intl_lib" ]]; then
  echo "[FAIL] php_fpm_intl_verify.sh not found"
  exit 1
fi
# shellcheck disable=SC1090
source "$_php_fpm_intl_lib"
if declare -F php_fpm_intl_detect_panel_environment >/dev/null; then
  echo "[PASS] php_fpm_intl_verify sourced"
  exit 0
fi
echo "[FAIL] php_fpm_intl helpers missing after source"
exit 1
"""
      proc = subprocess.run(
          [_bash(), "-c", stub],
          capture_output=True,
          text=True,
          check=False,
      )
      self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
      self.assertIn("[PASS] php_fpm_intl_verify sourced", proc.stdout)

  def test_missing_php_fpm_helper_prints_fail(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      inst = Path(tmp) / "bin"
      inst.mkdir()
      shutil.copy2(VERIFY, inst / "verify-install-regression.sh")
      stub = f"""#!/usr/bin/env bash
set -uo pipefail
FAILURES=0
pass() {{ :; }}
fail() {{ echo "[FAIL] $*"; FAILURES=$((FAILURES + 1)); }}
_verify_script_dir="{inst}"
_php_fpm_intl_lib=""
if [[ -f "${{_verify_script_dir}}/php_fpm_intl_verify.sh" ]]; then
  _php_fpm_intl_lib="${{_verify_script_dir}}/php_fpm_intl_verify.sh"
elif [[ -f "${{_verify_script_dir}}/../scripts/php_fpm_intl_verify.sh" ]]; then
  _php_fpm_intl_lib="${{_verify_script_dir}}/../scripts/php_fpm_intl_verify.sh"
fi
if [[ -z "$_php_fpm_intl_lib" ]]; then
  fail "php_fpm_intl_verify.sh not found (expected beside verify script or repo scripts/)"
fi
echo "failures=$FAILURES"
exit "$FAILURES"
"""
      proc = subprocess.run(
          [_bash(), "-c", stub],
          capture_output=True,
          text=True,
          check=False,
      )
      self.assertEqual(proc.returncode, 1)
      combined = proc.stdout + proc.stderr
      self.assertIn("[FAIL] php_fpm_intl_verify.sh not found", combined)


if __name__ == "__main__":
  unittest.main()