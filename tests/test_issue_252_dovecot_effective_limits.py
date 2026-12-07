#!/usr/bin/env python3
"""Issue #252 — configure_limits.sh verifies effective Dovecot LIM-3 via doveconf."""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent  # pragma: allowlist secret
CONFIGURE_LIMITS = _REPO / "configure_limits.sh"
_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "issue_252"
_DOVECONF_STUB = _FIXTURES / "doveconf_stub.sh"

_CONFIGURE_LIMITS_BASELINE_SHA256 = hashlib.sha256(CONFIGURE_LIMITS.read_bytes()).hexdigest()

_CONFIGURE_LIMITS_DOVECOT_FUNCTIONS = (
    "is_configure_limits_backup_path",
    "backup_file",
    "dovecot_set_param",
    "ensure_dovecot_protocol_parameter",
    "doveconf_available",
    "_doveconf_h",
    "_doveconf_protocol_h",
    "dovecot_imap_max_line_matches",
    "dovecot_quota_tempfail_matches",
    "dovecot_userip_conn_matches",
    "dovecot_lim3_checks_failures",
    "dovecot_lim3_all_effective",
    "dovecot_candidate_files_ordered",
    "dovecot_abs_to_trial_path",
    "dovecot_mutate_candidate_file",
    "dovecot_trial_tree_new",
    "dovecot_configure_lim3_effective",
)


def _bash() -> str:
    return os.environ.get("DELTA_TEST_BASH", "bash")


def _working_configure_limits_sha256() -> str:
    return hashlib.sha256(CONFIGURE_LIMITS.read_bytes()).hexdigest()


def _assert_configure_limits_unchanged(context: str) -> None:
    digest = _working_configure_limits_sha256()
    if digest != _CONFIGURE_LIMITS_BASELINE_SHA256:
        raise AssertionError(
            f"{context}: configure_limits.sh sha256 changed "
            f"(baseline {_CONFIGURE_LIMITS_BASELINE_SHA256}, now {digest})"
        )


def _named_function_body(text: str, name: str) -> str:
    pattern = rf"(?m)^{re.escape(name)}\(\) \{{\n(?P<body>.*?)\n\}}"
    found = re.search(pattern, text, re.S)
    if not found:
        raise AssertionError(f"function {name} not found")
    return found.group("body")


def _extract_dovecot_lim3_snippet(dovecot_etc: Path, source: str | None = None) -> str:
    if source is None:
        source = CONFIGURE_LIMITS.read_text(encoding="utf-8")
    etc = str(dovecot_etc.resolve())
    parts: list[str] = [
        "set -euo pipefail",
        "declare -A BACKUP_MAP=()",
        'DOVECOT_ETC="/etc/dovecot"',
        'DOVECOT_MAIN_CONF="${DOVECOT_ETC}/dovecot.conf"',
        'DOVECOT_MAX_USERIP_CONN="${DOVECOT_MAX_USERIP_CONN:-50}"',
        'DOVECOT_IMAP_MAX_LINE="${DOVECOT_IMAP_MAX_LINE:-262144}"',
        'GREEN=""; YELLOW=""; RED=""; NC=""',
        'log_info() { echo "[INFO] $*"; }',
        'log_warn() { echo "[WARN] $*" >&2; }',
        'log_error() { echo "[ERROR] $*" >&2; }',
    ]
    for name in _CONFIGURE_LIMITS_DOVECOT_FUNCTIONS:
        body = _named_function_body(source, name)
        parts.append(f"{name}() {{\n{body}\n}}")
    script = "\n".join(parts)
    return script.replace("/etc/dovecot", etc)


def _fixture_bin_dir(tmp: Path) -> Path:
    bindir = tmp / "bin"
    bindir.mkdir(exist_ok=True)
    shutil.copy(_DOVECONF_STUB, bindir / "doveconf")
    (bindir / "doveconf").chmod(
        (bindir / "doveconf").stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    )
    (bindir / "dovecot").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (bindir / "dovecot").chmod(0o755)
    return bindir


def _copy_fixture(name: str, tmp: Path) -> Path:
    src = _FIXTURES / name
    dest = tmp / name
    shutil.copytree(src, dest)
    return dest


