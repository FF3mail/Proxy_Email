#!/usr/bin/env python3
"""Issue #292 — inbound subject template passthrough (REB-6)."""

from __future__ import annotations

import email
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
from typing import List, Optional, Sequence, Tuple
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from attachment_policy import (
    InboundAttachmentClassification,
    classify_inbound_attachments,
)
from mail_passage_journal import (
    DISPOSAL_SUBJECT_TEMPLATE,
    DIRECTION_INBOUND,
    EVENT_DELIVERED,
    PassageJournalRecord,
)
from message_rebuild import rebuild_inbound_subject_template
from relationship_lookup import (
    STATUS_INACTIVE,
    STATUS_MATCHED,
    ClientRelationshipDTO,
    RelationshipClassifyResult,
)
from relationship_routing import (
    InboundDeliveryPlan,
    InboundRoutingMode,
    SKIP_NO_RELATIONSHIP,
)
from subject_templates import (
    INITIAL_SUBJECT_TEMPLATES,
    PASSTHROUGH_DELIVERED,
    PASSTHROUGH_NO_MATCH,
    PASSTHROUGH_RETRY,
    PASSTHROUGH_TEMPLATE_DB_ERROR,
    SubjectTemplateLoadError,
    SubjectTemplateStore,
    decode_subject_for_template_match,
    delivery_subject_from_raw,
    match_subject_template,
    subject_starts_with_template,
)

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
    name = f'mail_proxy_daemon_issue292_{id(object())}'
    spec = importlib.util.spec_from_file_location(name, str(DAEMON_SOURCE))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _dto() -> ClientRelationshipDTO:
    return ClientRelationshipDTO(
        relationship_id=3,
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
        },
        referent={'username': 'refloc1'},
    )


def _plain_msg(
    subject: str,
    *,
    body: str = 'Original body must not be forwarded.',
    attachment_name: Optional[str] = None,
) -> bytes:
    if attachment_name:
        mixed = MIMEMultipart('mixed', policy=policy.SMTP)
        mixed['Subject'] = subject
        mixed['From'] = 'client-a@lab-a.example.test'
        mixed.attach(MIMEText(body, 'plain', 'utf-8', policy=policy.SMTP))
        part = MIMEBase('application', 'octet-stream', policy=policy.SMTP)
        part.set_payload(b'zipdata')
        encoders.encode_base64(part)
        part.add_header('Content-Disposition', 'attachment', filename=attachment_name)
        mixed.attach(part)
        return mixed.as_bytes(policy=policy.SMTP)
    msg = MIMEText(body, 'plain', 'utf-8', policy=policy.SMTP)
    msg['Subject'] = subject
    msg['From'] = 'client-a@lab-a.example.test'
    return msg.as_bytes(policy=policy.SMTP)


class MockTemplateSource:
    def __init__(self, templates: Sequence[str]) -> None:
        self._templates = tuple(templates)

    def get_templates(self) -> tuple[str, ...]:
        return self._templates


