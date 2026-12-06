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

_BACKUP_BASENAME = "mail-proxy.conf.bak_20251206_120000_000000000"

_CONFIGURE_LIMITS_NGINX_FUNCTIONS = (
    "is_configure_limits_backup_path",
    "backup_file",
    "collect_nginx_body_limit_targets",
    "nginx_file_has_body_limit",
    "nginx_file_has_http_block",
    "nginx_file_has_server_block",
    "update_nginx_body_limit_in_file",
)

# After /etc/nginx → temp tree, extracted helpers should not reference host nginx.
_ETC_PATH_RE = re.compile(r"/etc/[^\s\"'`$;]+")

# systemd-analyze on a unit file copy may warn about missing on-disk paths; not unknown keys.
_SYSTEMD_PATH_NOISE_RE = re.compile(
    r"(?i)(failed to prepare filename|specifier .* not found|can't open .* for reading|"
    r"unit .* has a bad unit file setting.*does not exist|no such file|executable)",
)


def _bash() -> str:
    return os.environ.get("DELTA_TEST_BASH", "bash")


def _head_configure_limits_sha256() -> str:
    proc = subprocess.run(
        ["git", "show", "HEAD:configure_limits.sh"],
        cwd=str(_REPO),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            "git show HEAD:configure_limits.sh failed: "
            + (proc.stderr or b"").decode(errors="replace")
        )
    return hashlib.sha256(proc.stdout).hexdigest()


def _working_configure_limits_sha256() -> str:
    return hashlib.sha256(CONFIGURE_LIMITS.read_bytes()).hexdigest()


def _git_porcelain_for_configure_limits() -> str:
    proc = subprocess.run(
        ["git", "status", "--porcelain", "--", "configure_limits.sh"],
        cwd=str(_REPO),
        capture_output=True,
        text=True,
        check=False,
    )
    return (proc.stdout or "") + (proc.stderr or "")


def _assert_configure_limits_repo_readonly(context: str) -> None:
    """Prove configure_limits.sh on disk matches HEAD and is not dirty in git."""
    if not CONFIGURE_LIMITS.is_file():
        raise AssertionError(f"{context}: configure_limits.sh missing")
    head_digest = _head_configure_limits_sha256()
    work_digest = _working_configure_limits_sha256()
    if work_digest != head_digest:
        raise AssertionError(
            f"{context}: configure_limits.sh sha256 differs from HEAD "
            f"(HEAD {head_digest}, working tree {work_digest})"
        )
    porcelain = _git_porcelain_for_configure_limits()
    if porcelain.strip():
        raise AssertionError(
            f"{context}: git status not clean for configure_limits.sh:\n{porcelain}"
        )


def _named_function_body(text: str, name: str) -> str:
    pattern = rf"(?m)^{re.escape(name)}\(\) \{{\n(?P<body>.*?)\n\}}"
    found = re.search(pattern, text, re.S)
    if not found:
        raise AssertionError(f"function {name} not found")
    return found.group("body")


def _extract_configure_limits_nginx_helpers(nginx_tree: Path, source: str | None = None) -> str:
    """Build a bash snippet: logging stubs, nginx helpers, /etc/nginx replaced with temp tree."""
    if source is None:
        source = CONFIGURE_LIMITS.read_text(encoding="utf-8")
    nginx_base = str(nginx_tree.resolve())
    parts: list[str] = [
        "set -uo pipefail",
        "declare -A BACKUP_MAP=()",
        'NGINX_BODY_LIMIT="${NGINX_BODY_LIMIT:-2M}"',
        'log_info() { echo "[INFO] $*"; }',
        'log_warn() { echo "[WARN] $*"; }',
        'log_error() { echo "[ERROR] $*" >&2; }',
    ]
    for name in _CONFIGURE_LIMITS_NGINX_FUNCTIONS:
        body = _named_function_body(source, name)
        parts.append(f"{name}() {{\n{body}\n}}")
    script = "\n".join(parts)
    return script.replace("/etc/nginx", nginx_base)


def _remaining_absolute_etc_paths(script: str) -> list[str]:
    return sorted(set(_ETC_PATH_RE.findall(script)))


def _nginx_helper_extraction_sizes(source: str | None = None) -> dict[str, int]:
    if source is None:
        source = CONFIGURE_LIMITS.read_text(encoding="utf-8")
    return {name: len(_named_function_body(source, name)) for name in _CONFIGURE_LIMITS_NGINX_FUNCTIONS}


