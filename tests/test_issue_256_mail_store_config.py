#!/usr/bin/env python3
"""Issue #256 — mail-store.conf, daemon resolver, systemd ReadWritePaths."""

from __future__ import annotations

import configparser
import hashlib
import os
import re
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parent.parent
INSTALLER = _REPO / "delta-transit-install.sh"
SERVICE = _REPO / "mail-proxy.service"
MAIL_STORE_DETECT = _REPO / "scripts" / "mail-store-detect.sh"
MAIL_STORE_CONFIG = _REPO / "scripts" / "mail-store-config.sh"
MAIL_STORE_PATH_PY = _REPO / "mail_store_path.py"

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


def _installer_mail_store_snippet(*, extra_functions: tuple[str, ...] = ()) -> str:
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
    for name in ("install_systemd_unit", *extra_functions):
        parts.append(f"{name}() {{\n{_named_function_body(inst, name)}\n}}")
    parts.extend(
        [
            'SERVICE_FILE="${SERVICE_FILE:-./mail-proxy.service}"',
            'SYSTEMD_TARGET="${SYSTEMD_TARGET:-/etc/systemd/system/mail-proxy.service}"',
            'VENV_PATH="${VENV_PATH:-/opt/delta-transit/venv}"',
        ]
    )
    return "\n".join(parts) + "\n"


def _run_cli_check_unit(path: str, *, env: dict | None = None) -> subprocess.CompletedProcess[str]:
    run_env = os.environ.copy()
    if env:
        run_env.update(env)
    return subprocess.run(
        [sys.executable, str(MAIL_STORE_PATH_PY), "check-unit", path],
        capture_output=True,
        text=True,
        env=run_env,
    )


def _bash_reject(path: str, *, env: dict | None = None) -> subprocess.CompletedProcess[str]:
    script = textwrap.dedent(
        f"""\
        #!/usr/bin/env bash
        set -uo pipefail
        fatal() {{ echo "$*"; exit 1; }}
        source "{MAIL_STORE_CONFIG.resolve()}"
        reject_mail_store_path_for_unit "$1"
        """
    )
    with tempfile.TemporaryDirectory() as tmp:
        runner = Path(tmp) / "run.sh"
        runner.write_text(script, encoding="utf-8")
        runner.chmod(0o755)
        run_env = os.environ.copy()
        run_env["MAIL_STORE_PATH_PY"] = str(MAIL_STORE_PATH_PY)
        if env:
            run_env.update(env)
        return subprocess.run(
            [_bash(), str(runner), path],
            capture_output=True,
            text=True,
            env=run_env,
        )


