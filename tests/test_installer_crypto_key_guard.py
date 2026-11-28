#!/usr/bin/env python3
"""Issue #192 / DEV-49 — refuse silent crypto.key creation when DB has ciphertext."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "delta-transit-install.sh"
SCHEMA = ROOT / "schema.sql"

_FORBIDDEN_ARGV = (
    re.compile(r'-p"\$\{db_pass\}"'),
    re.compile(r'-p"\$\{PARAM_DB_PASS\}"'),
    re.compile(r"-p\$\{db_pass\}"),
    re.compile(r"-p\$\{PARAM_DB_PASS\}"),
    re.compile(r"mysql[^\n]*--password="),
    re.compile(r"mariadb[^\n]*--password="),
)

_BYPASS_PATTERNS = (
    re.compile(r"PARAM_.*CRYPTO"),
    re.compile(r"DELTA_.*REPLACE"),
    re.compile(r"CRYPTO_KEY_FORCE"),
    re.compile(r"SKIP_CRYPTO"),
)


def _bash() -> str:
    override = os.environ.get("DELTA_TEST_BASH", "").strip()
    return override or "bash"


def _read_installer() -> str:
    return INSTALLER.read_text(encoding="utf-8")


def _named_function_body(text: str, name: str) -> str:
    pattern = rf"(?m)^{re.escape(name)}\(\) \{{\n(?P<body>.*?)\n\}}"
    found = re.search(pattern, text, re.S)
    if not found:
        raise AssertionError(f"function {name} not found")
    return found.group("body")


def _shim_mysql(tmp: Path, argv_log: Path) -> Path:
    shim = tmp / "mysql"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        "saved=(\"$@\")\n"
        "sql=\"\"\n"
        "for ((i=0; i<${#saved[@]}; i++)); do\n"
        '  if [[ "${saved[i]}" == "-e" ]]; then sql="${saved[i+1]}"; break; fi\n'
        "done\n"
        'if [[ -z "$sql" ]]; then sql="$(cat)"; fi\n'
        f'printf "%s\\0" "${{saved[@]}}" >> "{argv_log}"\n'
        f'printf "\\nSQL:%s\\n---\\n" "$sql" >> "{argv_log}"\n'
        'if [[ "${MYSQL_SHIM_EXIT:-0}" != "0" ]]; then exit "${MYSQL_SHIM_EXIT}"; fi\n'
        'if [[ "$sql" == *"password_enc"* ]]; then\n'
        '  echo "${MYSQL_SHIM_COUNTS:-0 0 0 0}"\n'
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim


def _run_generate(
    tmp: Path,
    *,
    key_exists: bool = False,
    key_content: str = "EXISTING-KEY-MATERIAL\n",
    counts: str = "0 0 0 0",
    shim_exit: str = "0",
    tty: bool | None = None,
    stdin_data: str | None = None,
    extra_bash: str = "",
    db_pass: str = "shim-db-pass-secret",
) -> subprocess.CompletedProcess[str]:
    argv_log = tmp / "argv.log"
    _shim_mysql(tmp, argv_log)
    cfg = tmp / "cfg"
    cfg.mkdir(exist_ok=True)
    key_path = cfg / "crypto.key"
    if key_exists:
        key_path.write_text(key_content, encoding="utf-8")
        key_path.chmod(0o600)

    tty_override = ""
    if tty is True:
        tty_override = "installer_has_tty() { return 0; }\n"
    elif tty is False:
        tty_override = "installer_has_tty() { return 1; }\n"

    script = textwrap.dedent(
        f"""
        set +o histexpand
        set -euo pipefail
        cd "{ROOT}"
        source "./delta-transit-install.sh"
        CRYPTO_KEY="{key_path}"
        CONFIG_DIR="{cfg}"
        DB_NAME="mail_proxy_shim_crypto"
        DB_USER="mail_proxy"
        PARAM_DB_PASS="{db_pass}"
        GROUP_CRYPTO="mail-proxy-crypto-test"
        MYSQL_SHIM_COUNTS="{counts}"
        MYSQL_SHIM_EXIT="{shim_exit}"
        log_info() {{ :; }}
        log_ok() {{ :; }}
        log_warn() {{ echo "[WARN] $*" >&2; }}
        render_report() {{ :; }}
        register_tmpfile() {{ :; }}
        install_traps() {{ :; }}
        chown() {{ :; }}
        {tty_override}
        {extra_bash}
        generate_crypto_key
        """
    )
    env = {
        **os.environ,
        "PATH": f"{tmp}:{os.environ.get('PATH', '')}",
        "MYSQL_SHIM_COUNTS": counts,
        "MYSQL_SHIM_EXIT": shim_exit,
    }
    return subprocess.run(
        [_bash(), "-c", script],
        env=env,
        input=stdin_data,
        capture_output=True,
        text=True,
        check=False,
    )


def _combined(proc: subprocess.CompletedProcess[str]) -> str:
    return f"{proc.stdout}{proc.stderr}"


def _argv_blob(tmp: Path) -> str:
    path = tmp / "argv.log"
    if not path.is_file():
        return ""
    return path.read_bytes().decode("utf-8", "replace")


def _mariadb_root_ok() -> bool:
    try:
        proc = subprocess.run(
            ["sudo", "-n", "mysql", "-u", "root", "-e", "SELECT 1"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


class CryptoKeyGuardStaticTests(unittest.TestCase):
    def test_schema_ciphertext_columns(self) -> None:
        schema = SCHEMA.read_text(encoding="utf-8")
        self.assertRegex(schema, r"password_enc\s+TEXT")
        self.assertRegex(schema, r"client_secret_enc\s+TEXT")
        self.assertIn("CREATE TABLE IF NOT EXISTS external_accounts", schema)
        self.assertIn("CREATE TABLE IF NOT EXISTS oauth_tokens", schema)
        self.assertRegex(schema, r"access_token_enc\s+TEXT")
        self.assertRegex(schema, r"refresh_token_enc\s+TEXT")
        self.assertNotIn("oauth_tokens.client_secret_enc", schema)
        # client_secret_enc lives on external_accounts, not oauth_tokens
        ext = schema.split("CREATE TABLE IF NOT EXISTS oauth_tokens", 1)[0]
        self.assertIn("client_secret_enc", ext)

    def test_generate_crypto_key_existing_file_chmod_chown_only(self) -> None:
        body = _named_function_body(_read_installer(), "generate_crypto_key")
        prefix, _, rest = body.partition("fi")
        self.assertIn('[[ -f "$CRYPTO_KEY" ]]', prefix)
        self.assertIn('chmod 0640 "$CRYPTO_KEY"', prefix)
        self.assertIn('chown root:"$GROUP_CRYPTO" "$CRYPTO_KEY"', prefix)
        self.assertNotIn("token_hex", prefix)
        self.assertNotIn("count_encrypted_ciphertext_rows", prefix)
        self.assertIn("count_encrypted_ciphertext_rows", rest)
        self.assertIn("token_hex", rest)
        self.assertLess(
            rest.find("count_encrypted_ciphertext_rows"),
            rest.find("token_hex"),
        )

    def test_count_query_uses_mail_proxy_client_and_real_columns(self) -> None:
        body = _named_function_body(_read_installer(), "count_encrypted_ciphertext_rows")
        self.assertIn("mysql_mail_proxy_client", body)
        self.assertNotIn("mysql_mail_proxy_client_from_conf", body)
        self.assertNotRegex(body, r"\s-p")
        self.assertIn("external_accounts WHERE password_enc IS NOT NULL AND password_enc <> ''", body)
        self.assertIn(
            "external_accounts WHERE client_secret_enc IS NOT NULL AND client_secret_enc <> ''",
            body,
        )
        self.assertIn(
            "oauth_tokens WHERE access_token_enc IS NOT NULL AND access_token_enc <> ''",
            body,
        )
        self.assertIn(
            "oauth_tokens WHERE refresh_token_enc IS NOT NULL AND refresh_token_enc <> ''",
            body,
        )
        self.assertNotIn("oauth_tokens WHERE client_secret_enc", body)

    def test_ask_helper_strips_only_trailing_cr_and_requires_exact_word(self) -> None:
        body = _named_function_body(_read_installer(), "ask_crypto_key_replace_confirmation")
        self.assertIn("IFS= read -r word", body)
        self.assertIn('word="${word%$\'\\r\'}"', body)
        self.assertIn('[[ "$word" != "REPLACE-KEY" ]]', body)
        self.assertNotIn("tr -d", body)
        self.assertNotIn(",,", body)  # no ${word,,} case-fold

    def test_missing_key_path_uses_tty_helper_and_fatal_without_bypass(self) -> None:
        body = _named_function_body(_read_installer(), "generate_crypto_key")
        self.assertIn("installer_has_tty", body)
        self.assertIn("ask_crypto_key_replace_confirmation", body)
        self.assertIn("refusing to create crypto.key", body)
        text = _read_installer()
        for pattern in _BYPASS_PATTERNS:
            self.assertIsNone(
                pattern.search(text),
                f"bypass pattern present: {pattern.pattern}",
            )
        for pattern in _FORBIDDEN_ARGV:
            self.assertIsNone(pattern.search(body))

    def test_phase_database_still_calls_generate_crypto_key(self) -> None:
        body = _named_function_body(_read_installer(), "phase_database")
        self.assertIn("generate_crypto_key", body)


class CryptoKeyGuardShimTests(unittest.TestCase):
    _PASS = "shim-db-pass-secret"

    def test_existing_key_content_unchanged_and_no_mysql(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            content = "KEEP-ME-UNCHANGED-abcdef\n"
            proc = _run_generate(
                tmp,
                key_exists=True,
                key_content=content,
                counts="9 9 9 9",
                shim_exit="1",
                tty=False,
            )
            self.assertEqual(proc.returncode, 0, _combined(proc))
            key = tmp / "cfg" / "crypto.key"
            self.assertEqual(key.read_text(encoding="utf-8"), content)
            self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o640)
            self.assertEqual(_argv_blob(tmp), "")

    def test_missing_key_zero_ciphertext_creates_without_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = _run_generate(
                tmp,
                counts="0 0 0 0",
                tty=False,
                stdin_data="",
            )
            self.assertEqual(proc.returncode, 0, _combined(proc))
            key = tmp / "cfg" / "crypto.key"
            self.assertTrue(key.is_file())
            hex_key = key.read_text(encoding="utf-8").strip()
            self.assertEqual(len(hex_key), 64)
            self.assertRegex(hex_key, r"^[0-9a-f]+$")
            self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o640)
            blob = _argv_blob(tmp)
            self.assertIn("password_enc", blob)
            self.assertNotIn(self._PASS, blob)
            self.assertNotIn("-p", blob.replace("---", ""))
            self.assertNotIn("Type REPLACE-KEY", proc.stderr)
            self.assertNotIn("Type REPLACE-KEY", proc.stdout)

    def test_missing_key_encrypted_no_tty_fatal_no_key(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = _run_generate(
                tmp,
                counts="1 0 0 0",
                tty=False,
                stdin_data="REPLACE-KEY\n",
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertFalse((tmp / "cfg" / "crypto.key").exists())
            err = _combined(proc)
            self.assertIn("external_accounts.password_enc: 1", err)
            self.assertIn("unreadable", err)
            self.assertIn("To restore the previous key", err)
            self.assertIn("Non-interactive run", err)
            self.assertNotIn(self._PASS, _argv_blob(tmp))

    def test_env_flag_does_not_bypass_no_tty(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = _run_generate(
                tmp,
                counts="0 2 0 0",
                tty=False,
                extra_bash=textwrap.dedent(
                    """
                    PARAM_REPLACE_KEY="REPLACE-KEY"
                    CRYPTO_KEY_FORCE="1"
                    DELTA_REPLACE_KEY="1"
                    """
                ),
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertFalse((tmp / "cfg" / "crypto.key").exists())

    def test_missing_key_encrypted_tty_wrong_word_fatal_no_key(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = _run_generate(
                tmp,
                counts="0 0 1 0",
                tty=True,
                stdin_data="yes\n",
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertFalse((tmp / "cfg" / "crypto.key").exists())
            err = _combined(proc)
            self.assertIn("Confirmation word not accepted", err)
            self.assertIn("external_accounts.password_enc: 0", err)
            self.assertIn("oauth_tokens.access_token_enc: 1", err)

    def test_missing_key_encrypted_tty_empty_fatal_no_key(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = _run_generate(
                tmp,
                counts="0 0 0 4",
                tty=True,
                stdin_data="\n",
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertFalse((tmp / "cfg" / "crypto.key").exists())

    def test_missing_key_encrypted_tty_wrong_case_fatal_no_key(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = _run_generate(
                tmp,
                counts="1 1 1 1",
                tty=True,
                stdin_data="replace-key\n",
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertFalse((tmp / "cfg" / "crypto.key").exists())

    def test_missing_key_encrypted_tty_trailing_space_fatal_no_key(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = _run_generate(
                tmp,
                counts="1 0 0 0",
                tty=True,
                stdin_data="REPLACE-KEY \n",
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertFalse((tmp / "cfg" / "crypto.key").exists())

    def test_missing_key_encrypted_tty_exact_word_creates_key(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = _run_generate(
                tmp,
                counts="3 1 2 1",
                tty=True,
                stdin_data="REPLACE-KEY\n",
            )
            self.assertEqual(proc.returncode, 0, _combined(proc))
            key = tmp / "cfg" / "crypto.key"
            self.assertTrue(key.is_file())
            self.assertEqual(len(key.read_text(encoding="utf-8").strip()), 64)
            err = _combined(proc)
            self.assertIn("external_accounts.password_enc: 3", err)
            self.assertIn("external_accounts.client_secret_enc: 1", err)
            self.assertIn("oauth_tokens.access_token_enc: 2", err)
            self.assertIn("oauth_tokens.refresh_token_enc: 1", err)
            self.assertIn("unreadable", err)
            self.assertIn("Type REPLACE-KEY", err)
            self.assertNotIn(self._PASS, _argv_blob(tmp))

    def test_missing_key_encrypted_tty_strips_trailing_cr(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = _run_generate(
                tmp,
                counts="1 0 0 0",
                tty=True,
                stdin_data="REPLACE-KEY\r\n",
            )
            self.assertEqual(proc.returncode, 0, _combined(proc))
            self.assertTrue((tmp / "cfg" / "crypto.key").is_file())

    def test_check_query_failure_fatal_no_key(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = _run_generate(
                tmp,
                counts="0 0 0 0",
                shim_exit="1",
                tty=True,
                stdin_data="REPLACE-KEY\n",
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertFalse((tmp / "cfg" / "crypto.key").exists())
            self.assertIn("Cannot check encrypted values", _combined(proc))

    def test_garbage_counts_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            proc = _run_generate(
                tmp,
                counts="not-a-number",
                tty=True,
                stdin_data="REPLACE-KEY\n",
            )
            self.assertEqual(proc.returncode, 1, _combined(proc))
            self.assertFalse((tmp / "cfg" / "crypto.key").exists())
            self.assertIn("Cannot check encrypted values", _combined(proc))


def _mysql_root(*args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sudo", "-n", "mysql", "-u", "root", *args],
        input=input_text,
        capture_output=True,
        text=True,
        check=True,
    )


@unittest.skipUnless(_mariadb_root_ok(), "local MariaDB root client not available")
class CryptoKeyGuardLiveMariaDbTests(unittest.TestCase):
    def test_live_tempdb_null_empty_and_ciphertext(self) -> None:
        db = f"mp_i192_tmp_{os.getpid()}"
        user = f"mp_i192_u_{os.getpid()}"
        password = "i192-tmp-pass"
        try:
            _mysql_root(
                "-e",
                (
                    f"CREATE DATABASE `{db}` CHARACTER SET utf8mb4 "
                    "COLLATE utf8mb4_unicode_ci; "
                    f"CREATE USER '{user}'@'localhost' IDENTIFIED BY '{password}'; "
                    f"GRANT ALL PRIVILEGES ON `{db}`.* TO '{user}'@'localhost'; "
                    "FLUSH PRIVILEGES;"
                ),
            )
            _mysql_root(db, input_text=SCHEMA.read_text(encoding="utf-8"))
            _mysql_root(
                db,
                input_text=textwrap.dedent(
                    """
                    INSERT INTO referents (username) VALUES ('i192');
                    INSERT INTO external_accounts
                      (referent_id, email, password_enc, client_secret_enc, imap_host, smtp_host)
                    VALUES
                      (LAST_INSERT_ID(), 'empty@example.com', NULL, '',
                       'imap.example.com', 'smtp.example.com');
                    """
                ),
            )
            with tempfile.TemporaryDirectory() as raw:
                tmp = Path(raw)
                cfg = tmp / "cfg"
                cfg.mkdir()
                key_path = cfg / "crypto.key"
                script = textwrap.dedent(
                    f"""
                    set +o histexpand
                    set -euo pipefail
                    cd "{ROOT}"
                    source "./delta-transit-install.sh"
                    CRYPTO_KEY="{key_path}"
                    CONFIG_DIR="{cfg}"
                    DB_NAME="{db}"
                    DB_USER="{user}"
                    PARAM_DB_PASS="{password}"
                    GROUP_CRYPTO="mail-proxy-crypto-test"
                    render_report() {{ :; }}
                    chown() {{ :; }}
                    generate_crypto_key
                    """
                )
                proc = subprocess.run(
                    [_bash(), "-c", script],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, _combined(proc))
                self.assertTrue(key_path.is_file())
                first = key_path.read_text(encoding="utf-8")
                key_path.unlink()

                _mysql_root(
                    db,
                    input_text=(
                        "UPDATE external_accounts SET password_enc='cipher-x' "
                        "WHERE email='empty@example.com';\n"
                    ),
                )
                proc2 = subprocess.run(
                    [_bash(), "-c", script],
                    capture_output=True,
                    text=True,
                    check=False,
                    stdin=subprocess.DEVNULL,
                )
                self.assertEqual(proc2.returncode, 1, _combined(proc2))
                self.assertFalse(key_path.exists())
                err2 = _combined(proc2)
                self.assertIn("external_accounts.password_enc: 1", err2)
                self.assertIn("Non-interactive run", err2)

                script_tty = script.replace(
                    "generate_crypto_key\n",
                    "installer_has_tty() { return 0; }\ngenerate_crypto_key\n",
                )
                proc3 = subprocess.run(
                    [_bash(), "-c", script_tty],
                    input="REPLACE-KEY\n",
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc3.returncode, 0, _combined(proc3))
                self.assertTrue(key_path.is_file())
                self.assertNotEqual(key_path.read_text(encoding="utf-8"), first)
        finally:
            subprocess.run(
                [
                    "sudo",
                    "-n",
                    "mysql",
                    "-u",
                    "root",
                    "-e",
                    (
                        f"DROP USER IF EXISTS '{user}'@'localhost'; "
                        f"DROP DATABASE IF EXISTS `{db}`; FLUSH PRIVILEGES;"
                    ),
                ],
                check=False,
                capture_output=True,
            )


if __name__ == "__main__":
    unittest.main()