def _mutate_remove_backup_guards(source: str) -> str:
    mutated = source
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
    return mutated


def _run_helper_script(
    nginx_tree: Path,
    invoke: str,
    source: str | None = None,
) -> subprocess.CompletedProcess[str]:
    helpers = _extract_configure_limits_nginx_helpers(nginx_tree, source=source)
    script = textwrap.dedent(f"{helpers}\n{invoke}")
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


def _run_nginx_body_limit_pass(
    nginx_tree: Path,
    source: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return _run_helper_script(
        nginx_tree,
        textwrap.dedent(
            """\
            declare -A NGINX_FILE_SET=()
            collect_nginx_body_limit_targets NGINX_FILE_SET || true

            updated=0
            for nginx_file in "${!NGINX_FILE_SET[@]}"; do
                if update_nginx_body_limit_in_file "$nginx_file"; then
                    updated=1
                fi
            done
            echo "UPDATED_FLAG=$updated"
            echo "TARGET_COUNT=${#NGINX_FILE_SET[@]}"
            """
        ),
        source=source,
    )


def _fake_nginx_tree_with_backup(tmp: Path) -> tuple[Path, Path, Path, str]:
    nginx_tree = tmp / "nginx-tree"
    conf_d = nginx_tree / "conf.d"
    conf_d.mkdir(parents=True)
    live = conf_d / "mail-proxy.conf"
    backup = conf_d / _BACKUP_BASENAME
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

    def test_extracted_helpers_replace_etc_nginx_only(self) -> None:
        source = CONFIGURE_LIMITS.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as raw:
            nginx_tree = Path(raw) / "nginx-tree"
            nginx_tree.mkdir()
            script = _extract_configure_limits_nginx_helpers(nginx_tree, source=source)
            self.assertNotIn("/etc/nginx", script)
            remaining = _remaining_absolute_etc_paths(script)
            self.assertEqual(
                remaining,
                [],
                "unexpected absolute /etc paths in extracted helpers: "
                + ", ".join(remaining),
            )

    # (ii)
    def test_collect_and_update_skip_bak_nginx_backups(self) -> None:
        if shutil.which("grep") is None:
            self.skipTest("grep not available")

        _assert_configure_limits_repo_readonly("before collect_and_update pass 1")
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            nginx_tree, live, backup, backup_digest = _fake_nginx_tree_with_backup(tmp)

            proc = _run_nginx_body_limit_pass(nginx_tree)
            combined = (proc.stdout or "") + (proc.stderr or "")
            self.assertEqual(proc.returncode, 0, combined)
            self.assertNotIn(_BACKUP_BASENAME, combined)
            self.assertNotIn(".bak_", proc.stderr)
            self.assertIn("UPDATED_FLAG=1", proc.stdout)
            self.assertIn("TARGET_COUNT=1", proc.stdout)
            self.assertIn("[INFO]", proc.stdout)
            self.assertIn("client_max_body_size", proc.stdout)
            self.assertIn("client_max_body_size 2M", live.read_text(encoding="utf-8"))
            self.assertIn("client_max_body_size 210M", backup.read_text(encoding="utf-8"))
            self.assertEqual(
                hashlib.sha256(backup.read_bytes()).hexdigest(),
                backup_digest,
            )

            proc2 = _run_nginx_body_limit_pass(nginx_tree)
            combined2 = (proc2.stdout or "") + (proc2.stderr or "")
            self.assertEqual(proc2.returncode, 0, combined2)
            self.assertNotIn(_BACKUP_BASENAME, combined2)
            self.assertIn("UPDATED_FLAG=1", proc2.stdout)
            self.assertEqual(
                hashlib.sha256(backup.read_bytes()).hexdigest(),
                backup_digest,
            )
        _assert_configure_limits_repo_readonly("after collect_and_update pass 2")

    # (iii)
    def test_update_nginx_body_limit_direct_on_bak_path_is_noop(self) -> None:
        _assert_configure_limits_repo_readonly("before direct bak update")
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            nginx_tree, _live, backup, backup_digest = _fake_nginx_tree_with_backup(tmp)
            invoke = textwrap.dedent(
                f"""\
                target="{backup}"
                update_nginx_body_limit_in_file "$target"
                """
            )
            proc = _run_helper_script(nginx_tree, invoke)
            combined = (proc.stdout or "") + (proc.stderr or "")
            self.assertEqual(proc.returncode, 0, combined)
            self.assertIn("Nginx: skip configure_limits backup file", combined)
            self.assertIn("[WARN]", combined)
            self.assertEqual(
                hashlib.sha256(backup.read_bytes()).hexdigest(),
                backup_digest,
            )
            self.assertIn("client_max_body_size 210M", backup.read_text(encoding="utf-8"))
        _assert_configure_limits_repo_readonly("after direct bak update")

    # (iv)
    def test_backup_file_on_bak_path_creates_no_new_file(self) -> None:
        _assert_configure_limits_repo_readonly("before backup_file on bak")
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            nginx_tree, _live, backup, _digest = _fake_nginx_tree_with_backup(tmp)
            conf_d = backup.parent
            before = {p.name for p in conf_d.iterdir()}
            invoke = textwrap.dedent(
                f"""\
                target="{backup}"
                backup_file "$target"
                """
            )
            proc = _run_helper_script(nginx_tree, invoke)
            combined = (proc.stdout or "") + (proc.stderr or "")
            self.assertEqual(proc.returncode, 0, combined)
            self.assertIn("Backup skipped, configure_limits backup file", combined)
            self.assertIn("[WARN]", combined)
            after = {p.name for p in conf_d.iterdir()}
            self.assertEqual(before, after)
        _assert_configure_limits_repo_readonly("after backup_file on bak")

    # (v)
    def test_rebak_conf_filename_still_updated(self) -> None:
        if shutil.which("grep") is None:
            self.skipTest("grep not available")

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            nginx_tree, _live, backup, backup_digest = _fake_nginx_tree_with_backup(tmp)
            rebak = nginx_tree / "conf.d" / "rebak.conf"
            rebak.write_text(_REAL_NGINX_CONF, encoding="utf-8")

            proc = _run_nginx_body_limit_pass(nginx_tree)
            combined = (proc.stdout or "") + (proc.stderr or "")
            self.assertEqual(proc.returncode, 0, combined)
            self.assertIn("UPDATED_FLAG=1", proc.stdout)
            self.assertIn("TARGET_COUNT=2", proc.stdout)
            self.assertIn("rebak.conf", proc.stdout)
            self.assertNotIn(_BACKUP_BASENAME, combined)
            self.assertIn("client_max_body_size 2M", rebak.read_text(encoding="utf-8"))
            self.assertEqual(
                hashlib.sha256(backup.read_bytes()).hexdigest(),
                backup_digest,
            )

    def test_mail_proxy_service_has_no_protect_firmware(self) -> None:
        text = SERVICE.read_text(encoding="utf-8")
        self.assertNotIn("ProtectFirmware", text)

    def test_installer_verify_systemd_does_not_require_protect_firmware(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        self.assertNotIn("ProtectFirmware", text)
        self.assertIn("verify_systemd_unit()", text)
        self.assertIn("systemd-analyze verify", text)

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
        for line in combined.splitlines():
            if re.search(r"ProtectFirmware", line, re.I):
                self.fail(f"ProtectFirmware mentioned: {line!r}\n{combined}")
            if re.search(r"Unknown key|Unknown assignment", line, re.I):
                if _SYSTEMD_PATH_NOISE_RE.search(line):
                    continue
                self.fail(f"unknown systemd directive: {line!r}\n{combined}")

    def test_mutation_removing_backup_skips_breaks_nginx_backup_isolation(self) -> None:
        if shutil.which("grep") is None:
            self.skipTest("grep not available")

        original_text = CONFIGURE_LIMITS.read_text(encoding="utf-8")
        _assert_configure_limits_repo_readonly("before in-memory mutation test")
        mutated = _mutate_remove_backup_guards(original_text)
        self.assertNotEqual(mutated, original_text, "mutation patterns did not change source text")

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            nginx_tree, _live, backup, backup_digest = _fake_nginx_tree_with_backup(tmp)
            proc = _run_nginx_body_limit_pass(nginx_tree, source=mutated)
            combined = (proc.stdout or "") + (proc.stderr or "")
            self.assertEqual(proc.returncode, 0, combined)
            self.assertIn("UPDATED_FLAG=1", proc.stdout)
            after = hashlib.sha256(backup.read_bytes()).hexdigest()
            self.assertNotEqual(
                after,
                backup_digest,
                "in-memory mutation should allow editing *.bak_* nginx backups",
            )
            self.assertIn("client_max_body_size 2M", backup.read_text(encoding="utf-8"))

        _assert_configure_limits_repo_readonly("after in-memory mutation test")
        self.assertEqual(CONFIGURE_LIMITS.read_text(encoding="utf-8"), original_text)


if __name__ == "__main__":
    unittest.main()