class BashHarness:
    def __init__(self, *, snippet: str | None = None) -> None:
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
        self.snippet.write_text(
            snippet if snippet is not None else _installer_mail_store_snippet(),
            encoding="utf-8",
        )
        self.service_src = self.workdir / "mail-proxy.service"
        self.service_src.write_text(SERVICE.read_text(encoding="utf-8"), encoding="utf-8")
        self.systemd_target = self.workdir / "systemd" / "mail-proxy.service"
        self.systemd_target.parent.mkdir(parents=True)

    def close(self) -> None:
        self.tmp.cleanup()

    def env_base(self) -> dict[str, str]:
        return {
            "CONFIG_DIR": str(self.config_dir),
            "MAIL_STORE_CONF": str(self.config_dir / "mail-store.conf"),
            "DB_CONF": str(self.db_conf),
            "SERVICE_FILE": str(self.service_src),
            "SYSTEMD_TARGET": str(self.systemd_target),
            "VENV_PATH": str(self.workdir / "venv"),
            "MAIL_STORE_PATH_PY": str(MAIL_STORE_PATH_PY),
        }

    def run(self, body: str, *, expect_rc: int = 0, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env.update(self.env_base())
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


_UNIT_ACCEPTED = (
    "/var/vmail/vmail1",
    "/srv/mail/store-a",
    "/data/mail.1/x_y@z+1",
)

_UNIT_REJECTED: tuple[tuple[str, str], ...] = (
    ("|", "pipe character"),
    ("&", "ampersand"),
    ("\\", "backslash"),
    ("%", "percent"),
    ("$", "dollar sign"),
    ('"', "quote"),
    ("'", "quote"),
    ("`", "backtick"),
    (" ", "space"),
    ("\t", "tab"),
    ("\n", "newline"),
    ("/var/../vmail", ".."),
    ("/var//vmail", "//"),
    ("/var/vmail/", "trailing slash"),
    ("/", "must not be /"),
    ("var/vmail", "absolute"),
    ("", "empty"),
    ("/var/почта", "non-ASCII"),
)


class TestUnitPathValidation(unittest.TestCase):
    def test_accepted_paths_python_and_cli(self) -> None:
        for path in _UNIT_ACCEPTED:
            with self.subTest(path=path):
                self.assertEqual(msp.validate_mail_store_path_for_unit(path), path)
                proc = _run_cli_check_unit(path)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                bash_proc = _bash_reject(path)
                self.assertEqual(bash_proc.returncode, 0, bash_proc.stdout + bash_proc.stderr)

    def test_rejected_paths_specific_messages(self) -> None:
        for needle, label in _UNIT_REJECTED:
            with self.subTest(label=label, needle=repr(needle)):
                if needle == "":
                    sample = ""
                elif needle in (" ", "\t", "\n"):
                    sample = f"/bad{needle}path"
                elif needle in ("/", "/var/vmail/"):
                    sample = needle
                elif needle == "var/vmail":
                    sample = "var/vmail"
                else:
                    sample = f"/var/mail{needle}node"
                with self.assertRaises(ValueError) as ctx:
                    msp.validate_mail_store_path_for_unit(sample)
                py_msg = str(ctx.exception)
                proc = _run_cli_check_unit(sample)
                self.assertEqual(proc.returncode, 2, proc.stdout)
                self.assertEqual(proc.stderr.strip(), py_msg)
                bash_proc = _bash_reject(sample)
                self.assertEqual(bash_proc.returncode, 1)
                self.assertIn(py_msg, bash_proc.stdout)


class TestInstallerPhaseOrder(unittest.TestCase):
    def test_write_before_install_systemd_in_source(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        write_line = None
        install_line = None
        for index, line in enumerate(text.splitlines(), start=1):
            if "write_mail_store_config" in line and write_line is None:
                write_line = index
            if line.strip() == "install_systemd_unit() {" and install_line is None:
                install_line = index
        self.assertIsNotNone(write_line)
        self.assertIsNotNone(install_line)
        self.assertLess(write_line, install_line)

    def test_run_all_orders_users_groups_before_systemd(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        ug = text.index("phase_users_groups")
        sd = text.index("phase_systemd()")
        self.assertLess(ug, sd)
        run_all = text[text.index("run_all_phases()") :]
        self.assertLess(run_all.index("phase_users_groups"), run_all.index("phase_systemd"))


class TestRequiredFilesInventory(unittest.TestCase):
    def test_mail_store_scripts_not_in_required_files(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        match = re.search(r"REQUIRED_FILES=\(\n(?P<b>.*?)\n\)", text, re.S)
        self.assertIsNotNone(match)
        required = match.group("b")
        self.assertNotIn("mail-store-detect.sh", required)
        self.assertNotIn("mail-store-config.sh", required)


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

    def test_missing_key_fallback_warning(self) -> None:
        logger = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "mail-store.conf"
            conf.write_text("[mail]\n", encoding="utf-8")
            path, used_fallback = msp.load_mail_store_path(str(conf), logger=logger)
            self.assertEqual(path, msp.DEFAULT_MAIL_STORE_PATH)
            self.assertTrue(used_fallback)


class TestInstallerMailStoreConfig(unittest.TestCase):
    def test_write_creates_file_mode_0644(self) -> None:
        h = BashHarness()
        try:
            h.run(
                "DETECTED_MAIL_STORE_DIRS=(\"/srv/mail/primary\")\nwrite_mail_store_config\n"
            )
            conf = h.config_dir / "mail-store.conf"
            self.assertTrue(conf.is_file())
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
                "DETECTED_MAIL_STORE_DIRS=(\"/new/detected\")\nwrite_mail_store_config\n"
            )
            combined = proc.stdout + proc.stderr
            self.assertIn("keeps existing mail_store_path=/keep/existing", combined)
            cfg = configparser.ConfigParser()
            cfg.read(conf, encoding="utf-8")
            self.assertEqual(cfg.get("mail", "mail_store_path"), "/keep/existing")
        finally:
            h.close()

    def test_provision_empty_or_missing_section_writes_detected(self) -> None:
        h = BashHarness()
        try:
            conf = h.config_dir / "mail-store.conf"
            conf.write_text("", encoding="utf-8")
            os.utime(conf, (1000, 1000))
            old_mtime = conf.stat().st_mtime
            h.run(
                "DETECTED_MAIL_STORE_DIRS=(\"/srv/fresh\")\nwrite_mail_store_config\n"
            )
            cfg = configparser.ConfigParser()
            cfg.read(conf, encoding="utf-8")
            self.assertEqual(cfg.get("mail", "mail_store_path"), "/srv/fresh")
            self.assertGreater(conf.stat().st_mtime, old_mtime)
        finally:
            h.close()

    def test_quoted_value_and_unchanged_mtime_when_matches(self) -> None:
        h = BashHarness()
        try:
            conf = h.config_dir / "mail-store.conf"
            conf.write_text('[mail]\nmail_store_path = "/srv/same"\n', encoding="utf-8")
            before = conf.read_bytes()
            mtime_before = conf.stat().st_mtime_ns
            time.sleep(0.02)
            h.run("DETECTED_MAIL_STORE_DIRS=(\"/srv/same\")\nwrite_mail_store_config\n")
            self.assertEqual(conf.read_bytes(), before)
            self.assertEqual(conf.stat().st_mtime_ns, mtime_before)
        finally:
            h.close()

    def test_invalid_existing_value_fails_orderly(self) -> None:
        h = BashHarness()
        try:
            conf = h.config_dir / "mail-store.conf"
            conf.write_text("[mail]\nmail_store_path = relative/bad\n", encoding="utf-8")
            with self.assertRaises(AssertionError) as ctx:
                h.run(
                    "DETECTED_MAIL_STORE_DIRS=(\"/srv/ok\")\nwrite_mail_store_config\n",
                    expect_rc=0,
                )
            combined = str(ctx.exception)
            self.assertIn("invalid existing", combined.lower())
        finally:
            h.close()

    def test_hostile_config_blocks_install_unit(self) -> None:
        for hostile, fragment in (("|", "pipe"), ("&", "ampersand"), ("%", "percent")):
            with self.subTest(hostile=hostile):
                h = BashHarness()
                try:
                    conf = h.config_dir / "mail-store.conf"
                    conf.write_text(
                        f"[mail]\nmail_store_path = /bad{hostile}path\n",
                        encoding="utf-8",
                    )
                    (h.workdir / "venv" / "bin").mkdir(parents=True)
                    (h.workdir / "venv" / "bin" / "python3").write_text("# stub\n", encoding="utf-8")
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
                                export MAIL_STORE_PATH_PY="{MAIL_STORE_PATH_PY}"
                                install_systemd_unit
                                """
                            ),
                        ],
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                    self.assertIn(fragment, proc.stdout + proc.stderr)
                    self.assertFalse(h.systemd_target.exists())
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
        finally:
            h.close()

    def test_verify_unit_paths_mismatch_and_match(self) -> None:
        snippet = _installer_mail_store_snippet(extra_functions=("verify_unit_paths",))
        h = BashHarness(snippet=snippet)
        try:
            conf = h.config_dir / "mail-store.conf"
            conf.write_text("[mail]\nmail_store_path = /right/path\n", encoding="utf-8")
            (h.workdir / "venv" / "bin").mkdir(parents=True)
            (h.workdir / "venv" / "bin" / "python3").write_text("# stub\n", encoding="utf-8")
            h.run("install_systemd_unit\nverify_unit_paths\n")
            unit = h.systemd_target.read_text(encoding="utf-8")
            unit = unit.replace(
                "ReadWritePaths=/var/log/mail-proxy /right/path /var/spool/mail-proxy",
                "ReadWritePaths=/var/log/mail-proxy /wrong/path /var/spool/mail-proxy",
            )
            h.systemd_target.write_text(unit, encoding="utf-8")
            with self.assertRaises(AssertionError) as ctx:
                h.run("verify_unit_paths\n", expect_rc=0)
            self.assertIn("ReadWritePaths mail store path mismatch", str(ctx.exception))
        finally:
            h.close()

    def test_db_conf_never_touched_during_provision(self) -> None:
        h = BashHarness()
        try:
            (h.workdir / "venv" / "bin").mkdir(parents=True)
            (h.workdir / "venv" / "bin" / "python3").write_text("# stub\n", encoding="utf-8")
            h.run(
                textwrap.dedent(
                    """\
                    DETECTED_MAIL_STORE_DIRS=("/srv/node")
                    write_mail_store_config
                    install_systemd_unit
                    """
                )
            )
            h.assert_db_unchanged()
        finally:
            h.close()


class TestInstallerMutation(unittest.TestCase):
    def test_mutation_overwrite_proves_keep_test(self) -> None:
        src = MAIL_STORE_PATH_PY.read_text(encoding="utf-8")
        old = (
            "    print(\n"
            "        f'[WARN] mail-store.conf keeps existing mail_store_path={raw} '\n"
            "        f'(newly detected: {detected})',\n"
            "        file=sys.stderr,\n"
            "    )\n"
            "    return 'kept'"
        )
        new = (
            "    _atomic_write_mail_store_conf(conf_file, detected)\n"
            "    return 'kept'"
        )
        mutated = src.replace(old, new, 1)
        self.assertNotEqual(src, mutated)
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp) / "mail_store_path.py"
            mod.write_text(mutated, encoding="utf-8")
            conf = Path(tmp) / "mail-store.conf"
            conf.write_text("[mail]\nmail_store_path = /keep/existing\n", encoding="utf-8")
            env = os.environ.copy()
            env["PYTHONPATH"] = str(tmp)
            proc = subprocess.run(
                [sys.executable, str(mod), "provision", "--conf", str(conf), "--detected", "/new/detected"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            cfg = configparser.ConfigParser()
            cfg.read(conf, encoding="utf-8")
            self.assertEqual(cfg.get("mail", "mail_store_path"), "/new/detected")

    def test_mutation_allowlist_percent_accepts_hostile(self) -> None:
        src = MAIL_STORE_PATH_PY.read_text(encoding="utf-8")
        mutated = src.replace(
            "if '%' in path:\n        raise ValueError(\n            "
            "'mail store path for systemd unit must not contain percent (%)'\n        )",
            "if False and '%' in path:\n        raise ValueError('percent')",
        ).replace(
            r"r'^/[A-Za-z0-9._@+:,/-]+$'",
            r"r'^/[A-Za-z0-9._@+:,/%-]+$'",
        )
        proc = _run_cli_check_unit("/bad%path")
        self.assertEqual(proc.returncode, 2)
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
            fh.write(mutated)
            mod_path = fh.name
        try:
            proc2 = subprocess.run(
                [sys.executable, mod_path, "check-unit", "/bad%path"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
        finally:
            os.unlink(mod_path)

    def test_mutation_no_reject_allows_bad_unit_write(self) -> None:
        inst = INSTALLER.read_text(encoding="utf-8")
        body = _named_function_body(inst, "install_systemd_unit")
        mutated_body = body.replace(
            "reject_mail_store_path_for_unit \"$mail_store_path\"\n\n", ""
        )
        snippet = _installer_mail_store_snippet().replace(
            f"install_systemd_unit() {{\n{_named_function_body(inst, 'install_systemd_unit')}\n}}",
            f"install_systemd_unit() {{\n{mutated_body}\n}}",
        )
        h = BashHarness(snippet=snippet)
        try:
            conf = h.config_dir / "mail-store.conf"
            conf.write_text("[mail]\nmail_store_path = /bad%path\n", encoding="utf-8")
            (h.workdir / "venv" / "bin").mkdir(parents=True)
            (h.workdir / "venv" / "bin" / "python3").write_text("# stub\n", encoding="utf-8")
            proc = subprocess.run(
                [
                    _bash(),
                    "-c",
                    textwrap.dedent(
                        f"""\
                        set -uo pipefail
                        source "{h.snippet}"
                        {''.join(f'export {k}="{v}"\n' for k, v in h.env_base().items())}
                        install_systemd_unit
                        """
                    ),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            unit = h.systemd_target.read_text(encoding="utf-8")
            self.assertIn("/bad%path", unit)
        finally:
            h.close()


if __name__ == "__main__":
    unittest.main()
