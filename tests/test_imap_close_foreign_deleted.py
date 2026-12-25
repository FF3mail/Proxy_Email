"""IMAP CLOSE must not expunge \\Deleted messages the daemon did not flag.

RFC 3501 CLOSE permanently removes every message with \\Deleted in the
selected mailbox. The daemon already limits EXPUNGE to its own UID
(_expunge_uid). A CLOSE at the end of poll_external_imap undoes that
protection and can destroy mail flagged by another client.

The fake mailbox below models CLOSE, EXPUNGE, UID EXPUNGE, LOGOUT and
SELECT the way a real server does, so assertions are about which
messages remain.
"""
from __future__ import annotations

import importlib.util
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
        'mail_proxy_daemon_imap_close_foreign_deleted',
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


class RfcCloseMailbox:
    """In-memory IMAP mailbox with RFC 3501 CLOSE / EXPUNGE / UID EXPUNGE."""

    def __init__(self, messages: list[_Msg], *, uidplus: bool = True) -> None:
        self.messages = messages
        self.uidplus = uidplus
        self.fail: str | None = None
        self.calls: list[tuple] = []
        self.state = 'AUTH'
        self.selected: str | None = None
        self.connections = 0

    def _alive(self) -> list[_Msg]:
        return [m for m in self.messages if m.alive]

    def _by_uid(self, uid: str) -> _Msg | None:
        for message in self._alive():
            if message.uid == str(uid):
                return message
        return None

    def remaining_uids(self) -> list[str]:
        return [m.uid for m in self._alive()]

    def _silent_expunge_deleted(self) -> None:
        """CLOSE semantics: drop every \\Deleted message, no untagged EXPUNGE."""
        for message in self.messages:
            if message.alive and '\\Deleted' in message.flags:
                message.alive = False

    def login(self, *_a, **_k):
        self.calls.append(('LOGIN', ()))
        self.state = 'AUTH'
        return 'OK', []

    def select(self, mailbox='INBOX', readonly=False):
        name = mailbox.decode() if isinstance(mailbox, bytes) else str(mailbox)
        # SELECT while another mailbox is selected implicitly CLOSEs it.
        if self.state == 'SELECTED':
            self._silent_expunge_deleted()
        self.calls.append(('SELECT', (name, readonly)))
        self.state = 'SELECTED'
        self.selected = name
        return 'OK', [str(len(self._alive())).encode()]

    def close(self):
        self.calls.append(('CLOSE', ()))
        if self.state != 'SELECTED':
            return 'NO', [b'']
        self._silent_expunge_deleted()
        self.state = 'AUTH'
        self.selected = None
        return 'OK', []

    def logout(self):
        # RFC 3501 LOGOUT does not expunge. Flags stay until CLOSE/EXPUNGE.
        self.calls.append(('LOGOUT', ()))
        self.state = 'LOGOUT'
        self.selected = None
        return 'BYE', []

    def capability(self):
        caps = b'IMAP4rev1 UIDPLUS' if self.uidplus else b'IMAP4rev1'
        return 'OK', [caps]

    def uid(self, cmd, *args):
        command = cmd.upper()
        if self.fail == 'disconnect' and command in ('STORE', 'EXPUNGE'):
            raise ConnectionError('connection lost')
        if self.fail == 'search' and command == 'SEARCH' and args and args[-1] == 'UNSEEN':
            self.calls.append((command, args))
            return 'NO', [b'']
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
            if not self.uidplus:
                return 'BAD', [b'UID EXPUNGE requires UIDPLUS']
            if self.fail == 'expunge':
                return 'NO', [b'']
            wanted = set(str(args[0]).split(',')) if args else set()
            for message in self._alive():
                if message.uid in wanted and '\\Deleted' in message.flags:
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


class ImapCloseForeignDeletedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def setUp(self) -> None:
        self.handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        self.handler._validate_account_settings = lambda *_a, **_k: True
        self.deliveries: list[str] = []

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

    def _delivered_result(self, *, reprocess: bool = True):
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
            reprocess_on_delete_failure=reprocess,
        )

    def _poll(self, box: RfcCloseMailbox, result=None) -> None:
        if result is None:
            result = self._delivered_result()

        def _deliver(_path, _ref, _acc):
            self.deliveries.append('delivered')
            return result

        self.handler._deliver_to_local_smtp = _deliver
        task = self.mpd.ImapTask(
            {'id': 1, 'username': 'T'}, self._account()
        )
        box.connections += 1
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            self.mpd.imaplib, 'IMAP4', return_value=box
        ), patch.object(self.mpd, 'TEMP_DIR', tmp), patch.object(
            self.handler, '_plain_auth_login', return_value='ref'
        ), patch.object(
            self.handler, '_plain_auth_password', return_value='secret'
        ):
            self.handler.poll_external_imap(task)

    def _foreign(self, uid: str = '20') -> _Msg:
        foreign = _Msg(uid, b'foreign-client-mail')
        foreign.flags.update({'\\Deleted', '\\Seen'})
        return foreign

    def test_fake_close_expunges_every_deleted_message(self) -> None:
        kept = _Msg('10')
        gone = _Msg('20')
        gone.flags.add('\\Deleted')
        box = RfcCloseMailbox([kept, gone])
        box.select('INBOX')
        box.close()
        self.assertEqual(box.remaining_uids(), ['10'])
        self.assertTrue(kept.alive)
        self.assertFalse(gone.alive)

    def test_fake_logout_does_not_expunge_deleted(self) -> None:
        gone = _Msg('20')
        gone.flags.add('\\Deleted')
        box = RfcCloseMailbox([gone])
        box.select('INBOX')
        box.logout()
        self.assertEqual(box.remaining_uids(), ['20'])
        self.assertIn('\\Deleted', gone.flags)

    def test_fake_plain_expunge_removes_all_deleted(self) -> None:
        ours = _Msg('10')
        ours.flags.add('\\Deleted')
        foreign = self._foreign()
        box = RfcCloseMailbox([ours, foreign], uidplus=False)
        box.select('INBOX')
        box.expunge()
        self.assertEqual(box.remaining_uids(), [])

    def test_fake_uid_expunge_removes_only_named_uid(self) -> None:
        ours = _Msg('10')
        ours.flags.add('\\Deleted')
        foreign = self._foreign()
        box = RfcCloseMailbox([ours, foreign], uidplus=True)
        box.select('INBOX')
        box.uid('EXPUNGE', '10')
        self.assertEqual(box.remaining_uids(), ['20'])
        self.assertTrue(foreign.alive)

    def test_fake_select_other_folder_implicitly_closes(self) -> None:
        foreign = self._foreign()
        box = RfcCloseMailbox([foreign])
        box.select('INBOX')
        box.select('Sent')
        self.assertEqual(box.remaining_uids(), [])

    def test_uidplus_foreign_deleted_survives_and_own_removed(self) -> None:
        ours = _Msg('10')
        foreign = self._foreign()
        seen_kept = _Msg('30', b'already-seen')
        seen_kept.flags.add('\\Seen')
        box = RfcCloseMailbox([ours, foreign, seen_kept], uidplus=True)
        self._poll(box)
        self.assertEqual(self.deliveries, ['delivered'])
        self.assertFalse(ours.alive)
        self.assertTrue(foreign.alive)
        self.assertIn('\\Deleted', foreign.flags)
        self.assertTrue(seen_kept.alive)
        self.assertEqual(box.remaining_uids(), ['20', '30'])
        self.assertNotIn(('CLOSE', ()), box.calls)
        self.assertIn(('LOGOUT', ()), box.calls)

    def test_no_uidplus_foreign_deleted_survives(self) -> None:
        ours = _Msg('10')
        foreign = self._foreign()
        box = RfcCloseMailbox([ours, foreign], uidplus=False)
        with self.assertLogs('mail-proxy', level='ERROR'):
            self._poll(box)
        self.assertTrue(foreign.alive)
        self.assertIn('\\Deleted', foreign.flags)
        # SPEC INB-3: failed delete leaves the daemon's own message in the
        # mailbox. Without UIDPLUS the daemon refuses plain EXPUNGE so the
        # foreign \\Deleted message is not taken with it.
        self.assertTrue(ours.alive)
        self.assertNotIn('\\Seen', ours.flags)
        self.assertNotIn('\\Deleted', ours.flags)
        self.assertNotIn(('PLAIN_EXPUNGE', ()), box.calls)
        self.assertNotIn(('CLOSE', ()), box.calls)

    def test_no_uidplus_own_removed_when_sole_deleted(self) -> None:
        ours = _Msg('10')
        box = RfcCloseMailbox([ours], uidplus=False)
        self._poll(box)
        self.assertFalse(ours.alive)
        self.assertEqual(box.remaining_uids(), [])
        self.assertIn(('PLAIN_EXPUNGE', ()), box.calls)

    def test_uidplus_own_processed_message_removed(self) -> None:
        ours = _Msg('10')
        box = RfcCloseMailbox([ours], uidplus=True)
        self._poll(box)
        self.assertFalse(ours.alive)
        self.assertEqual(box.remaining_uids(), [])

    def test_reconnect_does_not_redeliver_and_foreign_still_present(self) -> None:
        ours = _Msg('10')
        foreign = self._foreign()
        box = RfcCloseMailbox([ours, foreign], uidplus=True)
        self._poll(box)
        self.assertEqual(self.deliveries, ['delivered'])
        self.assertFalse(ours.alive)
        self.assertTrue(foreign.alive)
        self._poll(box)
        self.assertEqual(self.deliveries, ['delivered'])
        self.assertTrue(foreign.alive)
        self.assertEqual(box.connections, 2)

    def test_no_uidplus_reconnect_retries_own_once_foreign_kept(self) -> None:
        ours = _Msg('10')
        foreign = self._foreign()
        box = RfcCloseMailbox([ours, foreign], uidplus=False)
        with self.assertLogs('mail-proxy', level='ERROR'):
            self._poll(box)
        self.assertEqual(self.deliveries, ['delivered'])
        self.assertTrue(ours.alive)
        # Foreign \\Deleted still blocks plain EXPUNGE; INB-3 retries UNSEEN.
        with self.assertLogs('mail-proxy', level='ERROR'):
            self._poll(box)
        self.assertEqual(self.deliveries, ['delivered', 'delivered'])
        self.assertTrue(foreign.alive)
        self.assertTrue(ours.alive)

    def test_dispose_path_foreign_deleted_survives(self) -> None:
        ours = _Msg('10')
        foreign = self._foreign()
        box = RfcCloseMailbox([ours, foreign], uidplus=True)
        self._poll(box, self._delivered_result(reprocess=False))
        self.assertFalse(ours.alive)
        self.assertTrue(foreign.alive)
        self.assertEqual(box.remaining_uids(), ['20'])

    def test_error_disconnect_does_not_expunge_foreign(self) -> None:
        ours = _Msg('10')
        foreign = self._foreign()
        box = RfcCloseMailbox([ours, foreign], uidplus=True)
        box.fail = 'disconnect'
        with self.assertLogs('mail-proxy', level='ERROR'):
            self._poll(box)
        self.assertTrue(foreign.alive)
        self.assertIn('\\Deleted', foreign.flags)
        self.assertTrue(ours.alive)

    def test_search_failure_logout_without_close_keeps_foreign(self) -> None:
        foreign = self._foreign()
        box = RfcCloseMailbox([foreign], uidplus=True)
        box.fail = 'search'
        self._poll(box)
        self.assertTrue(foreign.alive)
        self.assertIn('\\Deleted', foreign.flags)
        self.assertNotIn(('CLOSE', ()), box.calls)
        self.assertIn(('LOGOUT', ()), box.calls)

    def test_expunge_failure_then_close_must_not_remove_foreign(self) -> None:
        ours = _Msg('10')
        foreign = self._foreign()
        box = RfcCloseMailbox([ours, foreign], uidplus=True)
        box.fail = 'expunge'
        with self.assertLogs('mail-proxy', level='ERROR'):
            self._poll(box)
        self.assertTrue(foreign.alive)
        self.assertIn('\\Deleted', foreign.flags)
        # INB-3 rolls the daemon UID back to UNSEEN after a failed delete.
        self.assertTrue(ours.alive)
        self.assertNotIn('\\Deleted', ours.flags)


if __name__ == '__main__':
    unittest.main()
