"""Inbound signed/encrypted mail: one skipped journal row, \\Seen, no delete."""
from __future__ import annotations

import email
import logging
import tempfile
import unittest
from email import policy
from email.mime.application import MIMEApplication
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from unittest.mock import MagicMock, patch

from attachment_policy import classify_inbound_attachments
from relationship_lookup import STATUS_MATCHED, RelationshipClassifyResult
from tests.test_inbound_multi_attach_split import _dto, _msg
from tests.test_issue_206_inbound_delete_after_delivery import (
    FakeUidMailbox,
    _Msg,
    _load_daemon,
)


def _signed_with(*parts) -> bytes:
    signed = MIMEMultipart('signed', protocol='application/pkcs7-signature')
    signed['From'] = 'client-a@lab-a.example.test'
    signed['To'] = 'referent-a@lab-a.example.test'
    signed['Subject'] = 'signed'
    signed['Message-ID'] = '<signed@test>'
    for part in parts:
        signed.attach(part)
    sig = MIMEBase('application', 'pkcs7-signature')
    sig.set_payload(b'sig')
    signed.attach(sig)
    return signed.as_bytes()


def _opaque_p7m() -> bytes:
    part = MIMEBase('application', 'x-pkcs7-mime')
    part['Content-Disposition'] = 'attachment; filename="smime.p7m"'
    part.set_payload(b'cipher')
    part['From'] = 'client-a@lab-a.example.test'
    part['To'] = 'referent-a@lab-a.example.test'
    part['Subject'] = 'opaque'
    part['Message-ID'] = '<p7m@test>'
    return part.as_bytes()


def _pgp_encrypted() -> bytes:
    enc = MIMEMultipart('encrypted', protocol='application/pgp-encrypted')
    enc['From'] = 'client-a@lab-a.example.test'
    enc['To'] = 'referent-a@lab-a.example.test'
    enc['Subject'] = 'pgp'
    enc['Message-ID'] = '<pgp@test>'
    ver = MIMEBase('application', 'pgp-encrypted')
    ver.set_payload(b'Version: 1')
    data = MIMEApplication(b'pgp-data', _subtype='octet-stream')
    enc.attach(ver)
    enc.attach(data)
    return enc.as_bytes()


class ClassifySignedEncryptedTest(unittest.TestCase):
    def test_signed_text_only(self) -> None:
        raw = _signed_with(MIMEText('hello', 'plain'))
        result = classify_inbound_attachments(raw)
        self.assertTrue(result.is_invalid)
        self.assertEqual(result.reason, 'signed_or_encrypted')

    def test_signed_with_zip(self) -> None:
        zip_part = MIMEApplication(b'PK', _subtype='zip')
        zip_part.add_header('Content-Disposition', 'attachment', filename='a.zip')
        result = classify_inbound_attachments(_signed_with(zip_part))
        self.assertEqual(result.reason, 'signed_or_encrypted')
        self.assertFalse(result.may_deliver)

    def test_opaque_x_pkcs7(self) -> None:
        result = classify_inbound_attachments(_opaque_p7m())
        self.assertEqual(result.reason, 'signed_or_encrypted')

    def test_pgp_encrypted(self) -> None:
        result = classify_inbound_attachments(_pgp_encrypted())
        self.assertEqual(result.reason, 'signed_or_encrypted')

    def test_plain_zip_unaffected(self) -> None:
        result = classify_inbound_attachments(_msg(['a.zip']))
        self.assertTrue(result.may_deliver)
        self.assertNotEqual(result.reason, 'signed_or_encrypted')


class SignedEncryptedImapLoopTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def setUp(self) -> None:
        self._maildir_tmp = tempfile.TemporaryDirectory()
        maildir = Path(self._maildir_tmp.name) / 'Maildir'
        maildir.mkdir()
        self.handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        self.handler._validate_account_settings = lambda *_a, **_k: True
        self.journal = MagicMock()
        self.journal.write = MagicMock(return_value=1)
        self.handler._passage_journal = self.journal
        dto = _dto(str(maildir))
        classified = RelationshipClassifyResult(
            status=STATUS_MATCHED,
            dto=dto,
            relationship_id=1,
            referent_name='Test',
            client_name='client-a@example.test',
            local_mailbox='refloc1@testvps.loc',
            external_mailbox='client-a@example.test',
        )
        self.handler._relationship_lookup = MagicMock()
        self.handler._relationship_lookup.classify_inbound = MagicMock(
            return_value=classified
        )
        self.handler._relationship_lookup.resolve_inbound = MagicMock(return_value=dto)
        self.smtp_calls: list[int] = []

    def tearDown(self) -> None:
        self._maildir_tmp.cleanup()

    def _account(self) -> dict:
        return {
            'id': 7,
            'email': 'ref@example.test',
            'imap_encryption': 'none',
            'imap_host': 'imap.example.test',
            'imap_port': 143,
            'auth_type': 'plain',
            'login': 'ref',
            'password': 'x',
        }

    def _poll(self, box: FakeUidMailbox) -> None:
        task = self.mpd.ImapTask({'id': 1, 'username': 'T'}, self._account())

        def _stream(*_a, **_k):
            self.smtp_calls.append(1)
            return True

        with tempfile.TemporaryDirectory() as tmp, patch.object(
            self.mpd.imaplib, 'IMAP4', return_value=box
        ), patch.object(self.mpd, 'TEMP_DIR', tmp), patch.object(
            self.handler, '_plain_auth_login', return_value='ref'
        ), patch.object(
            self.handler, '_plain_auth_password', return_value='x'
        ), patch('smtplib.SMTP', return_value=MagicMock()), patch.object(
            self.handler, '_stream_file_via_smtp', side_effect=_stream
        ):
            self.handler.poll_external_imap(task)

    def _journal_reasons(self) -> list:
        reasons = []
        for call in self.journal.write.call_args_list:
            record = call.args[0] if call.args else call.kwargs.get('record')
            reasons.append(getattr(record, 'disposal_reason', None))
        return reasons

    def test_loop_seen_one_row_no_smtp(self) -> None:
        box = FakeUidMailbox([_Msg('10', _signed_with(MIMEText('hi', 'plain')))])
        self._poll(box)
        msg = box.messages[0]
        self.assertTrue(msg.alive)
        self.assertIn('\\Seen', msg.flags)
        self.assertNotIn('\\Deleted', msg.flags)
        self.assertEqual(self.smtp_calls, [])
        self.assertEqual(
            [c for c in box.calls if c[0] == 'EXPUNGE'],
            [],
        )
        self.assertEqual(self._journal_reasons(), ['signed_or_encrypted'])

    def test_second_poll_no_new_row(self) -> None:
        box = FakeUidMailbox([_Msg('10', _opaque_p7m())])
        self._poll(box)
        self._poll(box)
        self.assertEqual(self.journal.write.call_count, 1)
        self.assertEqual(self.smtp_calls, [])

    def test_store_seen_failure_logs_and_keeps_message(self) -> None:
        box = FakeUidMailbox([_Msg('10', _pgp_encrypted())])
        box.fail = 'seen'
        with self.assertLogs('mail-proxy', level='ERROR') as logs:
            self._poll(box)
        self.assertTrue(box.messages[0].alive)
        self.assertNotIn('\\Deleted', box.messages[0].flags)
        self.assertTrue(
            any('UID STORE Seen failed' in line and 'uid=10' in line for line in logs.output)
        )

    def test_exe_only_still_disposed(self) -> None:
        box = FakeUidMailbox([_Msg('10', _msg(['evil.exe'], subject='no-check'))])
        self._poll(box)
        self.assertFalse(box.messages[0].alive)
        self.assertIn('disallowed_extension', self._journal_reasons())


if __name__ == '__main__':
    logging.basicConfig(level=logging.DEBUG)
    unittest.main()
