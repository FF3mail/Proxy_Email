#!/usr/bin/env python3
"""Issue #242 — configure_limits.sh ignores *.bak_* nginx backups; drop unknown ProtectFirmware."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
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


def _bash() -> str:
    return os.environ.get("DELTA_TEST_BASH", "bash")


def _run_nginx_limits_on_fake_etc(fake_tree: Path, *, second_pass: bool = False) -> subprocess.CompletedProcess[str]:
    script = f"""
set -uo pipefail
CL="{CONFIGURE_LIMITS}"
eval "$(sed -n '28,322p;555,622p' "$CL")"

export NGINX_BODY_LIMIT=2M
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
    env = os.environ.copy()
    env["PATH"] = "/usr/sbin:/usr/bin:/bin:" + env.get("PATH", "")
    # Hard-coded paths in collect_* — bind-mount fake_tree onto /etc/nginx for this process tree.
    return subprocess.run(
        [_bash(), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        cwd=str(fake_tree),
    )


class Issue242LimitsBakProtectFirmwareTests(unittest.TestCase):
    def test_configure_limits_defines_backup_path_guard(self) -> None:
        text = CONFIGURE_LIMITS.read_text(encoding="utf-8")
        self.assertIn("is_configure_limits_backup_path()", text)
        self.assertIn('[[ "$1" == *.bak_* ]]', text)

    def test_collect_and_update_skip_bak_nginx_backups(self) -> None:
        if shutil.which("grep") is None:
            self.skipTest("grep not available")
        if os.geteuid() != 0:
            self.skipTest("superuser required to swap fake /etc/nginx for configure_limits helpers")

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            fake_nginx = tmp / "nginx-tree"
            conf_d = fake_nginx / "conf.d"
            conf_d.mkdir(parents=True)
            live = conf_d / "mail-proxy.conf"
            backup = conf_d / "mail-proxy.conf.bak_20251206_120000_000000000"
            live.write_text(_REAL_NGINX_CONF, encoding="utf-8")
            backup.write_text(_BACKUP_NGINX_CONF, encoding="utf-8")
            backup_digest = hashlib.sha256(backup.read_bytes()).hexdigest()

            etc_nginx = Path("/etc/nginx")
            backed_up: Path | None = None
            mounted = False
            try:
                if etc_nginx.exists() and not etc_nginx.is_symlink():
                    backed_up = tmp / "etc-nginx-save"
                    shutil.move(str(etc_nginx), str(backed_up))
                etc_nginx.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(fake_nginx, etc_nginx, dirs_exist_ok=True)
                mounted = True

                etc_live = etc_nginx / "conf.d" / "mail-proxy.conf"
                etc_backup = etc_nginx / "conf.d" / "mail-proxy.conf.bak_20251206_120000_000000000"

                proc = _run_nginx_limits_on_fake_etc(fake_nginx)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertNotIn(".bak_", proc.stderr)
                self.assertIn("client_max_body_size 2M", etc_live.read_text(encoding="utf-8"))
                self.assertIn("client_max_body_size 210M", etc_backup.read_text(encoding="utf-8"))
                self.assertEqual(
                    hashlib.sha256(etc_backup.read_bytes()).hexdigest(),
                    backup_digest,
                )

                proc2 = _run_nginx_limits_on_fake_etc(fake_nginx, second_pass=True)
                self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
                self.assertEqual(
                    hashlib.sha256(etc_backup.read_bytes()).hexdigest(),
                    backup_digest,
                )
            finally:
                if mounted and etc_nginx.exists():
                    shutil.rmtree(etc_nginx, ignore_errors=True)
                if backed_up is not None and backed_up.exists():
                    shutil.move(str(backed_up), str(etc_nginx))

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
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertNotRegex(proc.stderr + proc.stdout, r"ProtectFirmware", re.I)


if __name__ == "__main__":
    unittest.main()