class SubjectTemplateMatchTests(unittest.TestCase):
    def test_each_seed_template_matches(self) -> None:
        for tpl in INITIAL_SUBJECT_TEMPLATES:
            subj = f'{tpl}Auto reply'
            matched = subject_starts_with_template(
                decode_subject_for_template_match(subj), INITIAL_SUBJECT_TEMPLATES
            )
            self.assertEqual(matched, tpl, msg=tpl)

    def test_no_match_without_template_prefix(self) -> None:
        decoded = decode_subject_for_template_match('Fwd: hello')
        self.assertIsNone(subject_starts_with_template(decoded, INITIAL_SUBJECT_TEMPLATES))

    def test_case_sensitive_re_vs_re(self) -> None:
        decoded_lower = decode_subject_for_template_match('Re: hi')
        decoded_upper = decode_subject_for_template_match('RE: hi')
        self.assertEqual(
            subject_starts_with_template(decoded_lower, INITIAL_SUBJECT_TEMPLATES),
            'Re:',
        )
        self.assertEqual(
            subject_starts_with_template(decoded_upper, INITIAL_SUBJECT_TEMPLATES),
            'RE:',
        )
        self.assertIsNone(
            subject_starts_with_template(decoded_lower, ('RE:',))
        )

    def test_re_colon_without_space_after_prefix_still_matches(self) -> None:
        raw = _plain_msg('Re:NoSpace')
        matched = match_subject_template(
            raw, MockTemplateSource(INITIAL_SUBJECT_TEMPLATES)
        )
        self.assertEqual(matched, 'Re:')

    def test_leading_space_does_not_match(self) -> None:
        decoded = decode_subject_for_template_match(' Re: spaced')
        self.assertIsNone(
            subject_starts_with_template(decoded, INITIAL_SUBJECT_TEMPLATES)
        )

    def test_rfc2047_encoded_subject(self) -> None:
        encoded = '=?utf-8?Q?Re=3A?= follow-up'
        raw = _plain_msg(encoded)
        self.assertEqual(
            match_subject_template(raw, MockTemplateSource(INITIAL_SUBJECT_TEMPLATES)),
            'Re:',
        )

    def test_folded_encoded_subject(self) -> None:
        raw = (
            b'From: client-a@lab-a.example.test\r\n'
            b'To: referent-a@lab-a.example.test\r\n'
            b'Subject: =?utf-8?Q?Re=3A?=\r\n'
            b' =follow\r\n'
            b'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            b'body\r\n'
        )
        self.assertEqual(
            match_subject_template(raw, MockTemplateSource(INITIAL_SUBJECT_TEMPLATES)),
            'Re:',
        )

    def test_control_characters_stripped_in_delivery_subject(self) -> None:
        cleaned = delivery_subject_from_raw('Re:\x00\x01visible')
        self.assertEqual(cleaned, 'Re:visible')

    def test_empty_template_table_never_matches(self) -> None:
        raw = _plain_msg('Re: hello')
        self.assertIsNone(
            match_subject_template(raw, MockTemplateSource(()))
        )


class SubjectTemplateRebuildTests(unittest.TestCase):
    def test_delivered_letter_empty_text_no_attachment(self) -> None:
        raw = _plain_msg('Re: ping')
        with tempfile.TemporaryDirectory() as tmp:
            result = rebuild_inbound_subject_template(raw, _dto(), temp_dir=tmp)
            self.assertTrue(result.success)
            assert result.temp_path is not None
            rebuilt = result.temp_path.read_bytes()
        msg = email.message_from_bytes(rebuilt, policy=policy.SMTP)
        self.assertEqual(msg['From'], 'clientloc1@testvps.loc')
        self.assertEqual(msg['To'], 'refloc1@testvps.loc')
        self.assertNotIn('X-', ' '.join(msg.keys()))
        body = msg.get_payload(decode=True)
        if msg.is_multipart():
            texts = [
                p.get_payload(decode=True)
                for p in msg.get_payload()
                if p.get_content_type() == 'text/plain'
            ]
            self.assertEqual(texts, [b''])
            attach_parts = [
                p
                for p in msg.get_payload()
                if p.get_content_disposition() == 'attachment'
            ]
            self.assertEqual(attach_parts, [])
        else:
            self.assertEqual(body, b'')


class SubjectTemplateCacheTests(unittest.TestCase):
    def test_cache_expires_within_30_seconds(self) -> None:
        clock = MagicMock(side_effect=[0.0, 0.0, 25.0, 31.0, 31.0])
        db = MagicMock()
        conn = MagicMock()
        cursor = MagicMock()
        cursor.fetchall.side_effect = [
            [('Re:',)],
            [('Re:',), ('RE:',)],
        ]
        conn.cursor.return_value = cursor
        db.get_connection.return_value = conn
        store = SubjectTemplateStore(db, ttl_sec=30.0, clock=clock)
        self.assertEqual(store.get_templates(), ('Re:',))
        self.assertEqual(store.get_templates(), ('Re:',))
        cursor.execute.assert_called_once()
        self.assertEqual(store.get_templates(), ('Re:', 'RE:'))
        self.assertEqual(cursor.execute.call_count, 2)

    def test_load_error_propagates(self) -> None:
        db = MagicMock()
        db.get_connection.side_effect = RuntimeError('db down')
        store = SubjectTemplateStore(db)
        with self.assertRaises(SubjectTemplateLoadError):
            store.get_templates()


