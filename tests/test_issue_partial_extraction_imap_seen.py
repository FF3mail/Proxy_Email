"""DEV-22 / partial inbound extraction: \\Seen, no delete (IMAP loop)."""
from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path  # pragma: allowlist secret
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]


def _load_daemon():
    from tests.test_issue_206_inbound_delete_after_delivery import _load_daemon as _ld

    return _ld()


def _msg(names, *, subject=None):
    from tests.test_inbound_multi_attach_split import _msg as _m

    return _m(names, subject=subject)


def _dto(maildir):
    from tests.test_inbound_multi_attach_split import _dto as _d

    return _d(maildir)


class PartialExtractionImapSeenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from tests.test_issue_206_inbound_delete_after_delivery import (
            FakeUidMailbox,
            _Msg,
        )

        cls.FakeUidMailbox = FakeUidMailbox
        cls._Msg = _Msg
        cls.mpd = _load_daemon()

    def setUp(self) -> None:
        from relationship_lookup import STATUS_MATCHED, RelationshipClassifyResult

        self._maildir_tmp = tempfile.TemporaryDirectory()
        maildir = Path(self._maildir_tmp.name) / 'Maildir'
        maildir.mkdir()
        self.handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        self.handler._validate_account_settings = lambda *_a, **_k: True
        journal = MagicMock()
        journal.write = MagicMock(return_value=1)
        self.handler._passage_journal = journal
        dto = _dto(str(maildir))
        classified = RelationshipClassifyResult(
            status=STATUS_MATCHED,
            dto=dto,
            relationship_id=1,
            referent_name='Test',
            client_name='client-a@example.test',
            local_mailbox='refloc1@example.test',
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

    def _partial_body(self) -> bytes:
        return _msg(['a.zip', 'evil.exe'], subject='a.zip')

    def _full_body(self) -> bytes:
        return _msg(['a.zip', 'b.zip'])

    def _poll(self, box) -> None:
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
        ), patch(
            'smtplib.SMTP', return_value=MagicMock()
        ), patch.object(
            self.handler, '_stream_file_via_smtp', side_effect=_stream
        ):
            self.handler.poll_external_imap(task)

    def test_a_partial_delivered_once_seen_no_delete(self) -> None:
        body = self._partial_body()
        box = self.FakeUidMailbox([self._Msg('10', body)])
        self._poll(box)
        msg = box.messages[0]
        self.assertTrue(msg.alive)
        self.assertIn('\\Seen', msg.flags)
        self.assertNotIn('\\Deleted', msg.flags)
        self.assertEqual(self.smtp_calls, [1])
        expunges = [c for c in box.calls if c[0] == 'EXPUNGE']
        self.assertEqual(expunges, [])
        self.assertNotIn(('PLAIN_EXPUNGE', ()), box.calls)

    def test_b_second_poll_does_not_redeliver(self) -> None:
        body = self._partial_body()
        box = self.FakeUidMailbox([self._Msg('10', body)])
        self._poll(box)
        self.assertEqual(self.smtp_calls, [1])
        self._poll(box)
        self.assertEqual(self.smtp_calls, [1])

    def test_c_all_parts_allowed_still_deleted(self) -> None:
        body = self._full_body()
        box = self.FakeUidMailbox([self._Msg('10', body)])
        self._poll(box)
        self.assertFalse(box.messages[0].alive)
        self.assertEqual(len(self.smtp_calls), 2)
        expunges = [c for c in box.calls if c[0] == 'EXPUNGE']
        self.assertEqual(expunges, [('EXPUNGE', ('10',))])

    def test_d_partial_fanout_failure_no_seen_no_delete(self) -> None:
        body = self._partial_body()
        box = self.FakeUidMailbox([self._Msg('10', body)])
        with patch.object(
            self.handler,
            '_stream_file_via_smtp',
            side_effect=RuntimeError('smtp down'),
        ):
            task = self.mpd.ImapTask({'id': 1, 'username': 'T'}, self._account())
            with tempfile.TemporaryDirectory() as tmp, patch.object(
                self.mpd.imaplib, 'IMAP4', return_value=box
            ), patch.object(self.mpd, 'TEMP_DIR', tmp), patch.object(
                self.handler, '_plain_auth_login', return_value='ref'
            ), patch.object(
                self.handler, '_plain_auth_password', return_value='x'
            ), patch('smtplib.SMTP', return_value=MagicMock()):
                self.handler.poll_external_imap(task)
        msg = box.messages[0]
        self.assertTrue(msg.alive)
        self.assertNotIn('\\Seen', msg.flags)
        self.assertNotIn('\\Deleted', msg.flags)

    def test_e_store_seen_failure_error_logged_no_delete(self) -> None:
        body = self._partial_body()
        box = self.FakeUidMailbox([self._Msg('10', body)])
        box.fail = 'seen'
        with self.assertLogs('mail-proxy', level='ERROR') as logs:
            self._poll(box)
        msg = box.messages[0]
        self.assertTrue(msg.alive)
        self.assertNotIn('\\Seen', msg.flags)
        self.assertTrue(
            any(
                'UID STORE Seen failed' in line and 'uid=10' in line
                for line in logs.output
            )
        )


class PartialExtractionFinalizeTest(unittest.TestCase):
    def test_partial_delivery_sets_seen_not_dispose(self) -> None:
        from relationship_routing import (
            InboundDeliveryPlan,
            InboundRoutingMode,
            finalize_inbound_process_result,
        )

        plan = InboundDeliveryPlan(
            mode=InboundRoutingMode.RELATIONSHIP_LIVE,
            local_rcpts=['local@example.test'],
            mail_from='local@example.test',
            relationship_id=5,
        )
        result = finalize_inbound_process_result(
            plan,
            True,
            partial_inbound_extraction=True,
            source_message_id='<mid@test>',
        )
        self.assertTrue(result.mark_imap_seen)
        self.assertFalse(result.dispose_imap)
        self.assertFalse(result.reprocess_on_delete_failure)


if __name__ == '__main__':
    logging.basicConfig(level=logging.DEBUG)
    unittest.main()