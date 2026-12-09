#!/usr/bin/env python3
"""Issue #256 — mail-store.conf, daemon resolver, systemd ReadWritePaths."""

from __future__ import annotations

import configparser
import hashlib
import logging
import os
import re
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parent.parent
INSTALLER = _REPO / "delta-transit-install.sh"
SERVICE = _REPO / "mail-proxy.service"
MAIL_STORE_DETECT = _REPO / "scripts" / "mail-store-detect.sh"
MAIL_STORE_CONFIG = _REPO / "scripts" / "mail-store-config.sh"

import sys

sys.path.insert(0, str(_REPO))
import mail_store_path as msp  # noqa: E402


def _bash() -> str:
    return os.environ.get("DELTA_TEST_BASH", "bash")


def _named_function_body(text: str, name: str) -> str:
    pattern = rf"(?m)^{re.escape(name)}\(\) \{{\n(?P<body>.*?)\n\}}"
    found = re.search(pattern, text, re.S)
    if not found:
        raise AssertionError(f"function {name} not found")
    return found.group("body")


def _installer_mail_store_snippet() -> str:
    inst = INSTALLER.read_text(encoding="utf-8")
    parts = [
        "set -uo pipefail",
        'CONFIG_DIR="${CONFIG_DIR:-/etc/mail-proxy}"',
        'MAIL_STORE_CONF="${CONFIG_DIR}/mail-store.conf"',
        'MAIL_STORE_LEGACY_DEFAULT="/var/vmail/vmail1"',
        'DB_CONF="${CONFIG_DIR}/db.conf"',
        "register_tmpfile() { :; }",
        'log_info() { echo "[INFO] $*"; }',
        'log_warn() { echo "[WARN] $*" >&2; }',
        'log_error() { echo "[ERROR] $*" >&2; }',
        'log_ok() { echo "[OK] $*"; }',
        'fatal() { echo "[FATAL] $*"; exit 1; }',
        f'source "{MAIL_STORE_DETECT.resolve()}"',
        f'source "{MAIL_STORE_CONFIG.resolve()}"',
    ]
    for name in ("install_systemd_unit",):
        parts.append(f"{name}() {{\n{_named_function_body(inst, name)}\n}}")
    # install_systemd_unit references variables from installer context
    parts.extend(
        [
            'SERVICE_FILE="${SERVICE_FILE:-./mail-proxy.service}"',
            'SYSTEMD_TARGET="${SYSTEMD_TARGET:-/etc/systemd/system/mail-proxy.service}"',
            'VENV_PATH="${VENV_PATH:-/opt/delta-transit/venv}"',
        ]
    )
    return "\n".join(parts) + "\n"


