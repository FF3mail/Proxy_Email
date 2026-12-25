#!/usr/bin/env python3
"""Unit tests for mail-tester message construction and settings."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from email import message_from_bytes, policy
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PKG_DIR))

from builders import build_message, list_attachment_names, subject_of  # noqa: E402
from scenarios import SCENARIOS  # noqa: E402
import settings_store  # noqa: E402
from delivery import ImapAppendFailed, deliver_client_message  # noqa: E402
from transport import MailAccount, send_smtp  # noqa: E402


class BuildScenarioTests(unittest.TestCase):
    def test_every_scenario_builds(self) -> None:
        for sc in SCENARIOS:
            raw = build_message(
                sc.id,
                from_addr='client@example.test',
                to_addr='referent@example.test',
                oversize_bytes=1024,
                template_prefix='Re: ',
            )
            self.assertIsInstance(raw, (bytes, bytearray), sc.id)
            msg = message_from_bytes(raw, policy=policy.SMTP)
            self.assertTrue(msg.get('From'))
            self.assertTrue(msg.get('To'))

    def test_inbound_normal_subject_and_attachment(self) -> None:
        raw = build_message(
            'inbound_normal',
            from_addr='a@x.test',
            to_addr='b@x.test',
            oversize_bytes=0,
        )
        self.assertEqual(subject_of(raw), 'a.zip')
        self.assertEqual(list_attachment_names(raw), ['a.zip'])

    def test_inbound_wrong_subject(self) -> None:
        raw = build_message(
            'inbound_wrong_subject',
            from_addr='a@x.test',
            to_addr='b@x.test',
            oversize_bytes=0,
        )
        self.assertEqual(subject_of(raw), 'Отчёт')
        self.assertEqual(list_attachment_names(raw), ['a.zip'])

    def test_inbound_too_many_count(self) -> None:
        raw = build_message(
            'inbound_too_many',
            from_addr='a@x.test',
            to_addr='b@x.test',
            oversize_bytes=0,
        )
        self.assertEqual(len(list_attachment_names(raw)), 21)

    def test_outbound_template_no_attachments(self) -> None:
        raw = build_message(
            'outbound_template_subject',
            from_addr='ref@local.test',
            to_addr='cli@local.test',
            oversize_bytes=0,
            template_prefix='Re: ',
        )
        self.assertTrue(subject_of(raw).startswith('Re: '))
        self.assertEqual(list_attachment_names(raw), [])


class PasswordNotPersistedTests(unittest.TestCase):
    def test_password_not_in_saved_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'mail_tester_settings.json'
            orig = settings_store.settings_path
            settings_store.settings_path = lambda: path  # type: ignore[method-assign]
            try:
                data = settings_store.default_settings()
                data['client']['password'] = 'secret-client'
                data['referent']['password'] = 'secret-ref'
                settings_store.save_settings(data)
                text = path.read_text(encoding='utf-8')
                self.assertNotIn('secret-client', text)
                self.assertNotIn('secret-ref', text)
                self.assertNotIn('password', text)
                loaded = json.loads(text)
                self.assertNotIn('password', loaded.get('client', {}))
            finally:
                settings_store.settings_path = orig  # type: ignore[method-assign]


class ImapAppendDeliveryTests(unittest.TestCase):
    def test_append_success_does_not_call_smtp(self) -> None:
        from unittest.mock import patch

        raw = b'From: a@x.test\r\nTo: b@x.test\r\n\r\n'
        smtp_acct = MailAccount('smtp', 587, 'starttls', 'u', 'p')
        imap_acct = MailAccount('imap', 993, 'ssl', 'iu', 'ip')
        with patch('delivery.imap_append_inbox', return_value=(True, 'IMAP APPEND INBOX OK')) as append:
            with patch('delivery.send_smtp') as smtp:
                channel, mid, summary = deliver_client_message(
                    use_imap_append=True,
                    imap_account=imap_acct,
                    smtp_account=smtp_acct,
                    raw_message=raw,
                    envelope_from='a@x.test',
                    envelope_to='b@x.test',
                )
        self.assertEqual(channel, 'imap_append')
        self.assertEqual(summary, 'IMAP APPEND INBOX OK')
        append.assert_called_once()
        smtp.assert_not_called()

    def test_append_failure_does_not_call_smtp(self) -> None:
        from unittest.mock import patch

        raw = b'From: a@x.test\r\nTo: b@x.test\r\n\r\n'
        smtp_acct = MailAccount('smtp', 587, 'starttls', 'u', 'p')
        imap_acct = MailAccount('imap', 993, 'ssl', 'iu', 'ip')
        with patch(
            'delivery.imap_append_inbox',
            return_value=(False, 'APPEND failed: NO'),
        ):
            with patch('delivery.send_smtp') as smtp:
                with self.assertRaises(ImapAppendFailed):
                    deliver_client_message(
                        use_imap_append=True,
                        imap_account=imap_acct,
                        smtp_account=smtp_acct,
                        raw_message=raw,
                        envelope_from='a@x.test',
                        envelope_to='b@x.test',
                    )
                smtp.assert_not_called()


class ImapAppendWireTests(unittest.TestCase):
    def test_append_leaves_unseen_and_uses_real_internaldate(self) -> None:
        from unittest.mock import MagicMock, patch

        from transport import imap_append_inbox

        imap = MagicMock()
        imap.append.return_value = ('OK', [b'APPEND completed'])
        acct = MailAccount('imap.example.test', 993, 'ssl', 'u', 'p', allow_self_signed=True)
        with patch('transport.imaplib.IMAP4_SSL', return_value=imap):
            ok, summary = imap_append_inbox(acct, b'From: a@x.test\r\n\r\n')
        self.assertTrue(ok)
        self.assertEqual(summary, 'IMAP APPEND INBOX OK')
        args = imap.append.call_args[0]
        self.assertEqual(args[0], 'INBOX')
        self.assertIsNone(args[1])
        self.assertIsInstance(args[2], str)
        self.assertTrue(args[2].startswith('"'))
        imap.login.assert_called_once()
        imap.logout.assert_called_once()


class FormLoadDoesNotWipeDefaultsTests(unittest.TestCase):
    def test_load_keeps_template_prefix_and_referent_port(self) -> None:
        from mail_tester import MailTesterApp

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'mail_tester_settings.json'
            orig = settings_store.settings_path
            settings_store.settings_path = lambda: path  # type: ignore[method-assign]
            app = None
            try:
                app = MailTesterApp()
                app.window.update_idletasks()
                self.assertEqual(app.entry_template.get(), 'Re: ')
                self.assertEqual(app._widgets['referent']['port'].get(), '587')
                self.assertEqual(app._widgets['referent']['encryption'].get(), 'starttls')
                self.assertEqual(app._widgets['client']['port'].get(), '587')
            finally:
                if app is not None:
                    app.window.destroy()
                settings_store.settings_path = orig  # type: ignore[method-assign]


class SmokeSmtpSendTests(unittest.TestCase):
    def test_smoke_local_smtp(self) -> None:
        from local_smtp_server import LocalSmtpServer

        srv = LocalSmtpServer()
        host, port = srv.start()
        try:
            raw = build_message(
                'inbound_normal',
                from_addr='smoke@local.test',
                to_addr='dest@local.test',
                oversize_bytes=0,
            )
            acct = MailAccount(
                host=host,
                port=port,
                encryption='plain',
                login='',
                password='',
            )
            mid, summary = send_smtp(
                acct, raw, 'smoke@local.test', 'dest@local.test'
            )
            self.assertIn('OK', summary.upper())
            self.assertTrue(mid.startswith('<'))
            self.assertEqual(srv.received_count, 1)
        finally:
            srv.stop()


if __name__ == '__main__':
    unittest.main(verbosity=2)