#!/usr/bin/env python3
"""Issue #251 — CHANGE_ME probe must not depend on process cwd for daemon imports."""

from __future__ import annotations

import os
import platform
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
VERIFY = _REPO / "scripts" / "verify-install-regression.sh"

# Frozen at origin/master (8915fb5) — do not call git from tests.
_OLD_CHANGE_ME_PROBE_PY = """\
import importlib.util
import sys

conf_path, daemon_py = sys.argv[1], sys.argv[2]
spec = importlib.util.spec_from_file_location("mail_proxy_daemon", daemon_py)
if spec is None or spec.loader is None:
    sys.exit(2)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
try:
    mod.Database(conf_file=conf_path)
except ValueError:
    sys.exit(0)
sys.exit(1)
"""

_STUB_RELATIONSHIP_LOOKUP = "X = None\n"

_STUB_DAEMON_PY = """\
from relationship_lookup import X


class Database:
    def __init__(self, conf_file: str) -> None:
        import configparser

        cfg = configparser.ConfigParser()
        cfg.read(conf_file)
        forbidden = {"CHANGE_ME", "", "your_password_here", "changeme"}
        for key in ("db_host", "db_user", "db_pass", "db_name"):
            value = cfg.get("db", key, fallback="")
            if value.strip() in forbidden:
                raise ValueError(f"placeholder {key}={value!r}")
"""


def _extract_change_me_probe_py(verify_text: str) -> str:
    """Line-based extract of the embedded python3 heredoc for the CHANGE_ME probe."""
    lines = verify_text.splitlines()
    start: int | None = None
    for i, line in enumerate(lines):
        if '<<\'PY\'' in line and "daemon_py" in line:
            start = i + 1
            break
    if start is None:
        raise AssertionError("CHANGE_ME probe heredoc opener not found")
    end: int | None = None
    for j in range(start, len(lines)):
        if lines[j].strip() == "PY":
            end = j
            break
    if end is None:
        raise AssertionError("CHANGE_ME probe heredoc closer not found")
    block = "\n".join(lines[start:end])
    if not block.strip():
        raise AssertionError("empty CHANGE_ME probe block")
    return block + "\n"


def _scratch_db_conf(path: Path) -> None:
    path.write_text(
        "[db]\n"
        "db_host = 127.0.0.1\n"
        "db_user = testuser\n"
        "db_pass = CHANGE_ME\n"
        "db_name = testdb\n"
        "db_port = 3306\n",
        encoding="utf-8",
    )


