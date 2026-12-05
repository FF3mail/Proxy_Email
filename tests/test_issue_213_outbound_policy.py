#!/usr/bin/env python3
"""Issue #213 — outbound policy: extensions + no subject check (daemon path)."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import types
import unittest
from email import encoders, policy
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent  # pragma: allowlist secret
sys.path.insert(0, str(ROOT))

from relationship_lookup import STATUS_MATCHED, ClientRelationshipDTO, RelationshipClassifyResult

DAEMON_SOURCE = ROOT / 'mail-proxy-daemon.py'


def _install_watchdog_stubs() -> None:
    watchdog_mod = types.ModuleType('watchdog')
    watchdog_events = types.ModuleType('watchdog.events')
    watchdog_events.FileSystemEventHandler = object
    watchdog_observers = types.ModuleType('watchdog.observers')
    watchdog_observers.Observer = MagicMock
    sys.modules.setdefault('watchdog', watchdog_mod)
    sys.modules.setdefault('watchdog.events', watchdog_events)
    sys.modules.setdefault('watchdog.observers', watchdog_observers)


def _load_daemon():
    _install_watchdog_stubs()
    name = f'mail_proxy_daemon_issue213_{id(object())}'
    spec = importlib.util.spec_from_file_location(name, str(DAEMON_SOURCE))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _eml_zip(*, subject: str, from_addr: str, to_addr: str) -> bytes:
    mixed = MIMEMultipart('mixed', policy=policy.SMTP)
    mixed['From'] = from_addr
    mixed['To'] = to_addr
    mixed['Subject'] = subject
    part = MIMEBase('application', 'octet-stream', policy=policy.SMTP)
    part.set_payload(b'data')
    encoders.encode_base64(part)
    part.add_header('Content-Disposition', 'attachment', filename='a.zip')
    mixed.attach(part)
    return mixed.as_bytes(policy=policy.SMTP)


class Issue213OutboundDaemonTest(unittest.TestCase):
    def test_unrelated_subject_delivered_not_disposed(self) -> None:
        mpd = _load_daemon()
        handler = mpd.MailHandler(MagicMock(), MagicMock())
        journal = MagicMock()
        journal.write = MagicMock(return_value=1)
        handler._passage_journal = journal
        dto = ClientRelationshipDTO(
            relationship_id=5,
            referent_id=1,
            external_client_email='client-a@lab-a.example.test',
            local_client_email='clientloc1@testvps.loc',
            local_referent_email='refloc1@testvps.loc',
            external_account_id=1,
            external_referent_email='referent-a@lab-a.example.test',
            local_client_maildir='/var/vmail/clientloc1/Maildir',
            account={
                'id': 1,
                'email': 'referent-a@lab-a.example.test',
                'auth_type': 'plain',
                'smtp_host': 'smtp.example.test',
                'smtp_port': 587,
                'smtp_encryption': 'none',
                'username': 'referent-a@lab-a.example.test',
                'password_enc': 'enc-placeholder',
            },
            referent={'id': 1, 'username': 'Test'},
        )
        handler._relationship_lookup = MagicMock()
        handler._relationship_lookup.classify_outbound_by_id.return_value = (
            RelationshipClassifyResult(
                status=STATUS_MATCHED,
                dto=dto,
                relationship_id=5,
            )
        )
        smtp = MagicMock()
        smtp.mail.return_value = (250, b'ok')
        smtp.rcpt.return_value = (250, b'ok')
        smtp.docmd.return_value = (354, b'go')
        smtp.getreply.return_value = (250, b'done')
        smtp.sock = MagicMock()
        with tempfile.TemporaryDirectory() as tmp:
            mail_path = Path(tmp) / 'out.eml'
            mail_path.write_bytes(
                _eml_zip(
                    subject='not-a.zip',
                    from_addr=dto.local_referent_email,
                    to_addr=dto.local_client_email,
                )
            )
            task = mpd.SmtpTask(
                referent_data={'id': 1, 'username': 'Test'},
                account=dto.account,
                recipients=[dto.local_client_email],
                file_path=mail_path,
                relationship_id=5,
            )
            with patch.object(mpd, 'TEMP_DIR', tmp), patch.object(
                mpd.smtplib, 'SMTP', return_value=smtp
            ), patch.object(
                handler, '_relationship_inactive_leave_in_place', return_value=False
            ), patch.object(handler, '_validate_account_settings', return_value=True), patch.object(
                handler, '_plain_auth_login', return_value='smtp-user'
            ), patch.object(
                handler, '_plain_auth_password', return_value='smtp-pass-placeholder'
            ), patch.object(mpd, 'journal_delivered', return_value=1):
                ok = handler.send_via_external_smtp(task)
            self.assertTrue(ok)
            journal.write.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)