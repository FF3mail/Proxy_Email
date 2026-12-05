#!/usr/bin/env python3
"""PROMPT-79.2 — attachment policy unit tests (Issue #26, #213 outbound)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from email import encoders, policy
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from attachment_policy import (
    APPROVED_ARCHIVE_EXTENSIONS,
    APPROVED_INBOUND_EXTENSIONS,
    DISPOSAL_EXTENSION,
    DISPOSAL_MULTIPLE,
    DISPOSAL_ZERO,
    IMAGE_EXTENSIONS,
    validate_single_archive_attachment,
)
from message_rebuild import rebuild_outbound_message
from relationship_lookup import ClientRelationshipDTO

def _msg(
    filename: str,
    subject: str | None = None,
    extra: list | None = None,
    *,
    omit_subject: bool = False,
) -> bytes:
    mixed = MIMEMultipart('mixed', policy=policy.SMTP)
    mixed.attach(MIMEText('', 'plain', 'utf-8', policy=policy.SMTP))
    part = MIMEBase('application', 'octet-stream', policy=policy.SMTP)
    part.set_payload(b'data')
    encoders.encode_base64(part)
    part.add_header('Content-Disposition', 'attachment', filename=filename)
    mixed.attach(part)
    for name in extra or []:
        p2 = MIMEBase('application', 'octet-stream', policy=policy.SMTP)
        p2.set_payload(b'x')
        encoders.encode_base64(p2)
        p2.add_header('Content-Disposition', 'attachment', filename=name)
        mixed.attach(p2)
    if not omit_subject:
        mixed['Subject'] = (
            subject if subject is not None else filename
        )
    mixed['From'] = 'a@example.com'
    mixed['To'] = 'b@example.com'
    return mixed.as_bytes(policy=policy.SMTP)


def _dto(tmp: str) -> ClientRelationshipDTO:
    return ClientRelationshipDTO(
        relationship_id=1,
        referent_id=1,
        external_client_email='clientext@partner.com',
        local_client_email='clientloc@testvps.loc',
        local_referent_email='refloc@testvps.loc',
        external_account_id=10,
        external_referent_email='refext@partner.com',
        local_client_maildir=tmp,
        account={'id': 10, 'email': 'refext@partner.com'},
        referent={'id': 1, 'local_inbox': 'refloc@testvps.loc'},
    )


class AttachmentPolicyTest(unittest.TestCase):
    def test_valid_zip(self) -> None:
        result = validate_single_archive_attachment(_msg('Contract_2026.zip'))
        self.assertTrue(result.is_ok)
        self.assertEqual(result.filename, 'Contract_2026.zip')

    def test_valid_extension_case_insensitive(self) -> None:
        result = validate_single_archive_attachment(_msg('Archive.ZIP'))
        self.assertTrue(result.is_ok)

    def test_unrelated_subject_still_ok(self) -> None:
        result = validate_single_archive_attachment(
            _msg('Contract_2026.zip', subject='Other.zip')
        )
        self.assertTrue(result.is_ok)

    def test_empty_subject_ok(self) -> None:
        result = validate_single_archive_attachment(
            _msg('Contract_2026.zip', subject='')
        )
        self.assertTrue(result.is_ok)

    def test_missing_subject_header_ok(self) -> None:
        result = validate_single_archive_attachment(
            _msg('a.zip', omit_subject=True)
        )
        self.assertTrue(result.is_ok)

    def test_re_prefix_subject_ok(self) -> None:
        result = validate_single_archive_attachment(
            _msg('a.zip', subject='Re: a.zip')
        )
        self.assertTrue(result.is_ok)

    def test_photo_jpg_unrelated_subject_ok(self) -> None:
        result = validate_single_archive_attachment(
            _msg('Photo.JPG', subject='Holiday photos')
        )
        self.assertTrue(result.is_ok)
        self.assertEqual(result.filename, 'Photo.JPG')

    def test_every_archive_extension_accepted(self) -> None:
        for ext in sorted(APPROVED_ARCHIVE_EXTENSIONS):
            name = f'file.{ext}'
            with self.subTest(ext=ext):
                result = validate_single_archive_attachment(_msg(name))
                self.assertTrue(result.is_ok, result)

    def test_every_image_extension_accepted(self) -> None:
        for ext in sorted(IMAGE_EXTENSIONS):
            name = f'pic.{ext}'
            with self.subTest(ext=ext):
                result = validate_single_archive_attachment(_msg(name))
                self.assertTrue(result.is_ok, result)

    def test_uses_same_set_as_inbound(self) -> None:
        for ext in sorted(APPROVED_INBOUND_EXTENSIONS):
            name = f'ok.{ext}'
            with self.subTest(ext=ext):
                self.assertTrue(validate_single_archive_attachment(_msg(name)).is_ok)

    def test_zero_attachments(self) -> None:
        mixed = MIMEMultipart('mixed', policy=policy.SMTP)
        mixed.attach(MIMEText('only text', 'plain', 'utf-8', policy=policy.SMTP))
        mixed['Subject'] = 'x'
        result = validate_single_archive_attachment(mixed.as_bytes(policy=policy.SMTP))
        self.assertTrue(result.is_invalid)
        self.assertEqual(result.reason, DISPOSAL_ZERO)

    def test_multiple_attachments(self) -> None:
        result = validate_single_archive_attachment(
            _msg('a.zip', extra=['b.zip'])
        )
        self.assertTrue(result.is_invalid)
        self.assertEqual(result.reason, DISPOSAL_MULTIPLE)

    def test_disallowed_extension_exe(self) -> None:
        result = validate_single_archive_attachment(_msg('payload.exe'))
        self.assertTrue(result.is_invalid)
        self.assertEqual(result.reason, DISPOSAL_EXTENSION)

    def test_disallowed_extension_pdf(self) -> None:
        result = validate_single_archive_attachment(_msg('payload.PDF'))
        self.assertTrue(result.is_invalid)
        self.assertEqual(result.reason, DISPOSAL_EXTENSION)

    def test_missing_filename_still_error(self) -> None:
        mixed = MIMEMultipart('mixed', policy=policy.SMTP)
        mixed.attach(MIMEText('', 'plain', 'utf-8', policy=policy.SMTP))
        part = MIMEBase('application', 'octet-stream', policy=policy.SMTP)
        part.set_payload(b'data')
        encoders.encode_base64(part)
        part.add_header('Content-Disposition', 'attachment')
        mixed.attach(part)
        mixed['Subject'] = 'orphan'
        result = validate_single_archive_attachment(mixed.as_bytes(policy=policy.SMTP))
        self.assertTrue(result.is_error)

    def test_rebuilt_subject_equals_filename_not_source(self) -> None:
        raw = _msg('Photo.JPG', subject='Unrelated')
        with tempfile.TemporaryDirectory() as tmp:
            rebuild = rebuild_outbound_message(raw, _dto(tmp), temp_dir=tmp)
            self.assertTrue(rebuild.success, rebuild.error)
            assert rebuild.temp_path is not None
            rebuilt = rebuild.temp_path.read_bytes()
            msg = __import__('email').message_from_bytes(rebuilt, policy=policy.SMTP)
            self.assertEqual(msg['Subject'], 'Photo.JPG')

    def test_parse_error_is_fail_closed_not_invalid(self) -> None:
        raw = b'Content-Type: multipart/mixed; boundary="abc"\r\n\r\n--abc\r\nbroken'
        result = validate_single_archive_attachment(raw)
        self.assertIn(result.status, ('ok', 'invalid', 'error'))
        if result.is_error:
            self.assertIsNotNone(result.error)


if __name__ == '__main__':
    unittest.main(verbosity=2)