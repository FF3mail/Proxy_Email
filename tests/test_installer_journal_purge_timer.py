#!/usr/bin/env python3
"""Issue #208 — installer ships journal purge script, units, and enables timer only."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
INSTALLER = _REPO / 'delta-transit-install.sh'
SERVICE_SRC = _REPO / 'mail-proxy-journal-purge.service'
TIMER_SRC = _REPO / 'mail-proxy-journal-purge.timer'


class InstallerJournalPurgeStaticTest(unittest.TestCase):
    def test_installer_defines_journal_purge_hooks(self) -> None:
        text = INSTALLER.read_text(encoding='utf-8')
        for needle in (
            'install_journal_purge_script',
            'install_journal_purge_systemd_unit',
            'install_journal_purge_timer',
            'verify_journal_purge_unit_paths',
            'enable_journal_purge_timer',
            'PURGE_SCRIPT_TARGET="/usr/local/bin/purge_mail_passage_journal.py"',
            'mail-proxy-journal-purge.timer',
        ):
            self.assertIn(needle, text, msg=needle)
        self.assertIn('install_journal_purge_script', text.split('phase_python')[1])
        self.assertIn('enable_journal_purge_timer', text.split('phase_systemd')[1])
        self.assertNotIn('systemctl start mail-proxy-journal-purge.service', text)
        self.assertNotIn('REDACTED', text)
        self.assertGreaterEqual(text.count('chown root:root "$tmp"'), 3)

    def test_service_and_timer_source_content(self) -> None:
        service = SERVICE_SRC.read_text(encoding='utf-8')
        self.assertIn('Type=oneshot', service)
        self.assertIn('User=vmail', service)
        self.assertIn('Group=vmail', service)
        self.assertIn('After=mariadb.service', service)
        self.assertNotIn('Requires=mariadb.service', service)
        self.assertIn('ProtectSystem=strict', service)
        self.assertIn('ProtectHome=true', service)
        self.assertIn('PrivateTmp=true', service)
        self.assertIn('NoNewPrivileges=true', service)
        self.assertIn('ReadOnlyPaths=/etc/mail-proxy', service)
        self.assertIn('RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6', service)
        self.assertIn('CapabilityBoundingSet=', service)
        self.assertNotIn('ReadWritePaths=', service)
        self.assertNotIn('SystemCallFilter=', service)
        self.assertIn(
            '--db-conf /etc/mail-proxy/db.conf',
            service,
        )
        timer = TIMER_SRC.read_text(encoding='utf-8')
        self.assertIn('OnCalendar=*-*-* 03:15:00', timer)
        self.assertIn('RandomizedDelaySec=900', timer)
        self.assertIn('Persistent=true', timer)
        self.assertIn('WantedBy=timers.target', timer)


class InstallerJournalPurgeSourcedTest(unittest.TestCase):
    def test_install_units_idempotent_without_touching_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            dest_service = tmp / 'mail-proxy-journal-purge.service'
            dest_timer = tmp / 'mail-proxy-journal-purge.timer'
            dest_script = tmp / 'purge_mail_passage_journal.py'
            db_conf = tmp / 'db.conf'
            crypto = tmp / 'crypto.key'
            db_conf.write_bytes(b'[db]\ndb_pass = keep-me\n')
            crypto.write_text('KEY\n', encoding='utf-8')
            events = tmp / 'events'
            script = f"""
set +o histexpand
set -euo pipefail
source "./delta-transit-install.sh"
JOURNAL_PURGE_SERVICE_TARGET="{dest_service}"
JOURNAL_PURGE_TIMER_TARGET="{dest_timer}"
PURGE_SCRIPT_TARGET="{dest_script}"
VENV_PATH="/opt/delta-transit/venv"
DB_CONF="{db_conf}"
CRYPTO_KEY="{crypto}"
write_db_config() {{ echo write_db_config >> "{events}"; }}
generate_db_password() {{ echo generate_db_password >> "{events}"; }}
generate_crypto_key() {{ echo generate_crypto_key >> "{events}"; }}
systemctl() {{ echo "systemctl $*" >> "{events}"; }}
register_tmpfile() {{ :; }}
chown() {{ :; }}
install_journal_purge_script
install_journal_purge_systemd_unit
install_journal_purge_timer
verify_journal_purge_unit_paths
enable_journal_purge_timer
install_journal_purge_systemd_unit
verify_journal_purge_unit_paths
"""
            proc = subprocess.run(
                ['bash', '-c', script],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            installed = dest_service.read_text(encoding='utf-8')
            self.assertIn('/opt/delta-transit/venv/bin/python3', installed)
            self.assertIn('/usr/local/bin/purge_mail_passage_journal.py', installed)
            self.assertTrue(dest_script.is_file())
            self.assertEqual(dest_script.stat().st_mode & 0o777, 0o755)
            self.assertEqual(db_conf.read_bytes(), b'[db]\ndb_pass = keep-me\n')
            self.assertEqual(crypto.read_text(encoding='utf-8'), 'KEY\n')
            self.assertTrue(events.is_file(), 'expected mocked systemctl log')
            log = events.read_text(encoding='utf-8')
            self.assertNotIn('write_db_config', log)
            self.assertIn('enable --now mail-proxy-journal-purge.timer', log)
            self.assertNotIn('start mail-proxy-journal-purge.service', log)


if __name__ == '__main__':
    unittest.main(verbosity=2)