def _run_probe(
    probe_py: str,
    *,
    cwd: Path,
    conf_path: Path,
    daemon_py: Path,
) -> subprocess.CompletedProcess[str]:
    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".py",
        delete=False,
        encoding="utf-8",
    ) as f:
        f.write(probe_py)
        probe_path = f.name
    try:
        return subprocess.run(
            [sys.executable, probe_path, str(conf_path), str(daemon_py)],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        os.unlink(probe_path)


def _populate_stub_tree(tree_base: Path, *, include_lookup: bool = True) -> Path:
    daemon_py = tree_base / "mail-proxy-daemon.py"
    daemon_py.write_text(_STUB_DAEMON_PY, encoding="utf-8")
    if include_lookup:
        (tree_base / "relationship_lookup.py").write_text(
            _STUB_RELATIONSHIP_LOOKUP,
            encoding="utf-8",
        )
    conf = tree_base / "db_change_me.conf"
    _scratch_db_conf(conf)
    return daemon_py


@unittest.skipIf(platform.system() == "Windows", "bash/cwd probe tests require Unix")
class VerifyChangeMeProbeCwdTests(unittest.TestCase):
    """CHANGE_ME embedded probe logic: cwd-independent imports."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._verify_text = VERIFY.read_text(encoding="utf-8")
        cls._probe_py = _extract_change_me_probe_py(cls._verify_text)

    def test_probe_pass_from_multiple_cwds(self) -> None:
        cases: list[tuple[str, str]] = [
            ("stub_tree", "stub"),
            ("slash", "/"),
            ("empty_tmp", "empty"),
        ]
        for label, kind in cases:
            with self.subTest(cwd=label):
                with tempfile.TemporaryDirectory() as stub_tmp:
                    tree_base = Path(stub_tmp) / "stub"
                    tree_base.mkdir()
                    daemon_py = _populate_stub_tree(tree_base)
                    conf_path = tree_base / "db_change_me.conf"
                    if kind == "stub":
                        run_cwd = tree_base
                    elif kind == "/":
                        run_cwd = Path("/")
                    else:
                        with tempfile.TemporaryDirectory() as empty_tmp:
                            run_cwd = Path(empty_tmp)
                            proc = _run_probe(
                                self._probe_py,
                                cwd=run_cwd,
                                conf_path=conf_path,
                                daemon_py=daemon_py,
                            )
                            self.assertEqual(
                                proc.returncode,
                                0,
                                proc.stdout + proc.stderr,
                            )
                        continue
                    proc = _run_probe(
                        self._probe_py,
                        cwd=run_cwd,
                        conf_path=conf_path,
                        daemon_py=daemon_py,
                    )
                    self.assertEqual(
                        proc.returncode,
                        0,
                        proc.stdout + proc.stderr,
                    )

    def test_old_probe_fails_from_unrelated_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as stub_tmp:
            tree_base = Path(stub_tmp) / "stub"
            tree_base.mkdir()
            daemon_py = _populate_stub_tree(tree_base)
            conf_path = tree_base / "db_change_me.conf"
            with tempfile.TemporaryDirectory() as empty_tmp:
                empty = Path(empty_tmp)
                proc = _run_probe(
                    _OLD_CHANGE_ME_PROBE_PY,
                    cwd=empty,
                    conf_path=conf_path,
                    daemon_py=daemon_py,
                )
            self.assertNotEqual(proc.returncode, 0)
            combined = proc.stdout + proc.stderr
            self.assertNotIn(
                "[FAIL] daemon module could not be imported:",
                combined,
            )

    def test_missing_lookup_distinct_import_fail(self) -> None:
        with tempfile.TemporaryDirectory() as stub_tmp:
            tree_base = Path(stub_tmp) / "stub"
            tree_base.mkdir()
            daemon_py = _populate_stub_tree(tree_base, include_lookup=False)
            conf_path = tree_base / "db_change_me.conf"
            proc = _run_probe(
                self._probe_py,
                cwd=Path("/"),
                conf_path=conf_path,
                daemon_py=daemon_py,
            )
            self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
            self.assertIn(
                "[FAIL] daemon module could not be imported:",
                proc.stdout + proc.stderr,
            )
            self.assertNotIn(
                "did not refuse CHANGE_ME",
                proc.stdout + proc.stderr,
            )

    def test_scratch_conf_not_under_etc_mail_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as stub_tmp:
            tree_base = Path(stub_tmp) / "stub"
            tree_base.mkdir()
            daemon_py = _populate_stub_tree(tree_base)
            conf_path = tree_base / "db_change_me.conf"
            self.assertNotEqual(conf_path.parts[:3], ("/", "etc", "mail-proxy"))
            proc = _run_probe(
                self._probe_py,
                cwd=Path("/"),
                conf_path=conf_path,
                daemon_py=daemon_py,
            )
            self.assertEqual(proc.returncode, 0)

    def test_mutation_without_sys_path_insert_fails_from_unrelated_cwd(self) -> None:
        mutated = self._probe_py.replace(
            "    sys.path.insert(0, daemon_dir)\n",
            "",
        )
        self.assertNotEqual(mutated, self._probe_py)
        with tempfile.TemporaryDirectory() as stub_tmp:
            tree_base = Path(stub_tmp) / "stub"
            tree_base.mkdir()
            daemon_py = _populate_stub_tree(tree_base)
            conf_path = tree_base / "db_change_me.conf"
            with tempfile.TemporaryDirectory() as empty_tmp:
                empty = Path(empty_tmp)
                proc = _run_probe(
                    mutated,
                    cwd=empty,
                    conf_path=conf_path,
                    daemon_py=daemon_py,
                )
            self.assertNotEqual(proc.returncode, 0)


class VerifyChangeMeProbeExtractTests(unittest.TestCase):
    def test_extract_includes_sys_path_insert(self) -> None:
        probe = _extract_change_me_probe_py(VERIFY.read_text(encoding="utf-8"))
        self.assertIn("sys.path.insert(0, daemon_dir)", probe)


if __name__ == "__main__":
    unittest.main()