def _run_lim3_configure(dovecot_etc: Path, tmp: Path, source: str | None = None) -> subprocess.CompletedProcess[str]:
    bindir = _fixture_bin_dir(tmp)
    snippet = _extract_dovecot_lim3_snippet(dovecot_etc, source=source)
    script = textwrap.dedent(
        f"""{snippet}
        dovecot_configure_lim3_effective
        """
    )
    env = os.environ.copy()
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env["DELTA_TEST_DOVECOT_CONF"] = str(dovecot_etc / "dovecot.conf")
    return subprocess.run(
        [_bash(), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        cwd=str(tmp),
    )


def _run_lim3_effective_check(dovecot_etc: Path, tmp: Path) -> subprocess.CompletedProcess[str]:
    bindir = _fixture_bin_dir(tmp)
    snippet = _extract_dovecot_lim3_snippet(dovecot_etc)
    script = textwrap.dedent(
        f"""{snippet}
        if dovecot_lim3_all_effective ""; then
          echo "ALL_EFFECTIVE=yes"
        else
          echo "ALL_EFFECTIVE=no"
        fi
        """
    )
    env = os.environ.copy()
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env["DELTA_TEST_DOVECOT_CONF"] = str(dovecot_etc / "dovecot.conf")
    return subprocess.run(
        [_bash(), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _bak_count(dovecot_etc: Path) -> int:
    return sum(1 for path in dovecot_etc.rglob("*") if ".bak_" in path.name)


@unittest.skipIf(platform.system() == "Windows", "bash fixtures")
class Issue252DovecotEffectiveLimitsTests(unittest.TestCase):
    def tearDown(self) -> None:
        _assert_configure_limits_unchanged(self._testMethodName)

    def test_configure_limits_defines_doveconf_lim3_helpers(self) -> None:
        text = CONFIGURE_LIMITS.read_text(encoding="utf-8")
        self.assertIn("dovecot_configure_lim3_effective()", text)
        self.assertIn("dovecot_lim3_all_effective()", text)
        self.assertIn("dovecot_trial_tree_new()", text)
        self.assertIn("quota_full_tempfail", text)
        self.assertIn('_doveconf_protocol_h "$conf" lmtp quota_full_tempfail', text)

    def test_imap_max_line_normalization_helpers(self) -> None:
        text = CONFIGURE_LIMITS.read_text(encoding="utf-8")
        self.assertIn("dovecot_imap_max_line_matches()", text)
        self.assertIn('256k', text)

    def test_F2_monolithic_applies_dovecot_conf(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            before_bak = _bak_count(tree)
            proc = _run_lim3_configure(tree, tmp)
            combined = (proc.stdout or "") + (proc.stderr or "")
            self.assertEqual(proc.returncode, 0, combined)
            self.assertIn("verified effective", combined.lower())
            check = _run_lim3_effective_check(tree, tmp)
            self.assertIn("ALL_EFFECTIVE=yes", check.stdout)
            main = (tree / "dovecot.conf").read_text(encoding="utf-8")
            self.assertIn("quota_full_tempfail = yes", main)
            self.assertIn("mail_max_userip_connections = 50", main)
            self.assertIn("imap_max_line_length = 262144", main)
            self.assertEqual(_bak_count(tree), before_bak + 1)
            stale_lda = (tree / "conf.d" / "15-lda.conf").read_text(encoding="utf-8")
            self.assertNotIn("protocol lmtp", stale_lda)

    def test_F1_split_conf_includes_conf_d(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F1", tmp)
            proc = _run_lim3_configure(tree, tmp)
            combined = (proc.stdout or "") + (proc.stderr or "")
            self.assertEqual(proc.returncode, 0, combined)
            check = _run_lim3_effective_check(tree, tmp)
            self.assertIn("ALL_EFFECTIVE=yes", check.stdout)
            mail = (tree / "conf.d" / "10-mail.conf").read_text(encoding="utf-8")
            self.assertIn("mail_max_userip_connections = 50", mail)

    def test_F2_idempotent_second_run_no_extra_backup(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            proc1 = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc1.returncode, 0, proc1.stdout + proc1.stderr)
            bak_after_first = _bak_count(tree)
            proc2 = _run_lim3_configure(tree, tmp)
            combined2 = (proc2.stdout or "") + (proc2.stderr or "")
            self.assertEqual(proc2.returncode, 0, combined2)
            self.assertIn("already effective", combined2.lower())
            self.assertEqual(_bak_count(tree), bak_after_first)

    def test_bak_target_never_mutated(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            bak = tree / "dovecot.conf.bak_20251207_120000_000000000"
            shutil.copy(tree / "dovecot.conf", bak)
            digest_before = hashlib.sha256(bak.read_bytes()).hexdigest()
            proc = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(hashlib.sha256(bak.read_bytes()).hexdigest(), digest_before)

    def test_mutation_disabling_trial_leaves_F2_ineffective(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            bindir = _fixture_bin_dir(tmp)
            reduced = tuple(
                f for f in _CONFIGURE_LIMITS_DOVECOT_FUNCTIONS if f != "dovecot_trial_tree_new"
            )
            orig = _CONFIGURE_LIMITS_DOVECOT_FUNCTIONS
            try:
                globals()["_CONFIGURE_LIMITS_DOVECOT_FUNCTIONS"] = reduced
                snippet = _extract_dovecot_lim3_snippet(tree)
            finally:
                globals()["_CONFIGURE_LIMITS_DOVECOT_FUNCTIONS"] = orig
            snippet = "dovecot_trial_tree_new() { return 1; }\n" + snippet
            script = textwrap.dedent(
                f"""{snippet}
                dovecot_configure_lim3_effective
                """
            )
            env = os.environ.copy()
            env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
            env["DELTA_TEST_DOVECONF_CONF"] = str(tree / "dovecot.conf")
            proc = subprocess.run(
                [_bash(), "-c", script],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            check = _run_lim3_effective_check(tree, tmp)
            self.assertIn("ALL_EFFECTIVE=no", check.stdout)

    def test_trial_tree_not_left_behind(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            before = {p.name for p in Path("/tmp").glob("dovecot-lim3-trial.*")}
            proc = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            after = {p.name for p in Path("/tmp").glob("dovecot-lim3-trial.*")}
            self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()