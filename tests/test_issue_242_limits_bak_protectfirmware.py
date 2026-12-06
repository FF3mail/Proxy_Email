#!/usr/bin/env python3
"""Issue #242 — configure_limits.sh ignores *.bak_* nginx backups; drop unknown ProtectFirmware."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent  # pragma: allowlist secret
CONFIGURE_LIMITS = _REPO / "configure_limits.sh"
SERVICE = _REPO / "mail-proxy.service"
INSTALLER = _REPO / "delta-transit-install.sh"

_REAL_NGINX_CONF = """\
server {
    listen 443 ssl;
    client_max_body_size 210M;
}
"""

_BACKUP_NGINX_CONF = """\
server {
    listen 443 ssl;
    client_max_body_size 210M;
}
"""

_CONFIGURE_LIMITS_NGINX_FUNCTIONS = (
    "is_configure_limits_backup_path",
    "backup_file",
    "collect_nginx_body_limit_targets",
    "nginx_file_has_body_limit",
    "nginx_file_has_http_block",
    "nginx_file_has_server_block",
    "update_nginx_body_limit_in_file",
)


def _bash() -> str:
    return os.environ.get("DELTA_TEST_BASH", "bash")


def _named_function_body(text: str, name: str) -> str:
    pattern = rf"(?m)^{re.escape(name)}\(\) \{{\n(?P<body>.*?)\n\}}"
    found = re.search(pattern, text, re.S)
    if not found:
        raise AssertionError(f"function {name} not found")
    return found.group("body")


def _extract_configure_limits_nginx_helpers(nginx_tree: Path) -> str:
    """Build a bash snippet: logging stubs, nginx helpers, /etc/nginx replaced with temp tree."""
    source = CONFIGURE_LIMITS.read_text(encoding="utf-8")
    nginx_base = str(nginx_tree.resolve())
    parts: list[str] = [
        "set -uo pipefail",
        "declare -A BACKUP_MAP=()",
        'NGINX_BODY_LIMIT="${NGINX_BODY_LIMIT:-2M}"',
        "log_info() { :; }",
        "log_warn() { :; }",
        'log_error() { echo "[ERROR] $*" >&2; }',
    ]
    for name in _CONFIGURE_LIMITS_NGINX_FUNCTIONS:
        body = _named_function_body(source, name)
        parts.append(f"{name}() {{\n{body}\n}}")
    script = "\n".join(parts)
    return script.replace("/etc/nginx", nginx_base)


def _nginx_helper_extraction_sizes() -> dict[str, int]:
    source = CONFIGURE_LIMITS.read_text(encoding="utf-8")
    return {name: len(_named_function_body(source, name)) for name in _CONFIGURE_LIMITS_NGINX_FUNCTIONS}


def _run_nginx_body_limit_pass(nginx_tree: Path) -> subprocess.CompletedProcess[str]:
    helpers = _extract_configure_limits_nginx_helpers(nginx_tree)
    script = textwrap.dedent(
        f"""\
        {helpers}

        declare -A NGINX_FILE_SET=()
        collect_nginx_body_limit_targets NGINX_FILE_SET || true

        updated=0
        for nginx_file in "${{!NGINX_FILE_SET[@]}}"; do
            if update_nginx_body_limit_in_file "$nginx_file"; then
                updated=1
            fi
        done
        echo "UPDATED_FLAG=$updated"
        echo "TARGET_COUNT=${{#NGINX_FILE_SET[@]}}"
        """
    )
    env = os.environ.copy()
    env["PATH"] = "/usr/sbin:/usr/bin:/bin:" + env.get("PATH", "")
    env["NGINX_BODY_LIMIT"] = "2M"
    return subprocess.run(
        [_bash(), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        cwd=str(nginx_tree),
    )


def _fake_nginx_tree_with_backup(tmp: Path) -> tuple[Path, Path, Path, str]:
    nginx_tree = tmp / "nginx-tree"
    conf_d = nginx_tree / "conf.d"
    conf_d.mkdir(parents=True)
    live = conf_d / "mail-proxy.conf"
    backup = conf_d / "mail-proxy.conf.bak_20251206_120000_000000000"
    live.write_text(_REAL_NGINX_CONF, encoding="utf-8")
    backup.write_text(_BACKUP_NGINX_CONF, encoding="utf-8")
    backup_digest = hashlib.sha256(backup.read_bytes()).hexdigest()
    return nginx_tree, live, backup, backup_digest


class Issue242LimitsBakProtectFirmwareTests(unittest.TestCase):
    # (i)
    def test_configure_limits_defines_backup_path_guard(self) -> None:
        text = CONFIGURE_LIMITS.read_text(encoding="utf-8")
        self.assertIn("is_configure_limits_backup_path()", text)
        self.assertIn('[[ "$1" == *.bak_* ]]', text)

    # (ii)
    def test_collect_and_update_skip_bak_nginx_backups(self) -> None:
        if shutil.which("grep") is None:
            self.skipTest("grep not available")

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            nginx_tree, live, backup, backup_digest = _fake_nginx_tree_with_backup(tmp)

            proc = _run_nginx_body_limit_pass(nginx_tree)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertNotIn(".bak_", proc.stderr)
            self.assertIn("client_max_body_size 2M", live.read_text(encoding="utf-8"))
            self.assertIn("client_max_body_size 210M", backup.read_text(encoding="utf-8"))
            self.assertEqual(
                hashlib.sha256(backup.read_bytes()).hexdigest(),
                backup_digest,
            )

            proc2 = _run_nginx_body_limit_pass(nginx_tree)
            self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
            self.assertEqual(
                hashlib.sha256(backup.read_bytes()).hexdigest(),
                backup_digest,
            )

    # (iii)
    def test_mail_proxy_service_has_no_protect_firmware(self) -> None:
        text = SERVICE.read_text(encoding="utf-8")
        self.assertNotIn("ProtectFirmware", text)

    # (iv)
    def test_installer_verify_systemd_does_not_require_protect_firmware(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        self.assertNotIn("ProtectFirmware", text)
        self.assertIn("verify_systemd_unit()", text)
        self.assertIn("systemd-analyze verify", text)

    # (v)
    def test_systemd_analyze_verify_unit_template_clean(self) -> None:
        if shutil.which("systemd-analyze") is None:
            self.skipTest("systemd-analyze not available")
        proc = subprocess.run(
            ["systemd-analyze", "verify", str(SERVICE)],
            capture_output=True,
            text=True,
            check=False,
        )
        combined = (proc.stderr or "") + (proc.stdout or "")
        protect_lines = [
            line for line in combined.splitlines() if re.search(r"ProtectFirmware", line, re.I)
        ]
        self.assertEqual(protect_lines, [], combined)

    # (vi)
    def test_mutation_removing_backup_skips_breaks_nginx_backup_isolation(self) -> None:
        if shutil.which("grep") is None:
            self.skipTest("grep not available")
        if shutil.which("git") is None:
            self.skipTest("git not available")

        original_text = CONFIGURE_LIMITS.read_text(encoding="utf-8")
        mutated = original_text
        mutated = re.sub(
            r"^[ \t]*is_configure_limits_backup_path \"\$file\" && continue\n",
            "",
            mutated,
            flags=re.M,
        )
        mutated = re.sub(
            r"^[ \t]*if is_configure_limits_backup_path \"\$file\"; then\n"
            r"^[ \t]*log_warn \"Nginx: skip configure_limits backup file: \$file\"\n"
            r"^[ \t]*return 0\n"
            r"^[ \t]*fi\n",
            "",
            mutated,
            flags=re.M,
        )
        mutated = re.sub(
            r"^[ \t]*if is_configure_limits_backup_path \"\$file\"; then\n"
            r"^[ \t]*log_warn \"Backup skipped, configure_limits backup file: \$file\"\n"
            r"^[ \t]*return 0\n"
            r"^[ \t]*fi\n",
            "",
            mutated,
            flags=re.M,
        )
        self.assertNotEqual(mutated, original_text, "mutation patterns did not change configure_limits.sh")

        CONFIGURE_LIMITS.write_text(mutated, encoding="utf-8")
        try:
            with tempfile.TemporaryDirectory() as raw:
                tmp = Path(raw)
                nginx_tree, _live, backup, backup_digest = _fake_nginx_tree_with_backup(tmp)
                proc = _run_nginx_body_limit_pass(nginx_tree)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                after = hashlib.sha256(backup.read_bytes()).hexdigest()
                self.assertNotEqual(
                    after,
                    backup_digest,
                    "mutation should allow editing *.bak_* nginx backups",
                )
        finally:
            checkout = subprocess.run(
                ["git", "checkout", "--", "configure_limits.sh"],
                cwd=str(_REPO),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(checkout.returncode, 0, checkout.stderr + checkout.stdout)
            self.assertEqual(
                CONFIGURE_LIMITS.read_text(encoding="utf-8"),
                original_text,
            )


if __name__ == "__main__":
    unittest.main()