class Issue292DaemonIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def _plan(self) -> InboundDeliveryPlan:
        return InboundDeliveryPlan(
            mode=InboundRoutingMode.RELATIONSHIP_LIVE,
            mail_from='clientloc1@testvps.loc',
            relationship_id=3,
            local_rcpts=['refloc1@testvps.loc'],
            local_target_email='refloc1@testvps.loc',
            local_mailbox='refloc1@testvps.loc',
            local_client_maildir='/var/vmail/clientloc1/Maildir',
            referent_name='refloc1',
            client_name='client-a@lab-a.example.test',
            external_mailbox='referent-a@lab-a.example.test',
        )

    def _handler(self) -> MagicMock:
        handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        handler._subject_templates = MockTemplateSource(INITIAL_SUBJECT_TEMPLATES)
        handler._relationship_lookup = MagicMock()
        handler._relationship_lookup.classify_inbound.return_value = (
            RelationshipClassifyResult(
                status=STATUS_MATCHED,
                relationship_id=3,
                dto=_dto(),
            )
        )
        handler._relationship_inactive_leave_in_place = MagicMock(return_value=False)
        handler._passage_journal = MagicMock()
        handler._stream_file_via_smtp = MagicMock(return_value=True)
        return handler

    def test_zero_attachments_subject_match_delivers_and_journals(self) -> None:
        raw = _plain_msg('Re: thanks')
        handler = self._handler()
        journal_calls: List[dict] = []

        def capture_journal(_journal, **kwargs) -> int:
            journal_calls.append(kwargs)
            return 1

        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(raw)
            mail_path = Path(tmp.name)
        try:
            with patch.object(
                self.mpd, 'journal_delivered', side_effect=capture_journal
            ):
                outcome = handler._deliver_inbound_subject_template_passthrough(
                    smtp=MagicMock(),
                    raw_bytes=raw,
                    mail_file=mail_path,
                    plan=self._plan(),
                    account_id=1,
                    from_addr='client-a@lab-a.example.test',
                    referent_data={'username': 'refloc1'},
                    source_message_id='<mid@test>',
                )
        finally:
            mail_path.unlink(missing_ok=True)
        self.assertEqual(outcome, PASSTHROUGH_DELIVERED)
        self.assertEqual(len(journal_calls), 1)
        rec = journal_calls[0]
        self.assertEqual(rec['direction'], DIRECTION_INBOUND)
        self.assertEqual(rec['disposal_reason'], DISPOSAL_SUBJECT_TEMPLATE)
        self.assertFalse(rec['notified'])
        handler._stream_file_via_smtp.assert_called_once()

    def test_zero_attachments_no_match_not_delivered(self) -> None:
        handler = self._handler()
        raw = _plain_msg('Hello without template')
        outcome = handler._deliver_inbound_subject_template_passthrough(
            smtp=MagicMock(),
            raw_bytes=raw,
            mail_file=Path('/tmp/unused'),
            plan=self._plan(),
            account_id=1,
            from_addr='client-a@lab-a.example.test',
            referent_data={'username': 'refloc1'},
        )
        self.assertEqual(outcome, PASSTHROUGH_NO_MATCH)
        handler._stream_file_via_smtp.assert_not_called()

    def test_template_db_error_leaves_letter(self) -> None:
        handler = self._handler()
        handler._subject_templates = MagicMock()
        handler._subject_templates.get_templates.side_effect = (
            SubjectTemplateLoadError('down')
        )
        raw = _plain_msg('Re: x')
        outcome = handler._deliver_inbound_subject_template_passthrough(
            smtp=None,
            raw_bytes=raw,
            mail_file=Path('/tmp/unused'),
            plan=self._plan(),
            account_id=1,
            from_addr='client-a@lab-a.example.test',
            referent_data={'username': 'refloc1'},
        )
        self.assertEqual(outcome, PASSTHROUGH_TEMPLATE_DB_ERROR)

    def test_matched_smtp_failure_returns_retry(self) -> None:
        handler = self._handler()
        handler._stream_file_via_smtp = MagicMock(return_value=False)
        raw = _plain_msg('Re: smtp fail')
        outcome = handler._deliver_inbound_subject_template_passthrough(
            smtp=MagicMock(),
            raw_bytes=raw,
            mail_file=Path('/tmp/unused'),
            plan=self._plan(),
            account_id=1,
            from_addr='client-a@lab-a.example.test',
            referent_data={'username': 'refloc1'},
        )
        self.assertEqual(outcome, PASSTHROUGH_RETRY)

    def test_matched_journal_failure_returns_retry(self) -> None:
        handler = self._handler()
        with patch.object(self.mpd, 'journal_delivered', side_effect=RuntimeError('db')):
            outcome = handler._deliver_inbound_subject_template_passthrough(
                smtp=MagicMock(),
                raw_bytes=_plain_msg('Re: journal'),
                mail_file=Path('/tmp/unused'),
                plan=self._plan(),
                account_id=1,
                from_addr='client-a@lab-a.example.test',
                referent_data={'username': 'refloc1'},
            )
        self.assertEqual(outcome, PASSTHROUGH_RETRY)

    def test_matched_rebuild_failure_returns_retry(self) -> None:
        handler = self._handler()
        with patch.object(
            self.mpd,
            'rebuild_inbound_subject_template',
            return_value=MagicMock(success=False, temp_path=None, error='malformed_mime'),
        ):
            outcome = handler._deliver_inbound_subject_template_passthrough(
                smtp=MagicMock(),
                raw_bytes=_plain_msg('Re: bad'),
                mail_file=Path('/tmp/unused'),
                plan=self._plan(),
                account_id=1,
                from_addr='client-a@lab-a.example.test',
                referent_data={'username': 'refloc1'},
            )
        self.assertEqual(outcome, PASSTHROUGH_RETRY)

    def test_matched_inactive_on_second_check_returns_retry(self) -> None:
        handler = self._handler()
        handler._relationship_lookup.classify_inbound.return_value = (
            RelationshipClassifyResult(
                status=STATUS_INACTIVE,
                relationship_id=3,
                dto=None,
            )
        )
        outcome = handler._deliver_inbound_subject_template_passthrough(
            smtp=MagicMock(),
            raw_bytes=_plain_msg('Re: inactive'),
            mail_file=Path('/tmp/unused'),
            plan=self._plan(),
            account_id=1,
            from_addr='client-a@lab-a.example.test',
            referent_data={'username': 'refloc1'},
        )
        self.assertEqual(outcome, PASSTHROUGH_RETRY)
        handler._stream_file_via_smtp.assert_not_called()

    def test_attachment_message_not_zero_attachments_class(self) -> None:
        raw = _plain_msg('Re: a.zip', attachment_name='a.zip')
        classification = classify_inbound_attachments(raw)
        self.assertGreater(classification.total_count, 0)
        self.assertNotEqual(classification.reason, 'zero_attachments')


