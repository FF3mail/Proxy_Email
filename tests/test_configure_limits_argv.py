#!/usr/bin/env python3
"""Issue #196 — configure_limits.sh never puts MariaDB root password on argv."""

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
CONFIGURE_LIMITS = ROOT / "configure_limits.sh"

# Patterns that indicate a real argv/env leak (not documentation comments).
_FORBIDDEN_ROOT_ARGV = (
    re.compile(r'-p"\$\{MYSQL_ROOT_PASSWORD\}"'),
    re.compile(r"-p\$\{MYSQL_ROOT_PASSWORD\}"),
    re.compile(r"-p'\$\{MYSQL_ROOT_PASSWORD\}'"),
    re.compile(r'-p"\$MYSQL_ROOT_PASSWORD"'),
    re.compile(r"-p\$MYSQL_ROOT_PASSWORD\b"),
    re.compile(r"(?:mysql|mariadb|mysqladmin)\s+[^\n]*--password="),
    re.compile(r"(?:mysql|mariadb|mysqladmin)\s+[^\n]*--password\b"),
    re.compile(r"(?m)^(?!\s*#).*--password="),
    re.compile(r"(?m)^(?!\s*#).*?\bMYSQL_PWD="),
)


def _read_script() -> str:
    return CONFIGURE_LIMITS.read_text(encoding="utf-8")


def _named_function_body(text: str, name: str) -> str:
    pattern = rf"(?m)^{re.escape(name)}\(\) \{{\n(?P<body>.*?)\n\}}"
    found = re.search(pattern, text, re.S)
    if not found:
        raise AssertionError(f"function {name} not found")
    return found.group("body")


def _helpers_preamble() -> str:
    text = _read_script()
    parts: list[str] = [
        "log_info() { :; }",
        "log_warn() { :; }",
        'log_error() { echo "[ERROR] $*" >&2; }',
    ]
    for name in (
        "mysql_write_client_option_file",
        "mysql_client_with_defaults_file",
        "mysql_root_client",
    ):
        body = _named_function_body(text, name)
        parts.append(f"{name}() {{\n{body}\n}}")
    return "\n".join(parts)


