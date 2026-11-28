#!/usr/bin/env python3
"""Issue #194 / DEV-43 — preserve DB credentials on installer re-runs."""

from __future__ import annotations

import shlex
import shutil
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "delta-transit-install.sh"
EXISTING_PASSWORD = "keep-this-byte-identical"
VALID_DB_CONF = f"[db]\ndb_pass = {EXISTING_PASSWORD}\n".encode()


def _combined(proc: subprocess.CompletedProcess[str]) -> str:
    return f"{proc.stdout}{proc.stderr}"


def _run_phase(
    tmp: Path,
    *,
    user_exists: bool,
    conf_exists: bool,
    supplied_password: str = "",
    query_fails: bool = False,
    conf_content: bytes = VALID_DB_CONF,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    config_dir = tmp / "config"
    config_dir.mkdir()
    db_conf = config_dir / "db.conf"
    if conf_exists:
        db_conf.write_bytes(conf_content)
    events = tmp / "events"
    supplied_password_literal = shlex.quote(supplied_password)
    existence_body = (
        "fatal 'simulated database-account lookup failure'"
        if query_fails
        else ("return 0" if user_exists else "return 1")
    )
    script = textwrap.dedent(
        f"""
        set +o histexpand
        set -euo pipefail
        cd "{ROOT}"
        source "./delta-transit-install.sh"
        PARAM_DB_PASS={supplied_password_literal}
        CONFIG_DIR="{config_dir}"
        DB_CONF="{db_conf}"
        DB_NAME="mail_proxy"
        DB_USER="mail_proxy"
        render_report() {{ :; }}
        ensure_mariadb_running() {{ :; }}
        database_user_exists() {{ {existence_body}; }}
        generate_db_password() {{
            [[ -n "$PARAM_DB_PASS" ]] && return 0
            echo generate_db_password >> "{events}"
            PARAM_DB_PASS="generated-first-install-password"
        }}
        create_database() {{ echo create_database >> "{events}"; }}
        create_database_user() {{ echo create_database_user >> "{events}"; }}
        import_schema() {{ echo "import_schema:$(resolve_db_pass)" >> "{events}"; }}
        write_db_config() {{
            echo write_db_config >> "{events}"
            printf '%s\\n' "$PARAM_DB_PASS" > "$DB_CONF"
        }}
        migrate_panel_auth() {{ echo "migrate_panel_auth:$(resolve_db_pass)" >> "{events}"; }}
        generate_crypto_key() {{ echo "generate_crypto_key:$(resolve_db_pass)" >> "{events}"; }}
        write_install_secrets() {{ echo write_install_secrets >> "{events}"; }}
        validate_db_connectivity() {{ echo validate_db_connectivity >> "{events}"; }}
        validate_change_me() {{ echo validate_change_me >> "{events}"; }}
        log_info() {{ :; }}
        log_ok() {{ :; }}
        log_error() {{ printf '%s\\n' "$*" >&2; }}
        phase_database
        printf 'STATE=%s\\n' "$DB_INSTALL_STATE"
        printf 'PASSWORD=%s\\n' "$PARAM_DB_PASS"
        printf 'RESOLVED_PASSWORD=%s\\n' "$(resolve_db_pass)"
        """
    )
    proc = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc, db_conf, events


class InstallerDbPasswordRerunBehaviorTests(unittest.TestCase):
    def test_case_1_existing_user_and_conf_preserves_both(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            proc, db_conf, events = _run_phase(
                Path(raw), user_exists=True, conf_exists=True
            )
            self.assertEqual(proc.returncode, 0, _combined(proc))
            self.assertIn("STATE=existing", proc.stdout)
            self.assertEqual(
                db_conf.read_bytes(),
                VALID_DB_CONF,
            )
            called = events.read_text(encoding="utf-8")
            self.assertNotIn("generate_db_password", called)
            self.assertNotIn("create_database", called)
            self.assertNotIn("create_database_user", called)
            self.assertNotIn("write_db_config", called)

    def test_case_2_existing_pair_with_param_db_pass_is_fatal(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            proc, db_conf, events = _run_phase(
                Path(raw),
                user_exists=True,
                conf_exists=True,
                supplied_password="must-not-apply",
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertIn("PARAM_DB_PASS cannot be used", _combined(proc))
            self.assertEqual(
                db_conf.read_bytes(),
                VALID_DB_CONF,
            )
            self.assertFalse(events.exists())

    def test_case_3_existing_user_without_conf_is_fatal_before_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            proc, db_conf, events = _run_phase(
                Path(raw), user_exists=True, conf_exists=False
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertIn("exists but", _combined(proc))
            self.assertIn("is missing", _combined(proc))
            self.assertFalse(db_conf.exists())
            self.assertFalse(events.exists())

    def test_case_4_existing_conf_without_user_is_fatal_before_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            proc, db_conf, events = _run_phase(
                Path(raw), user_exists=False, conf_exists=True
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertIn("exists but", _combined(proc))
            self.assertIn("is missing", _combined(proc))
            self.assertEqual(
                db_conf.read_bytes(),
                VALID_DB_CONF,
            )
            self.assertFalse(events.exists())

    def test_case_5_fresh_install_generates_password_and_config(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            proc, db_conf, events = _run_phase(
                Path(raw), user_exists=False, conf_exists=False
            )
            self.assertEqual(proc.returncode, 0, _combined(proc))
            self.assertIn("STATE=fresh", proc.stdout)
            self.assertIn("PASSWORD=generated-first-install-password", proc.stdout)
            self.assertEqual(
                db_conf.read_text(encoding="utf-8"),
                "generated-first-install-password\n",
            )
            called = events.read_text(encoding="utf-8")
            for name in (
                "generate_db_password",
                "create_database",
                "create_database_user",
                "write_db_config",
            ):
                self.assertIn(name, called)
            self.assertIn(
                "import_schema:generated-first-install-password",
                called,
            )

    def test_case_6_fresh_install_honors_supplied_password(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            proc, db_conf, events = _run_phase(
                Path(raw),
                user_exists=False,
                conf_exists=False,
                supplied_password="operator-first-install-password",
            )
            self.assertEqual(proc.returncode, 0, _combined(proc))
            self.assertIn("STATE=fresh", proc.stdout)
            self.assertIn(
                "PASSWORD=operator-first-install-password", proc.stdout
            )
            self.assertEqual(
                db_conf.read_text(encoding="utf-8"),
                "operator-first-install-password\n",
            )
            self.assertNotIn(
                "generate_db_password", events.read_text(encoding="utf-8")
            )
            self.assertIn(
                "import_schema:operator-first-install-password",
                events.read_text(encoding="utf-8"),
            )

    def test_case_7_existing_path_uses_old_password_for_later_work(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            proc, _, events = _run_phase(
                Path(raw), user_exists=True, conf_exists=True
            )
            self.assertEqual(proc.returncode, 0, _combined(proc))
            called = events.read_text(encoding="utf-8")
            for name in (
                "import_schema",
                "migrate_panel_auth",
                "generate_crypto_key",
            ):
                self.assertIn(f"{name}:{EXISTING_PASSWORD}", called)
            for name in (
                "write_install_secrets",
                "validate_db_connectivity",
                "validate_change_me",
            ):
                self.assertIn(name, called)
            self.assertIn("PASSWORD=\n", proc.stdout)
            self.assertIn(f"RESOLVED_PASSWORD={EXISTING_PASSWORD}", proc.stdout)

    def test_case_8_account_lookup_failure_is_fatal_before_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            proc, db_conf, events = _run_phase(
                Path(raw),
                user_exists=False,
                conf_exists=True,
                query_fails=True,
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertIn("simulated database-account lookup failure", _combined(proc))
            self.assertEqual(
                db_conf.read_bytes(),
                VALID_DB_CONF,
            )
            self.assertFalse(events.exists())

    def test_case_9_existing_user_conf_missing_password_is_fatal(self) -> None:
        content = b"[db]\ndb_user = mail_proxy\n"
        with tempfile.TemporaryDirectory() as raw:
            proc, db_conf, events = _run_phase(
                Path(raw),
                user_exists=True,
                conf_exists=True,
                conf_content=content,
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertIn("cannot be parsed or has no db.db_pass", _combined(proc))
            self.assertEqual(db_conf.read_bytes(), content)
            self.assertFalse(events.exists())

    def test_case_10_existing_user_conf_empty_password_is_fatal(self) -> None:
        content = b"[db]\ndb_pass =\n"
        with tempfile.TemporaryDirectory() as raw:
            proc, db_conf, events = _run_phase(
                Path(raw),
                user_exists=True,
                conf_exists=True,
                conf_content=content,
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertIn("has an empty db.db_pass", _combined(proc))
            self.assertEqual(db_conf.read_bytes(), content)
            self.assertFalse(events.exists())

    def test_case_11_existing_user_unparseable_conf_is_fatal(self) -> None:
        content = b"[db\nnot valid ini\n"
        with tempfile.TemporaryDirectory() as raw:
            proc, db_conf, events = _run_phase(
                Path(raw),
                user_exists=True,
                conf_exists=True,
                conf_content=content,
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertIn("cannot be parsed or has no db.db_pass", _combined(proc))
            self.assertEqual(db_conf.read_bytes(), content)
            self.assertFalse(events.exists())

    def test_case_12_import_failure_rerun_keeps_created_user_and_conf(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            config_dir = tmp / "config"
            config_dir.mkdir()
            db_conf = config_dir / "db.conf"
            user_marker = tmp / "user-exists"
            first_import_marker = tmp / "first-import-failed"
            events = tmp / "events"
            script = textwrap.dedent(
                f"""
                set +o histexpand
                set -euo pipefail
                cd "{ROOT}"
                source "./delta-transit-install.sh"
                CONFIG_DIR="{config_dir}"
                DB_CONF="{db_conf}"
                DB_NAME="mail_proxy"
                DB_USER="mail_proxy"
                render_report() {{ :; }}
                ensure_mariadb_running() {{ :; }}
                database_user_exists() {{ [[ -f "{user_marker}" ]]; }}
                generate_db_password() {{
                    PARAM_DB_PASS="interrupted-install-password"
                    echo generate_db_password >> "{events}"
                }}
                create_database() {{ echo create_database >> "{events}"; }}
                create_database_user() {{
                    echo ALTER_USER >> "{events}"
                    touch "{user_marker}"
                }}
                write_db_config() {{
                    echo write_db_config >> "{events}"
                    printf '[db]\\ndb_pass = %s\\n' "$PARAM_DB_PASS" > "$DB_CONF"
                }}
                import_schema() {{
                    echo import_schema >> "{events}"
                    if [[ ! -f "{first_import_marker}" ]]
                    then
                        touch "{first_import_marker}"
                        fatal "simulated schema import failure"
                    fi
                }}
                migrate_panel_auth() {{ echo migrate_panel_auth >> "{events}"; }}
                generate_crypto_key() {{ echo generate_crypto_key >> "{events}"; }}
                write_install_secrets() {{ echo write_install_secrets >> "{events}"; }}
                validate_db_connectivity() {{ echo validate_db_connectivity >> "{events}"; }}
                validate_change_me() {{ echo validate_change_me >> "{events}"; }}
                log_info() {{ :; }}
                log_ok() {{ :; }}
                log_error() {{ printf '%s\\n' "$*" >&2; }}

                set +e
                ( phase_database )
                first_rc=$?
                set -e
                [[ "$first_rc" -ne 0 ]]
                [[ -f "$DB_CONF" ]]
                [[ -f "{user_marker}" ]]
                PARAM_DB_PASS=""
                phase_database
                [[ "$DB_INSTALL_STATE" == "existing" ]]
                [[ "$(resolve_db_pass)" == "interrupted-install-password" ]]
                printf 'FIRST_RC=%s SECOND_STATE=%s\\n' "$first_rc" "$DB_INSTALL_STATE"
                """
            )
            proc = subprocess.run(
                ["bash", "-c", script],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, _combined(proc))
            self.assertIn("FIRST_RC=1 SECOND_STATE=existing", proc.stdout)
            self.assertEqual(
                db_conf.read_bytes(),
                b"[db]\ndb_pass = interrupted-install-password\n",
            )
            called = events.read_text(encoding="utf-8").splitlines()
            self.assertEqual(called.count("ALTER_USER"), 1)
            self.assertEqual(called.count("write_db_config"), 1)
            self.assertEqual(called.count("import_schema"), 2)


class InstallerDbPasswordRerunStaticTests(unittest.TestCase):
    def test_param_db_pass_has_no_environment_input_channel(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        self.assertIn('PARAM_DB_PASS=""', text)
        self.assertNotIn('PARAM_DB_PASS="${PARAM_DB_PASS:-}"', text)
        self.assertNotIn("export -n PARAM_DB_PASS", text)

    def test_fresh_db_config_is_written_before_schema_import(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        phase = text.split("phase_database() {", 1)[1].split("\n}", 1)[0]
        self.assertLess(phase.index("write_db_config"), phase.index("import_schema"))

    def test_existing_branch_does_not_call_credential_mutators(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        phase = text.split("phase_database() {", 1)[1].split("\n}", 1)[0]
        self.assertIn("determine_database_install_state", phase)
        self.assertEqual(phase.count('[[ "$DB_INSTALL_STATE" == "fresh" ]]'), 1)
        self.assertNotIn("ALTER USER", phase)

    def test_no_rotation_flag_or_option_added(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        for token in (
            "PARAM_ROTATE",
            "ROTATE_DB_PASSWORD",
            "--rotate-db",
            "DB_PASSWORD_ROTATION",
        ):
            self.assertNotIn(token, text)


def _temp_mariadb_tools() -> tuple[str, str, str] | None:
    install = shutil.which("mariadb-install-db") or shutil.which("mysql_install_db")
    server = shutil.which("mariadbd") or shutil.which("mysqld")
    client = shutil.which("mariadb") or shutil.which("mysql")
    if install and server and client:
        return install, server, client
    return None


@unittest.skipUnless(
    _temp_mariadb_tools(),
    "temporary MariaDB server binaries are not available",
)
class InstallerDbPasswordRerunTempMariaDbTests(unittest.TestCase):
    def test_database_user_exists_against_isolated_temp_server(self) -> None:
        install, server, client = _temp_mariadb_tools() or ("", "", "")
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            datadir = tmp / "data"
            socket = tmp / "mariadb.sock"
            pid_file = tmp / "mariadb.pid"
            log_file = tmp / "mariadb.log"
            init = subprocess.run(
                [
                    install,
                    f"--datadir={datadir}",
                    "--auth-root-authentication-method=normal",
                    "--skip-test-db",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(init.returncode, 0, _combined(init))
            daemon = subprocess.Popen(
                [
                    server,
                    "--no-defaults",
                    f"--datadir={datadir}",
                    f"--socket={socket}",
                    f"--pid-file={pid_file}",
                    f"--log-error={log_file}",
                    "--skip-networking",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                for _ in range(100):
                    ping = subprocess.run(
                        [
                            client,
                            "--no-defaults",
                            f"--socket={socket}",
                            "-uroot",
                            "-e",
                            "SELECT 1",
                        ],
                        capture_output=True,
                        check=False,
                    )
                    if ping.returncode == 0:
                        break
                    if daemon.poll() is not None:
                        self.fail(log_file.read_text(encoding="utf-8", errors="replace"))
                    time.sleep(0.05)
                else:
                    self.fail("temporary MariaDB did not become ready")

                query_script = textwrap.dedent(
                    f"""
                    set -euo pipefail
                    cd "{ROOT}"
                    source "./delta-transit-install.sh"
                    DB_USER="issue194_temp"
                    render_report() {{ :; }}
                    mysql_root_client() {{
                        "{client}" --no-defaults --socket="{socket}" -uroot "$@"
                    }}
                    if database_user_exists; then echo PRESENT; else echo ABSENT; fi
                    """
                )
                before = subprocess.run(
                    ["bash", "-c", query_script],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(before.returncode, 0, _combined(before))
                self.assertEqual(before.stdout.strip(), "ABSENT")
                subprocess.run(
                    [
                        client,
                        "--no-defaults",
                        f"--socket={socket}",
                        "-uroot",
                    ],
                    input=(
                        "CREATE USER 'issue194_temp'@'localhost' "
                        "IDENTIFIED BY 'temp-only';\n"
                    ),
                    check=True,
                    capture_output=True,
                    text=True,
                )
                after = subprocess.run(
                    ["bash", "-c", query_script],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(after.returncode, 0, _combined(after))
                self.assertEqual(after.stdout.strip(), "PRESENT")

                db_conf = tmp / "db.conf"
                db_conf.write_text(
                    "[db]\ndb_pass = temp-only\n",
                    encoding="utf-8",
                )
                state_script = query_script.replace(
                    "if database_user_exists; then echo PRESENT; else echo ABSENT; fi",
                    textwrap.dedent(
                        f"""
                        DB_CONF="{db_conf}"
                        PARAM_DB_PASS=""
                        log_info() {{ :; }}
                        determine_database_install_state
                        [[ "$DB_INSTALL_STATE" == "existing" ]]
                        [[ "$(resolve_db_pass)" == "temp-only" ]]
                        [[ -z "$PARAM_DB_PASS" ]]
                        echo "STATE=existing RESOLVED_MATCH=yes PARAM_INPUT=empty"
                        """
                    ).strip(),
                )
                state = subprocess.run(
                    ["bash", "-c", state_script],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(state.returncode, 0, _combined(state))
                self.assertEqual(
                    state.stdout.strip(),
                    "STATE=existing RESOLVED_MATCH=yes PARAM_INPUT=empty",
                )
            finally:
                subprocess.run(
                    [
                        client,
                        "--no-defaults",
                        f"--socket={socket}",
                        "-uroot",
                        "-e",
                        "SHUTDOWN",
                    ],
                    capture_output=True,
                    check=False,
                )
                try:
                    daemon.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    daemon.terminate()
                    daemon.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