class Issue292InboundProcessHookTests(unittest.TestCase):
    """zero_attachments hook must not dispose when template matched but delivery failed."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def _active_plan(self) -> InboundDeliveryPlan:
        return InboundDeliveryPlan(
            mode=InboundRoutingMode.RELATIONSHIP_LIVE,
            mail_from='clientloc1@testvps.loc',
            local_rcpts=['refloc1@testvps.loc'],
            relationship_id=3,
            local_target_email='refloc1@testvps.loc',
            local_mailbox='refloc1@testvps.loc',
            referent_name='refloc1',
            client_name='client-a@lab-a.example.test',
            external_mailbox='referent-a@lab-a.example.test',
        )

    def _deliver_zero_attachments(
        self,
        handler,
        *,
        mail_path: Path,
        passthrough_outcome: str | None = None,
    ):
        zero = InboundAttachmentClassification(
            status='invalid',
            reason='zero_attachments',
            total_count=0,
        )
        referent = {'username': 'refloc1'}
        account = {'id': 1, 'email': 'referent-a@lab-a.example.test'}
        if passthrough_outcome is not None:
            handler._deliver_inbound_subject_template_passthrough = MagicMock(
                return_value=passthrough_outcome
            )
        with patch.object(
            self.mpd, 'plan_inbound_delivery', return_value=self._active_plan()
        ):
            with patch.object(
                self.mpd, 'classify_inbound_attachments', return_value=zero
            ):
                with patch.object(self.mpd, 'journal_disposed') as disposed:
                    result = handler._deliver_to_local_smtp(
                        mail_path, referent, account
                    )
        return result, disposed

    def _handler_real(self):
        handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        handler._relationship_lookup = MagicMock()
        handler._relationship_lookup.classify_inbound.return_value = (
            RelationshipClassifyResult(
                status=STATUS_MATCHED,
                relationship_id=3,
                dto=_dto(),
            )
        )
        handler._relationship_inactive_leave_in_place = MagicMock(return_value=False)
        handler._passage_journal = MagicMock()
        handler._subject_templates = MockTemplateSource(INITIAL_SUBJECT_TEMPLATES)
        handler._stream_file_via_smtp = MagicMock(return_value=False)
        return handler

    def test_delivered_disposes_source(self) -> None:
        handler = MagicMock(spec=self.mpd.MailHandler)
        handler._deliver_inbound_subject_template_passthrough = MagicMock(
            return_value=PASSTHROUGH_DELIVERED
        )
        handler._deliver_to_local_smtp = self.mpd.MailHandler._deliver_to_local_smtp.__get__(
            handler, self.mpd.MailHandler
        )
        handler._relationship_lookup = MagicMock()
        handler._passage_journal = MagicMock()
        handler._relationship_inactive_leave_in_place = MagicMock(return_value=False)
        raw = _plain_msg('Re: x')
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(raw)
            path = Path(tmp.name)
        try:
            result, disposed = self._deliver_zero_attachments(
                handler, mail_path=path, passthrough_outcome=PASSTHROUGH_DELIVERED
            )
        finally:
            path.unlink(missing_ok=True)
        self.assertTrue(result.local_delivered)
        self.assertTrue(result.dispose_imap)
        disposed.assert_not_called()

    def test_retry_outcomes_leave_message_without_dispose(self) -> None:
        raw = _plain_msg('Re: fail')
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(raw)
            path = Path(tmp.name)
        try:
            for outcome in (
                PASSTHROUGH_RETRY,
                PASSTHROUGH_TEMPLATE_DB_ERROR,
            ):
                with self.subTest(outcome=outcome):
                    handler = MagicMock(spec=self.mpd.MailHandler)
                    handler._deliver_to_local_smtp = (
                        self.mpd.MailHandler._deliver_to_local_smtp.__get__(
                            handler, self.mpd.MailHandler
                        )
                    )
                    handler._relationship_lookup = MagicMock()
                    handler._passage_journal = MagicMock()
                    handler._relationship_inactive_leave_in_place = MagicMock(
                        return_value=False
                    )
                    result, disposed = self._deliver_zero_attachments(
                        handler, mail_path=path, passthrough_outcome=outcome
                    )
                    self.assertFalse(result.local_delivered)
                    self.assertFalse(result.dispose_imap)
                    disposed.assert_not_called()
        finally:
            path.unlink(missing_ok=True)

    def test_no_match_still_disposes(self) -> None:
        handler = MagicMock(spec=self.mpd.MailHandler)
        handler._deliver_to_local_smtp = self.mpd.MailHandler._deliver_to_local_smtp.__get__(
            handler, self.mpd.MailHandler
        )
        handler._relationship_lookup = MagicMock()
        handler._passage_journal = MagicMock()
        handler._relationship_inactive_leave_in_place = MagicMock(return_value=False)
        raw = _plain_msg('No template here')
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(raw)
            path = Path(tmp.name)
        try:
            result, disposed = self._deliver_zero_attachments(
                handler, mail_path=path, passthrough_outcome=PASSTHROUGH_NO_MATCH
            )
        finally:
            path.unlink(missing_ok=True)
        self.assertFalse(result.local_delivered)
        self.assertTrue(result.dispose_imap)
        disposed.assert_called_once()

    def test_matched_smtp_failure_hook_no_dispose(self) -> None:
        handler = self._handler_real()
        raw = _plain_msg('Re: smtp')
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(raw)
            path = Path(tmp.name)
        try:
            result, disposed = self._deliver_zero_attachments(handler, mail_path=path)
        finally:
            path.unlink(missing_ok=True)
        self.assertFalse(result.local_delivered)
        self.assertFalse(result.dispose_imap)
        disposed.assert_not_called()


if __name__ == '__main__':
    unittest.main()