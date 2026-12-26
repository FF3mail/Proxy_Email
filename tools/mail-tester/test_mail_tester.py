#!/usr/bin/env python3
"""Unit tests for mail-tester message construction and settings."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from email import message_from_bytes, policy
from pathlib import Path
import tkinter as tk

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

    def test_oversize_default_wire_size_is_whole_message(self) -> None:
        target = 2 * 1024 * 1024
        raw = build_message(
            'inbound_oversize',
            from_addr='client@example.test',
            to_addr='referent@example.test',
            oversize_bytes=target,
            template_prefix='Re: ',
        )
        self.assertEqual(subject_of(raw), 'a.zip')
        self.assertEqual(list_attachment_names(raw), ['a.zip'])
        self.assertGreaterEqual(len(raw), target)
        self.assertLessEqual(len(raw), target + 256)
        self.assertGreater(len(raw), 1048576)
        self.assertLess(len(raw), 200 * 1024 * 1024)

    def test_oversize_field_sets_requested_wire_size(self) -> None:
        for target in (4096, 65536, 1048577):
            raw = build_message(
                'inbound_oversize',
                from_addr='client@example.test',
                to_addr='referent@example.test',
                oversize_bytes=target,
            )
            self.assertGreaterEqual(len(raw), target, target)
            self.assertLessEqual(len(raw), target + 256, (target, len(raw)))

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
                panel = app._widgets['client']['info'].get('1.0', tk.END)
                self.assertIn('Тема: a.zip', panel)
                self.assertIn('Размер письма:', panel)
                self.assertIn('байт', panel)
            finally:
                if app is not None:
                    app.window.destroy()
                settings_store.settings_path = orig  # type: ignore[method-assign]


class SentCopyStoreTests(unittest.TestCase):
    def test_save_writes_exact_eml_attachments_and_sha256(self) -> None:
        from datetime import datetime
        import hashlib

        from sent_store import save_sent_copy

        raw = build_message(
            'inbound_normal',
            from_addr='a@x.test',
            to_addr='b@x.test',
            oversize_bytes=0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            saved = save_sent_copy(
                raw,
                'inbound_normal',
                tmp,
                when=datetime(2026, 12, 25, 14, 30, 0),
            )
            self.assertEqual(saved.eml_path.read_bytes(), raw)
            self.assertTrue(saved.attachments_dir.is_dir())
            self.assertEqual(saved.attachments_dir.name, saved.eml_path.stem)
            att = saved.attachments_dir / 'a.zip'
            self.assertTrue(att.is_file())
            listing = saved.sha256_path.read_text(encoding='utf-8')
            self.assertIn(hashlib.sha256(raw).hexdigest(), listing)
            self.assertIn(hashlib.sha256(att.read_bytes()).hexdigest(), listing)
            self.assertIn('a.zip', listing)

    def test_unsafe_attachment_name_cannot_escape_folder(self) -> None:
        from email.mime.application import MIMEApplication
        from email.mime.multipart import MIMEMultipart

        from sent_store import extract_attachments, safe_attachment_filename, save_sent_copy

        self.assertEqual(safe_attachment_filename('../../Windows/evil.exe', 1), 'evil.exe')
        self.assertEqual(safe_attachment_filename(r'..\..\secret.exe', 1), 'secret.exe')
        self.assertEqual(safe_attachment_filename('C:/Windows/x.exe', 1), 'x.exe')
        self.assertNotIn('..', safe_attachment_filename('..', 3))

        mixed = MIMEMultipart()
        mixed['From'] = 'a@x.test'
        mixed['To'] = 'b@x.test'
        part = MIMEApplication(b'MZ', Name='../../escape.exe')
        part.add_header('Content-Disposition', 'attachment', filename='../../escape.exe')
        mixed.attach(part)
        raw = mixed.as_bytes()
        names = [name for name, _payload in extract_attachments(raw)]
        self.assertEqual(names, ['escape.exe'])
        with tempfile.TemporaryDirectory() as tmp:
            saved = save_sent_copy(raw, 'inbound_disallowed_ext', tmp)
            written = list(saved.attachments_dir.iterdir())
            self.assertEqual(len(written), 1)
            written[0].resolve().relative_to(saved.attachments_dir.resolve())
            self.assertEqual(written[0].name, 'escape.exe')
            self.assertFalse((Path(tmp) / 'escape.exe').exists())

    def test_disallowed_exe_attachment_stays_harmless_mz_bytes(self) -> None:
        from sent_store import extract_attachments

        raw = build_message(
            'inbound_disallowed_ext',
            from_addr='a@x.test',
            to_addr='b@x.test',
            oversize_bytes=0,
        )
        attachments = extract_attachments(raw)
        self.assertEqual(len(attachments), 1)
        name, payload = attachments[0]
        self.assertEqual(name, 'x.exe')
        self.assertEqual(payload, b'MZ')
        self.assertFalse(payload.startswith(b'MZ\x90'))

    def test_failed_send_saves_nothing(self) -> None:
        from unittest.mock import patch

        from mail_tester import MailTesterApp

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / 'mail_tester_settings.json'
            sent_dir = Path(tmp) / 'sent'
            orig = settings_store.settings_path
            settings_store.settings_path = lambda: settings_path  # type: ignore[method-assign]
            app = None
            try:
                app = MailTesterApp()
                app.window.update_idletasks()
                app._widgets['client']['login'].delete(0, 'end')
                app._widgets['client']['login'].insert(0, 'a@x.test')
                app._widgets['client']['to'].delete(0, 'end')
                app._widgets['client']['to'].insert(0, 'b@x.test')
                app._widgets['client']['host'].delete(0, 'end')
                app._widgets['client']['host'].insert(0, '127.0.0.1')
                app.entry_sent_dir.delete(0, 'end')
                app.entry_sent_dir.insert(0, str(sent_dir))
                with patch('mail_tester.deliver_client_message', side_effect=RuntimeError('smtp down')):
                    with patch('mail_tester.messagebox.showerror'):
                        app._send('client')
                leftovers = list(Path(tmp).rglob('*'))
                saved_files = [
                    p for p in leftovers if p.suffix in {'.eml', '.sha256'} or p.parent == sent_dir
                ]
                self.assertEqual(saved_files, [])
                self.assertFalse(sent_dir.exists())
            finally:
                if app is not None:
                    app.window.destroy()
                settings_store.settings_path = orig  # type: ignore[method-assign]

    def test_successful_append_saves_copy(self) -> None:
        from unittest.mock import patch

        from mail_tester import MailTesterApp

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / 'mail_tester_settings.json'
            sent_dir = Path(tmp) / 'sent'
            orig = settings_store.settings_path
            settings_store.settings_path = lambda: settings_path  # type: ignore[method-assign]
            app = None
            try:
                app = MailTesterApp()
                app.window.update_idletasks()
                app.var_imap_append.set(True)
                app._widgets['client']['login'].delete(0, 'end')
                app._widgets['client']['login'].insert(0, 'a@x.test')
                app._widgets['client']['to'].delete(0, 'end')
                app._widgets['client']['to'].insert(0, 'b@x.test')
                app._widgets['client']['referent_imap_host'].delete(0, 'end')
                app._widgets['client']['referent_imap_host'].insert(0, 'imap.example.test')
                app._widgets['client']['referent_imap_login'].delete(0, 'end')
                app._widgets['client']['referent_imap_login'].insert(0, 'ref@x.test')
                app.entry_sent_dir.delete(0, 'end')
                app.entry_sent_dir.insert(0, str(sent_dir))
                with patch(
                    'mail_tester.deliver_client_message',
                    return_value=('imap_append', '', 'IMAP APPEND INBOX OK'),
                ):
                    app._send('client')
                emls = list(sent_dir.glob('*.eml'))
                self.assertEqual(len(emls), 1)
                self.assertTrue(emls[0].name.endswith('_inbound_normal.eml'))
                self.assertTrue((sent_dir / (emls[0].stem + '.sha256')).is_file())
                self.assertTrue((sent_dir / emls[0].stem / 'a.zip').is_file())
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

    def test_smoke_local_smtp_auth_matches_saved_bytes(self) -> None:
        from local_smtp_server import LocalSmtpServer
        from sent_store import save_sent_copy

        user = 'tester'
        secret = 'local-test-secret'
        srv = LocalSmtpServer(username=user, password=secret)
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
                login=user,
                password=secret,
            )
            mid, summary = send_smtp(
                acct, raw, 'smoke@local.test', 'dest@local.test'
            )
            self.assertIn('OK', summary.upper())
            self.assertTrue(mid.startswith('<'))
            self.assertEqual(srv.received_count, 1)
            with tempfile.TemporaryDirectory() as tmp:
                saved = save_sent_copy(raw, 'inbound_normal', tmp)
                self.assertEqual(saved.eml_path.read_bytes(), srv.received_messages[0])
        finally:
            srv.stop()


if __name__ == '__main__':
    unittest.main(verbosity=2)