class BashHarness:
    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name)
        self.config_dir = self.workdir / "etc" / "mail-proxy"
        self.config_dir.mkdir(parents=True)
        self.db_conf = self.config_dir / "db.conf"
        self.db_conf.write_text(
            textwrap.dedent(
                """\
                [db]
                db_host = 127.0.0.1
                db_user = mail_proxy
                db_pass = frozen_fixture_pass
                db_name = mail_proxy
                db_port = 3306
                """
            ),
            encoding="utf-8",
        )
        self.db_sha = hashlib.sha256(self.db_conf.read_bytes()).hexdigest()
        self.snippet = self.workdir / "snippet.sh"
        self.snippet.write_text(_installer_mail_store_snippet(), encoding="utf-8")
        self.service_src = self.workdir / "mail-proxy.service"
        self.service_src.write_text(SERVICE.read_text(encoding="utf-8"), encoding="utf-8")
        self.systemd_target = self.workdir / "systemd" / "mail-proxy.service"
        self.systemd_target.parent.mkdir(parents=True)

    def close(self) -> None:
        self.tmp.cleanup()

    def run(self, body: str, *, expect_rc: int = 0, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env.update(
            {
                "CONFIG_DIR": str(self.config_dir),
                "MAIL_STORE_CONF": str(self.config_dir / "mail-store.conf"),
                "DB_CONF": str(self.db_conf),
                "SERVICE_FILE": str(self.service_src),
                "SYSTEMD_TARGET": str(self.systemd_target),
                "VENV_PATH": str(self.workdir / "venv"),
            }
        )
        if extra_env:
            env.update(extra_env)
        script = self.workdir / "run.sh"
        script.write_text(
            f"#!/usr/bin/env bash\nset -uo pipefail\nsource {self.snippet}\n{body}\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        proc = subprocess.run(
            [_bash(), str(script)],
            cwd=str(self.workdir),
            env=env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != expect_rc:
            raise AssertionError(
                f"expected rc {expect_rc}, got {proc.returncode}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        return proc

    def assert_db_unchanged(self) -> None:
        digest = hashlib.sha256(self.db_conf.read_bytes()).hexdigest()
        if digest != self.db_sha:
            raise AssertionError("db.conf must not be modified")


class TestMailStorePathModule(unittest.TestCase):
    def test_read_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "mail-store.conf"
            cfg = configparser.ConfigParser()
            cfg["mail"] = {"mail_store_path": "/srv/mail/store-a"}
            with conf.open("w", encoding="utf-8") as fh:
                cfg.write(fh)
            path, used_fallback = msp.load_mail_store_path(str(conf))
            self.assertEqual(path, "/srv/mail/store-a")
            self.assertFalse(used_fallback)

    def test_invalid_value_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "mail-store.conf"
            conf.write_text("[mail]\nmail_store_path = relative/path\n", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                msp.load_mail_store_path(str(conf))
            self.assertIn("[mail-store.conf]", str(ctx.exception))

    def test_missing_file_fallback_warning(self) -> None:
        logger = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.conf"
            path, used_fallback = msp.load_mail_store_path(str(missing), logger=logger)
            self.assertEqual(path, msp.DEFAULT_MAIL_STORE_PATH)
            self.assertTrue(used_fallback)
            logger.warning.assert_called_once()
            msg = logger.warning.call_args[0][0]
            self.assertIn("mail-store.conf", msg)

    def test_missing_key_fallback_warning(self) -> None:
        logger = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "mail-store.conf"
            conf.write_text("[mail]\n", encoding="utf-8")
            path, used_fallback = msp.load_mail_store_path(str(conf), logger=logger)
            self.assertEqual(path, msp.DEFAULT_MAIL_STORE_PATH)
            self.assertTrue(used_fallback)
            logger.warning.assert_called_once()


class TestInstallerMailStoreConfig(unittest.TestCase):
    def test_write_creates_file_mode_0644(self) -> None:
        h = BashHarness()
        try:
            proc = h.run(
                textwrap.dedent(
                    """\
                    DETECTED_MAIL_STORE_DIRS=("/srv/mail/primary")
                    write_mail_store_config
                    """
                )
            )
            conf = h.config_dir / "mail-store.conf"
            self.assertTrue(conf.is_file(), proc.stdout + proc.stderr)
            mode = stat.S_IMODE(conf.stat().st_mode)
            self.assertEqual(mode, 0o644)
            cfg = configparser.ConfigParser()
            cfg.read(conf, encoding="utf-8")
            self.assertEqual(cfg.get("mail", "mail_store_path"), "/srv/mail/primary")
            h.assert_db_unchanged()
        finally:
            h.close()

    def test_rerun_keeps_different_existing_and_warns(self) -> None:
        h = BashHarness()
        try:
            conf = h.config_dir / "mail-store.conf"
            conf.write_text("[mail]\nmail_store_path = /keep/existing\n", encoding="utf-8")
            proc = h.run(
                textwrap.dedent(
                    """\
                    DETECTED_MAIL_STORE_DIRS=("/new/detected")
                    write_mail_store_config
                    """
                )
            )
            combined = proc.stdout + proc.stderr
            self.assertIn("keeps existing mail_store_path=/keep/existing", combined)
            self.assertIn("/new/detected", combined)
            cfg = configparser.ConfigParser()
            cfg.read(conf, encoding="utf-8")
            self.assertEqual(cfg.get("mail", "mail_store_path"), "/keep/existing")
        finally:
            h.close()

    def test_systemd_unit_readwritepaths_from_config(self) -> None:
        h = BashHarness()
        try:
            conf = h.config_dir / "mail-store.conf"
            conf.write_text("[mail]\nmail_store_path = /custom/mail/node\n", encoding="utf-8")
            (h.workdir / "venv" / "bin").mkdir(parents=True)
            (h.workdir / "venv" / "bin" / "python3").write_text("# stub\n", encoding="utf-8")
            h.run("install_systemd_unit")
            unit = h.systemd_target.read_text(encoding="utf-8")
            self.assertIn(
                "ReadWritePaths=/var/log/mail-proxy /custom/mail/node /var/spool/mail-proxy",
                unit,
            )
            self.assertNotIn("__MAIL_PROXY_MAIL_STORE_PATH__", unit)
        finally:
            h.close()

    def test_injection_rejected_for_unit(self) -> None:
        h = BashHarness()
        try:
            conf = h.config_dir / "mail-store.conf"
            conf.write_text("[mail]\nmail_store_path = /bad path\n", encoding="utf-8")
            proc = subprocess.run(
                [
                    _bash(),
                    "-c",
                    textwrap.dedent(
                        f"""\
                        set -uo pipefail
                        source "{h.snippet}"
                        export CONFIG_DIR="{h.config_dir}"
                        export MAIL_STORE_CONF="{conf}"
                        export SERVICE_FILE="{h.service_src}"
                        export SYSTEMD_TARGET="{h.systemd_target}"
                        export VENV_PATH="{h.workdir / 'venv'}"
                        install_systemd_unit
                        """
                    ),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("injection rejected", proc.stderr + proc.stdout)
        finally:
            h.close()

    def test_db_conf_never_touched_during_provision(self) -> None:
        h = BashHarness()
        try:
            h.run(
                textwrap.dedent(
                    """\
                    DETECTED_MAIL_STORE_DIRS=("/srv/node")
                    write_mail_store_config
                    read_configured_mail_store_path
                    install_systemd_unit
                    """
                )
            )
            h.assert_db_unchanged()
        finally:
            h.close()


class TestInstallerMutation(unittest.TestCase):
    def test_missing_write_mail_store_config_makes_rerun_test_fail(self) -> None:
        lib_text = MAIL_STORE_CONFIG.read_text(encoding="utf-8")
        mutated = lib_text.replace("write_mail_store_config() {", "write_mail_store_config_removed() {", 1)
        self.assertNotEqual(lib_text, mutated)
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "mail-store-config.sh"
            lib.write_text(mutated, encoding="utf-8")
            script = Path(tmp) / "run.sh"
            script.write_text(
                textwrap.dedent(
                    f"""\
                    #!/usr/bin/env bash
                    set -uo pipefail
                    fatal() {{ echo "[FATAL] $*"; exit 1; }}
                    log_info() {{ :; }}
                    log_warn() {{ :; }}
                    log_ok() {{ :; }}
                    detect_mail_store_directories() {{ return 0; }}
                    normalize_mail_path() {{ printf '%s' "$1"; }}
                    DETECTED_MAIL_STORE_DIRS=("/x")
                    MAIL_STORE_CONF="{tmp}/mail-store.conf"
                    source {lib}
                    write_mail_store_config
                    """
                ),
                encoding="utf-8",
            )
            script.chmod(0o755)
            proc = subprocess.run([_bash(), str(script)], capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("write_mail_store_config", proc.stderr + proc.stdout)


if __name__ == "__main__":
    unittest.main()