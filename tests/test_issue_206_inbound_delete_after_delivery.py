"""INB-3 / issue #206: delete the source mail by UID after delivery."""
from __future__ import annotations

import importlib.util
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]


def _load_daemon():
    watchdog_mod = types.ModuleType('watchdog')
    watchdog_events = types.ModuleType('watchdog.events')
    watchdog_events.FileSystemEventHandler = object
    watchdog_observers = types.ModuleType('watchdog.observers')
    watchdog_observers.Observer = MagicMock
    sys.modules.setdefault('watchdog', watchdog_mod)
    sys.modules.setdefault('watchdog.events', watchdog_events)
    sys.modules.setdefault('watchdog.observers', watchdog_observers)
    spec = importlib.util.spec_from_file_location(
        'mail_proxy_daemon_issue_206',
        str(ROOT / 'mail-proxy-daemon.py'),
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _Msg:
    def __init__(self, uid: str, body: bytes = b'Subject: a.zip\r\n\r\n') -> None:
        self.uid = uid
        self.body = body
        self.flags: set[str] = set()
        self.alive = True


class FakeUidMailbox:
    """Tracks flags and shifts sequence numbers when a message is expunged."""

    def __init__(self, messages: list[_Msg], *, uidplus: bool = True) -> None:
        self.messages = messages
        self.uidplus = uidplus
        self.fail: str | None = None
        self.calls: list[tuple] = []
        self.capability_reads = 0

    def _alive(self) -> list[_Msg]:
        return [m for m in self.messages if m.alive]

    def _by_uid(self, uid: str) -> _Msg | None:
        for message in self._alive():
            if message.uid == str(uid):
                return message
        return None

    def login(self, *_a, **_k):
        return 'OK', []

    def select(self, *_a, **_k):
        return 'OK', [b'1']

    def close(self):
        return 'OK', []

    def logout(self):
        return 'OK', []

    def capability(self):
        self.capability_reads += 1
        if self.fail == 'capability':
            raise ConnectionError('capability failed')
        caps = b'IMAP4rev1 UIDPLUS' if self.uidplus else b'IMAP4rev1'
        return 'OK', [caps]

    def uid(self, cmd, *args):
        command = cmd.upper()
        if self.fail == 'disconnect' and command in ('STORE', 'EXPUNGE'):
            raise ConnectionError('connection lost')
        self.calls.append((command, args))
        if command == 'SEARCH':
            crit = args[-1]
            rows = self._alive()
            if crit == 'UNSEEN':
                ids = [m.uid for m in rows if '\\Seen' not in m.flags]
            elif crit == 'DELETED':
                ids = [m.uid for m in rows if '\\Deleted' in m.flags]
            else:
                ids = []
            return 'OK', [' '.join(ids).encode()]
        if command == 'STORE':
            uid, item, flags = args
            if (
                self.fail == 'seen'
                and 'Seen' in flags
                and str(item).startswith('+')
            ):
                return 'NO', [b'']
            if (
                self.fail == 'deleted'
                and 'Deleted' in flags
                and str(item).startswith('+')
            ):
                return 'NO', [b'']
            message = self._by_uid(uid)
            if message is None:
                return 'NO', [b'']
            names = str(flags).replace('(', ' ').replace(')', ' ').split()
            if str(item).startswith('+'):
                message.flags.update(names)
            elif str(item).startswith('-'):
                for name in names:
                    message.flags.discard(name)
            return 'OK', [b'']
        if command == 'FETCH':
            uid, spec = args
            message = self._by_uid(uid)
            if message is None:
                return 'NO', [b'']
            if 'RFC822.SIZE' in spec:
                meta = f'1 (UID {uid} RFC822.SIZE {len(message.body)})'.encode()
                return 'OK', [meta]
            if 'BODY.PEEK[]' in spec:
                return 'OK', [(b'BODY[]', message.body)]
            return 'NO', [b'']
        if command == 'EXPUNGE':
            uid = args[0]
            if self.fail == 'expunge':
                return 'NO', [b'']
            message = self._by_uid(uid)
            if message is not None and '\\Deleted' in message.flags:
                message.alive = False
            return 'OK', [b'']
        return 'BAD', [b'']

    def expunge(self):
        self.calls.append(('PLAIN_EXPUNGE', ()))
        if self.fail == 'expunge':
            return 'NO', [b'']
        for message in self.messages:
            if message.alive and '\\Deleted' in message.flags:
                message.alive = False
        return 'OK', [b'']

    def store(self, seq, item, flags):
        """Sequence-number STORE. Invalid after an earlier EXPUNGE shifts nums."""
        alive = self._alive()
        raw = seq.decode() if isinstance(seq, bytes) else str(seq)
        index = int(raw) - 1
        if index < 0 or index >= len(alive):
            raise IndexError(f'sequence {raw} missing after expunge')
        names = str(flags).replace('(', ' ').replace(')', ' ').split()
        if str(item).startswith('+'):
            alive[index].flags.update(names)
        return 'OK', [b'']

    def unseen_sequence_numbers(self) -> list[bytes]:
        return [
            str(i).encode()
            for i, message in enumerate(self._alive(), start=1)
            if '\\Seen' not in message.flags
        ]


class Issue206DeleteAfterDeliveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def setUp(self) -> None:
        self.handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        self.handler._validate_account_settings = lambda *_a, **_k: True
        self.order: list[str] = []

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

    def _delivered_result(self):
        from relationship_routing import (
            InboundDeliveryPlan,
            InboundProcessResult,
            InboundRoutingMode,
        )

        plan = InboundDeliveryPlan(
            mode=InboundRoutingMode.RELATIONSHIP_LIVE,
            local_rcpts=['local@example.test'],
            mail_from='local@example.test',
            relationship_id=5,
        )
        return InboundProcessResult(
            mark_imap_seen=False,
            local_delivered=True,
            plan=plan,
            dispose_imap=True,
            reprocess_on_delete_failure=True,
        )

    def _poll(self, box: FakeUidMailbox, result) -> None:
        def _deliver(_path, _ref, _acc):
            self.order.append('journal')
            return result

        self.handler._deliver_to_local_smtp = _deliver
        task = self.mpd.ImapTask(
            {'id': 1, 'username': 'T'}, self._account()
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            self.mpd.imaplib, 'IMAP4', return_value=box
        ), patch.object(self.mpd, 'TEMP_DIR', tmp), patch.object(
            self.handler, '_plain_auth_login', return_value='ref'
        ), patch.object(
            self.handler, '_plain_auth_password', return_value='secret'
        ):
            self.handler.poll_external_imap(task)

    def test_a_success_uid_expunge_only_that_uid(self) -> None:
        kept = _Msg('20', b'other')
        kept.flags.add('\\Seen')
        box = FakeUidMailbox([_Msg('10'), kept])
        with self.assertLogs('mail-proxy', level='INFO') as logs:
            self._poll(box, self._delivered_result())
        self.assertEqual(self.order, ['journal'])
        self.assertFalse(box.messages[0].alive)
        self.assertTrue(kept.alive)
        self.assertNotIn('\\Deleted', kept.flags)
        expunges = [c for c in box.calls if c[0] == 'EXPUNGE']
        self.assertEqual(expunges, [('EXPUNGE', ('10',))])
        self.assertNotIn(('PLAIN_EXPUNGE', ()), box.calls)
        self.assertEqual(box.capability_reads, 1)
        self.assertTrue(
            any('account_id=7 uid=10' in line for line in logs.output)
        )

    def test_b_each_failure_rolls_back_to_unseen(self) -> None:
        for step in ('seen', 'deleted', 'expunge', 'capability', 'disconnect'):
            with self.subTest(step=step):
                box = FakeUidMailbox([_Msg('10')])
                box.fail = step
                with self.assertLogs('mail-proxy', level='ERROR') as logs:
                    self._poll(box, self._delivered_result())
                self.assertTrue(box.messages[0].alive)
                self.assertNotIn('\\Seen', box.messages[0].flags)
                self.assertNotIn('\\Deleted', box.messages[0].flags)
                self.assertTrue(any('ERROR' in line for line in logs.output))
                box.fail = None
                self._poll(box, self._delivered_result())
                self.assertFalse(box.messages[0].alive)

    def test_c_third_failure_stays_seen(self) -> None:
        box = FakeUidMailbox([_Msg('10')])
        box.fail = 'expunge'
        for _ in range(2):
            self._poll(box, self._delivered_result())
            self.assertNotIn('\\Seen', box.messages[0].flags)
        with self.assertLogs('mail-proxy', level='ERROR') as logs:
            self._poll(box, self._delivered_result())
        self.assertIn('\\Seen', box.messages[0].flags)
        self.assertTrue(
            any('manual cleanup needed' in line for line in logs.output)
        )
        box.fail = None
        box.messages[0].flags.discard('\\Seen')
        box.messages[0].flags.discard('\\Deleted')
        self.handler._clear_inbound_delete_failure(7, '10')
        self._poll(box, self._delivered_result())
        self.assertFalse(box.messages[0].alive)
        self.assertNotIn((7, '10'), self.handler._inbound_delete_failures)

    def test_d_partial_fanout_not_deleted(self) -> None:
        from relationship_routing import finalize_inbound_process_result

        result = self._delivered_result()
        failed = finalize_inbound_process_result(
            result.plan, False, smtp_error='fanout_incomplete'
        )
        box = FakeUidMailbox([_Msg('10')])
        self._poll(box, failed)
        self.assertTrue(box.messages[0].alive)
        self.assertNotIn('\\Seen', box.messages[0].flags)
        self.assertFalse(failed.dispose_imap)
        self.assertFalse(failed.mark_imap_seen)

    def test_e_journal_before_delete(self) -> None:
        box = FakeUidMailbox([_Msg('10')])
        original = box.uid

        def _uid(cmd, *args):
            if cmd.upper() == 'EXPUNGE':
                self.order.append('expunge')
            return original(cmd, *args)

        box.uid = _uid
        self._poll(box, self._delivered_result())
        self.assertEqual(self.order, ['journal', 'expunge'])

    def test_f_no_uidplus_foreign_deleted_refuses_expunge(self) -> None:
        foreign = _Msg('20')
        foreign.flags.update({'\\Deleted', '\\Seen'})
        ours = _Msg('10')
        box = FakeUidMailbox([ours, foreign], uidplus=False)
        with self.assertLogs('mail-proxy', level='ERROR'):
            self._poll(box, self._delivered_result())
        self.assertTrue(ours.alive)
        self.assertTrue(foreign.alive)
        self.assertNotIn(('PLAIN_EXPUNGE', ()), box.calls)
        self.assertNotIn('\\Seen', ours.flags)

    def test_f_no_uidplus_only_ours_plain_expunge(self) -> None:
        box = FakeUidMailbox([_Msg('10')], uidplus=False)
        self._poll(box, self._delivered_result())
        self.assertFalse(box.messages[0].alive)
        self.assertIn(('PLAIN_EXPUNGE', ()), box.calls)

    def test_g_second_message_addressed_by_uid_after_expunge(self) -> None:
        first = _Msg('10')
        second = _Msg('20')
        box = FakeUidMailbox([first, second])
        self._poll(box, self._delivered_result())
        self.assertFalse(first.alive)
        self.assertFalse(second.alive)

    def test_g_sequence_number_variant_breaks_after_shift(self) -> None:
        first = _Msg('10')
        second = _Msg('20')
        box = FakeUidMailbox([first, second])
        seqs = box.unseen_sequence_numbers()
        self.assertEqual(seqs, [b'1', b'2'])
        box.store(seqs[0], '+FLAGS', '(\\Deleted)')
        first.flags.add('\\Deleted')
        box.expunge()
        self.assertFalse(first.alive)
        with self.assertRaises(IndexError):
            box.store(seqs[1], '+FLAGS', '\\Seen')
        self.assertNotIn('\\Seen', second.flags)
        box.uid('STORE', second.uid, '+FLAGS', '\\Seen')
        self.assertIn('\\Seen', second.flags)

    def test_h_dispose_helper_uid_expunge_error_no_rollback(self) -> None:
        box = FakeUidMailbox([_Msg('10')])
        box.fail = 'expunge'
        with self.assertLogs('mail-proxy', level='ERROR') as logs:
            ok = self.handler._dispose_imap_message(
                box, '10', b'1', account_email='a@x', source_message_id='<m>'
            )
        self.assertFalse(ok)
        self.assertIn('\\Seen', box.messages[0].flags)
        self.assertTrue(any('[MAIL_DISPOSAL]' in line for line in logs.output))
        self.assertFalse(any('WARNING' in line and 'EXPUNGE' in line for line in logs.output))
        box.fail = None
        ok = self.handler._dispose_imap_message(
            box, '11', b'2', account_email='a@x', source_message_id='<m>'
        )
        self.assertFalse(ok)

    def test_i_inactive_between_delivery_and_delete(self) -> None:
        box = FakeUidMailbox([_Msg('10')])
        self.handler._relationship_inactive_leave_in_place = (
            lambda *_a, **_k: True
        )
        self._poll(box, self._delivered_result())
        self.assertTrue(box.messages[0].alive)
        self.assertNotIn('\\Seen', box.messages[0].flags)
        self.assertNotIn('\\Deleted', box.messages[0].flags)

    def test_missing_uid_does_not_delete(self) -> None:
        with self.assertLogs('mail-proxy', level='ERROR') as logs:
            ok = self.handler._delete_delivered_source(
                FakeUidMailbox([]), account_id=7, uid=None
            )
        self.assertFalse(ok)
        self.assertTrue(any('no UID' in line for line in logs.output))


class IssuePartialExtractionImapSeenTest(unittest.TestCase):
    """DEV-22: partial extract → \\Seen, no delete (real poll_external_imap)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def setUp(self) -> None:
        from relationship_lookup import STATUS_MATCHED, RelationshipClassifyResult
        from tests.test_inbound_multi_attach_split import _dto, _msg

        self._msg = _msg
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
        ), patch(
            'smtplib.SMTP', return_value=MagicMock()
        ), patch.object(
            self.handler, '_stream_file_via_smtp', side_effect=_stream
        ):
            self.handler.poll_external_imap(task)

    def test_a_partial_delivered_once_seen_no_delete(self) -> None:
        body = self._msg(['a.zip', 'evil.exe'], subject='a.zip')
        box = FakeUidMailbox([_Msg('10', body)])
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
        body = self._msg(['a.zip', 'evil.exe'], subject='a.zip')
        box = FakeUidMailbox([_Msg('10', body)])
        self._poll(box)
        self.assertEqual(self.smtp_calls, [1])
        self._poll(box)
        self.assertEqual(self.smtp_calls, [1])

    def test_c_all_parts_allowed_still_deleted(self) -> None:
        body = self._msg(['a.zip', 'b.zip'])
        box = FakeUidMailbox([_Msg('10', body)])
        self._poll(box)
        self.assertFalse(box.messages[0].alive)
        self.assertEqual(len(self.smtp_calls), 2)
        expunges = [c for c in box.calls if c[0] == 'EXPUNGE']
        self.assertEqual(expunges, [('EXPUNGE', ('10',))])

    def test_d_partial_fanout_failure_no_seen_no_delete(self) -> None:
        body = self._msg(['a.zip', 'evil.exe'], subject='a.zip')
        box = FakeUidMailbox([_Msg('10', body)])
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
        body = self._msg(['a.zip', 'evil.exe'], subject='a.zip')
        box = FakeUidMailbox([_Msg('10', body)])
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


if __name__ == '__main__':
    logging.basicConfig(level=logging.DEBUG)
    unittest.main()