def _cnf_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _write_mysql_shim(
    tmp: Path,
    argv_log: Path,
    cnf_hook: Path,
    sql_e_path: Path,
    *,
    exit_code: int = 0,
    echo_row_count: str = "1",
) -> Path:
    shim = tmp / "mysql"
    shim.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            saved=("$@")
            for a in "${{saved[@]}}"; do
              case "$a" in
                --defaults-file=*)
                  cnf="${{a#--defaults-file=}}"
                  echo "CNF_PATH:$cnf" >> "{cnf_hook}"
                  if [[ -f "$cnf" ]]; then
                    mode=$(stat -c '%a' "$cnf" 2>/dev/null || echo 0)
                    echo "MODE:$mode" >> "{cnf_hook}"
                    cat "$cnf" >> "{cnf_hook}"
                  fi
                  ;;
              esac
            done
            printf '%s\\0' "${{saved[@]}}" >> "{argv_log}"
            printf '\\n---\\n' >> "{argv_log}"
            for ((i=0; i<${{#saved[@]}}; i++)); do
              if [[ "${{saved[i]}}" == "-e" ]]; then
                printf '%s' "${{saved[i+1]}}" > "{sql_e_path}"
                break
              fi
            done
            if [[ -n "{echo_row_count}" ]]; then
              echo "{echo_row_count}"
            fi
            exit {exit_code}
            """
        ),
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim


def _argv_blob(argv_log: Path) -> str:
    if not argv_log.is_file():
        return ""
    return argv_log.read_bytes().decode("utf-8", "replace")


def _cnf_hook_text(cnf_hook: Path) -> str:
    if not cnf_hook.is_file():
        return ""
    return cnf_hook.read_text(encoding="utf-8")


def _cnf_paths_from_hook(hook: str) -> list[str]:
    paths: list[str] = []
    for ln in hook.splitlines():
        if ln.startswith("CNF_PATH:"):
            paths.append(ln[len("CNF_PATH:") :])
    return paths


def _assert_no_password_argv_tokens(blob: str, password: str) -> None:
    assert password not in blob, "password bytes found in argv log"
    for tok in blob.split("\0"):
        if tok.startswith("-p") and not tok.startswith("--"):
            raise AssertionError(f"password-style -p token on argv: {tok!r}")
        if tok.startswith("--password"):
            raise AssertionError(f"--password on argv: {tok!r}")


def _run_mysql_root_client(
    tmp: Path,
    password: str,
    *mysql_args: str,
    shim_exit: int = 0,
) -> tuple[subprocess.CompletedProcess[str], Path, Path, Path]:
    argv_log = tmp / "argv.log"
    cnf_hook = tmp / "cnf_hook.log"
    sql_e_path = tmp / "sql_e.txt"
    _write_mysql_shim(
        tmp, argv_log, cnf_hook, sql_e_path, exit_code=shim_exit
    )
    env = {**os.environ, "PATH": f"{tmp}:{os.environ.get('PATH', '')}"}

    # Build: MYSQL_ROOT_PASSWORD=$1; mysql_root_client <fixed args…> [-e "$2"]
    e_sql: str | None = None
    other: list[str] = []
    i = 0
    while i < len(mysql_args):
        if mysql_args[i] == "-e" and i + 1 < len(mysql_args):
            e_sql = mysql_args[i + 1]
            i += 2
            continue
        other.append(mysql_args[i])
        i += 1

    other_s = " ".join("'" + a.replace("'", "'\"'\"'") + "'" for a in other)
    if e_sql is not None:
        script = f"""
set -euo pipefail
{_helpers_preamble()}
MYSQL_ROOT_PASSWORD="$1"
mysql_root_client {other_s} -e "$2"
"""
        proc = subprocess.run(
            ["bash", "-c", script, "bash", password, e_sql],
            env=env,
            capture_output=True,
            text=True,
        )
    else:
        script = f"""
set -euo pipefail
{_helpers_preamble()}
MYSQL_ROOT_PASSWORD="$1"
mysql_root_client {other_s}
"""
        proc = subprocess.run(
            ["bash", "-c", script, "bash", password],
            env=env,
            capture_output=True,
            text=True,
        )
    return proc, argv_log, cnf_hook, sql_e_path


class ConfigureLimitsArgvStaticTests(unittest.TestCase):
    def test_no_root_password_on_argv_patterns(self) -> None:
        text = _read_script()
        for pattern in _FORBIDDEN_ROOT_ARGV:
            self.assertIsNone(
                pattern.search(text),
                f"forbidden root mysql argv pattern: {pattern.pattern}",
            )

    def test_uses_defaults_file_helper(self) -> None:
        text = _read_script()
        self.assertIn("mysql_root_client", text)
        self.assertIn("--defaults-file=", text)
        self.assertIn("mysql_write_client_option_file", text)
        self.assertRegex(
            text,
            r"MYSQL_RESULT=\$\(\s*\nmysql_root_client\s+-N\s+-B\s+-e",
        )

    def test_mysql_root_client_no_p_flag(self) -> None:
        body = _named_function_body(_read_script(), "mysql_root_client")
        self.assertNotIn("-p", body)
        self.assertNotIn("--password", body)
        self.assertNotIn("MYSQL_PWD", body)
        self.assertIn("mysql_client_with_defaults_file", body)
        self.assertIn('rm -f "$cnf"', body)
        self.assertIn("trap", body)
        self.assertIn("EXIT", body)
        self.assertIn("INT", body)
        self.assertIn("TERM", body)

    def test_empty_password_uses_socket_style(self) -> None:
        body = _named_function_body(_read_script(), "mysql_root_client")
        self.assertIn('[[ -z "${MYSQL_ROOT_PASSWORD}" ]]', body)
        self.assertIn("mysql -u root", body)

    def test_option_file_writer_uses_printf_not_echo_pass(self) -> None:
        body = _named_function_body(_read_script(), "mysql_write_client_option_file")
        self.assertIn("printf", body)
        self.assertNotRegex(body, r"\becho\b.*\$pass")
        self.assertIn("umask 077", body)
        self.assertIn("chmod 600", body)

    def test_interactive_prompt_unchanged(self) -> None:
        text = _read_script()
        self.assertIn('read -rs -p "MySQL root password: " MYSQL_ROOT_PASSWORD', text)


class ConfigureLimitsArgvShimTests(unittest.TestCase):
    _SPECIAL_PASS = 'pa$`"s s\'\\#x'

    def test_special_password_never_on_argv_option_file_exact_0600_removed(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proc, argv_log, cnf_hook, _sql = _run_mysql_root_client(
                tmp_path, self._SPECIAL_PASS, "-N", "-B", "-e", "SELECT 1"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            blob = _argv_blob(argv_log)
            _assert_no_password_argv_tokens(blob, self._SPECIAL_PASS)
            self.assertIn("--defaults-file=", blob)

            hook = _cnf_hook_text(cnf_hook)
            self.assertIn("MODE:600", hook)
            esc = _cnf_escape(self._SPECIAL_PASS)
            self.assertIn(f'password="{esc}"', hook)
            self.assertIn('user="root"', hook)

            paths = _cnf_paths_from_hook(hook)
            self.assertTrue(paths, f"no CNF_PATH in hook: {hook!r}")
            for p in paths:
                self.assertFalse(Path(p).exists(), f"option file still present: {p}")

    def test_option_file_removed_when_shim_exits_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proc, argv_log, cnf_hook, _sql = _run_mysql_root_client(
                tmp_path,
                "fail-secret-99",
                "-e",
                "SELECT 1",
                shim_exit=7,
            )
            self.assertEqual(proc.returncode, 7)
            hook = _cnf_hook_text(cnf_hook)
            self.assertIn("MODE:600", hook)
            for p in _cnf_paths_from_hook(hook):
                self.assertFalse(Path(p).exists(), f"leftover cnf after failure: {p}")
            blob = _argv_blob(argv_log)
            _assert_no_password_argv_tokens(blob, "fail-secret-99")

    def test_empty_password_no_defaults_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proc, argv_log, cnf_hook, _sql = _run_mysql_root_client(
                tmp_path, "", "-e", "SELECT 1"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            blob = _argv_blob(argv_log)
            self.assertNotIn("--defaults-file=", blob)
            self.assertIn("root", blob)
            self.assertEqual(_cnf_hook_text(cnf_hook), "")

    def test_sql_fed_to_mysql_unchanged_vs_master_shape(self) -> None:
        """Quota SQL passed via -e must match the master-era wrap for same inputs."""
        domain = "example.com"
        sql_query = f"""
UPDATE vmail.mailbox
SET quota = 10240
WHERE username LIKE '%@{domain}';
"""
        expected_e = f"""
USE vmail;
{sql_query}
SELECT ROW_COUNT();
"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proc, argv_log, _cnf_hook, sql_e_path = _run_mysql_root_client(
                tmp_path,
                "sql-compare-secret",
                "-N",
                "-B",
                "-e",
                expected_e,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            self.assertTrue(sql_e_path.is_file())
            self.assertEqual(sql_e_path.read_text(encoding="utf-8"), expected_e)

            text = _read_script()
            self.assertIn("USE vmail;", text)
            self.assertIn("${SQL_QUERY}", text)
            self.assertIn("SELECT ROW_COUNT();", text)
            # Master-era wrap still present at the call site
            self.assertRegex(
                text,
                r'mysql_root_client -N -B -e "\s*USE vmail;\s*\$\{SQL_QUERY\}\s*SELECT ROW_COUNT\(\);',
            )
            blob = _argv_blob(argv_log)
            _assert_no_password_argv_tokens(blob, "sql-compare-secret")


class ConfigureLimitsCnfWriterTests(unittest.TestCase):
    def test_writer_preserves_special_chars(self) -> None:
        password = 'pa$HOMEword!"#\\'
        with tempfile.TemporaryDirectory() as tmp:
            cnf = Path(tmp) / "client.cnf"
            script = f"""
set -euo pipefail
{_helpers_preamble()}
mysql_write_client_option_file "{cnf}" root "$1"
"""
            proc = subprocess.run(
                ["bash", "-c", script, "bash", password],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            text = cnf.read_text(encoding="utf-8")
            mode = stat.S_IMODE(cnf.stat().st_mode)
            self.assertEqual(mode, 0o600)
            self.assertIn(f'password="{_cnf_escape(password)}"', text)
            self.assertIn('user="root"', text)
            self.assertIn("[client]", text)

    def test_writer_always_double_quotes(self) -> None:
        for password in ("plain", "sp ace", 'quote"double'):
            with self.subTest(password=password):
                with tempfile.TemporaryDirectory() as tmp:
                    cnf = Path(tmp) / "client.cnf"
                    script = f"""
set -euo pipefail
{_helpers_preamble()}
mysql_write_client_option_file "{cnf}" "roundtrip_user" "$1"
"""
                    proc = subprocess.run(
                        ["bash", "-c", script, "bash", password],
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    text = cnf.read_text(encoding="utf-8")
                    self.assertIn('user="roundtrip_user"', text)
                    self.assertRegex(text, r'(?m)^password=".*"$')


if __name__ == "__main__":
    unittest.main()
