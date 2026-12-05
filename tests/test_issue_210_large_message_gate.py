"""Issue #210 / DEV-52 / NFR-2 — large-message concurrency gate."""
from __future__ import annotations

import importlib.util
import logging
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from large_message_gate import (
    LargeMessageGate,
    build_large_message_gate,
    is_large_message,
    parse_large_message_max_concurrent,
    parse_large_message_threshold_bytes,
)

_DEFAULT_THRESHOLD = 20 * 1024 * 1024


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
        'mail_proxy_daemon_issue_210',
        str(Path(__file__).resolve().parents[1] / 'mail-proxy-daemon.py'),
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _Msg:
    def __init__(self, uid: str, body: bytes) -> None:
        self.uid = uid
        self.body = body
        self.flags: set[str] = set()
        self.alive = True


class FakeUidMailbox:
    def __init__(self, messages: list[_Msg]) -> None:
        self.messages = messages
        self.calls: list[tuple] = []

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

    def uid(self, cmd, *args):
        command = cmd.upper()
        self.calls.append((command, args))
        if command == 'SEARCH':
            ids = [
                m.uid
                for m in self._alive()
                if '\\Seen' not in m.flags
            ]
            return 'OK', [' '.join(ids).encode()]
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
        return 'BAD', [b'']


class LargeMessageGateUnitTests(unittest.TestCase):
    def test_admits_two_refuses_third_then_after_release(self) -> None:
        gate = LargeMessageGate(100, 2)
        self.assertTrue(gate.try_acquire())
        self.assertTrue(gate.try_acquire())
        self.assertFalse(gate.try_acquire())
        gate.release()
        self.assertTrue(gate.try_acquire())
        gate.release()
        gate.release()

    def test_release_after_exception_in_holder(self) -> None:
        gate = LargeMessageGate(100, 1)
        self.assertTrue(gate.try_acquire())
        try:
            raise RuntimeError('boom')
        except RuntimeError:
            pass
        finally:
            gate.release()
        self.assertTrue(gate.try_acquire())
        gate.release()

    def test_boundary_not_large_at_threshold(self) -> None:
        gate = LargeMessageGate(_DEFAULT_THRESHOLD, 2)
        self.assertFalse(gate.is_large(_DEFAULT_THRESHOLD))
        self.assertTrue(gate.is_large(_DEFAULT_THRESHOLD + 1))
        self.assertFalse(is_large_message(_DEFAULT_THRESHOLD, _DEFAULT_THRESHOLD))

    def test_settings_defaults_override_invalid_warning(self) -> None:
        self.assertEqual(
            parse_large_message_threshold_bytes({}),
            _DEFAULT_THRESHOLD,
        )
        self.assertEqual(
            parse_large_message_threshold_bytes(
                {'LARGE_MESSAGE_THRESHOLD_BYTES': '1048576'}
            ),
            1048576,
        )
        with self.assertLogs('large_message_gate', level='WARNING') as logs:
            self.assertEqual(
                parse_large_message_max_concurrent(
                    {'LARGE_MESSAGE_MAX_CONCURRENT': '0'}
                ),
                2,
            )
        self.assertTrue(
            any('LARGE_MESSAGE_MAX_CONCURRENT' in line for line in logs.output)
        )
        built = build_large_message_gate(
            {
                'LARGE_MESSAGE_THRESHOLD_BYTES': 'not-a-number',
                'LARGE_MESSAGE_MAX_CONCURRENT': '4',
            }
        )
        self.assertEqual(built.threshold_bytes, _DEFAULT_THRESHOLD)

    def test_threaded_at_most_two_in_critical_section(self) -> None:
        gate = LargeMessageGate(1, 2)
        state = {'active': 0, 'peak': 0, 'attempts': 0}
        lock = threading.Lock()
        start = threading.Event()
        hold = threading.Event()

        def worker() -> None:
            start.wait(timeout=5.0)
            with lock:
                state['attempts'] += 1
            if not gate.is_large(2):
                return
            if not gate.try_acquire():
                return
            try:
                with lock:
                    state['active'] += 1
                    state['peak'] = max(state['peak'], state['active'])
                hold.wait(timeout=10.0)
            finally:
                with lock:
                    state['active'] -= 1
                gate.release()

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        start.set()
        for _ in range(50):
            with lock:
                if state['peak'] >= 2:
                    break
            time.sleep(0.01)
        self.assertLessEqual(state['peak'], 2)
        hold.set()
        for thread in threads:
            thread.join(timeout=15.0)
        self.assertEqual(state['attempts'], 6)


class DaemonLargeGateIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def setUp(self) -> None:
        self._orig_gate = self.mpd.LARGE_MESSAGE_GATE
        self.mpd.LARGE_MESSAGE_GATE = LargeMessageGate(100, 2)

    def tearDown(self) -> None:
        self.mpd.LARGE_MESSAGE_GATE = self._orig_gate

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

    def test_inbound_deferred_leaves_unseen_no_body_fetch(self) -> None:
        gate = self.mpd.LARGE_MESSAGE_GATE
        gate.try_acquire()
        gate.try_acquire()
        body = b'x' * 101
        box = FakeUidMailbox([_Msg('99', body)])
        handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        handler._validate_account_settings = lambda *_a, **_k: True
        handler._deliver_to_local_smtp = MagicMock()
        task = self.mpd.ImapTask({'id': 1, 'username': 'T'}, self._account())
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            self.mpd.imaplib, 'IMAP4', return_value=box
        ), patch.object(self.mpd, 'TEMP_DIR', tmp), patch.object(
            handler, '_plain_auth_login', return_value='ref'
        ), patch.object(
            handler, '_plain_auth_password', return_value='secret'
        ), self.assertLogs('mail-proxy', level='INFO') as logs:
            handler.poll_external_imap(task)
        peek = [
            c
            for c in box.calls
            if c[0] == 'FETCH' and 'BODY.PEEK[]' in c[1][1]
        ]
        self.assertEqual(peek, [])
        self.assertNotIn('\\Seen', box.messages[0].flags)
        handler._deliver_to_local_smtp.assert_not_called()
        self.assertTrue(
            any('inbound deferred (gate full)' in line for line in logs.output)
        )
        gate.release()
        gate.release()

    def test_inbound_processes_after_gate_slot_freed(self) -> None:
        gate = self.mpd.LARGE_MESSAGE_GATE
        gate.try_acquire()
        gate.try_acquire()
        body = b'y' * 120
        box = FakeUidMailbox([_Msg('11', body)])
        handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        handler._validate_account_settings = lambda *_a, **_k: True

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
        result = InboundProcessResult(
            mark_imap_seen=True,
            local_delivered=True,
            plan=plan,
            dispose_imap=False,
        )
        handler._deliver_to_local_smtp = MagicMock(return_value=result)
        task = self.mpd.ImapTask({'id': 1, 'username': 'T'}, self._account())
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            self.mpd.imaplib, 'IMAP4', return_value=box
        ), patch.object(self.mpd, 'TEMP_DIR', tmp), patch.object(
            handler, '_plain_auth_login', return_value='ref'
        ), patch.object(
            handler, '_plain_auth_password', return_value='secret'
        ):
            handler.poll_external_imap(task)
            gate.release()
            handler.poll_external_imap(task)
        peek = [
            c
            for c in box.calls
            if c[0] == 'FETCH' and 'BODY.PEEK[]' in c[1][1]
        ]
        self.assertEqual(len(peek), 1)
        handler._deliver_to_local_smtp.assert_called_once()
        gate.release()

    def test_outbound_gate_full_file_unchanged_retryable(self) -> None:
        gate = self.mpd.LARGE_MESSAGE_GATE
        gate.try_acquire()
        gate.try_acquire()
        with tempfile.TemporaryDirectory() as tmp:
            mail_path = Path(tmp) / 'big.eml'
            mail_path.write_bytes(
                b'From: ref@local.test\r\n'
                b'To: client@local.test\r\n\r\n' + (b'z' * 200)
            )
            before = mail_path.read_bytes()
            handler = self.mpd.MailHandler(MagicMock(), MagicMock())
            task = self.mpd.SmtpTask(
                referent_data={'id': 1, 'username': 'r'},
                account={
                    'email': 'ext@example.com',
                    'smtp_host': 'smtp.example.com',
                    'smtp_port': '587',
                    'smtp_encryption': 'tls',
                    'auth_type': 'plain',
                    'login': 'ext',
                    'password': 'enc',
                },
                recipients=['client@local.test'],
                file_path=mail_path,
                relationship_id=1,
            )
            from relationship_lookup import (
                STATUS_MATCHED,
                ClientRelationshipDTO,
                RelationshipClassifyResult,
            )

            dto = ClientRelationshipDTO(
                relationship_id=1,
                referent_id=1,
                external_client_email='ext-client@example.com',
                local_client_email='client@local.test',
                local_referent_email='ref@local.test',
                external_account_id=9,
                external_referent_email='ext@example.com',
                local_client_maildir=str(tmp),
                account=task.account,
                referent={'id': 1, 'username': 'ref1'},
            )
            handler._relationship_lookup = MagicMock()
            handler._relationship_lookup.classify_outbound_by_id.return_value = (
                RelationshipClassifyResult(
                    status=STATUS_MATCHED,
                    dto=dto,
                    relationship_id=1,
                )
            )
            handler._validate_account_settings = lambda *_a, **_k: True
            with self.assertLogs('mail-proxy', level='INFO') as logs:
                ok = handler.send_via_external_smtp(task)
            self.assertFalse(ok)
            self.assertEqual(mail_path.read_bytes(), before)
            self.assertTrue(
                any('outbound deferred (gate full)' in line for line in logs.output)
            )
        gate.release()
        gate.release()

    def test_small_messages_ignore_gate_while_two_large_slots_taken(self) -> None:
        gate = self.mpd.LARGE_MESSAGE_GATE
        gate.try_acquire()
        gate.try_acquire()
        small_body = b'Subject: ok\r\n\r\nsmall'
        box = FakeUidMailbox([_Msg('1', small_body)])
        handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        handler._validate_account_settings = lambda *_a, **_k: True
        handler._deliver_to_local_smtp = MagicMock()
        task = self.mpd.ImapTask({'id': 1, 'username': 'T'}, self._account())
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            self.mpd.imaplib, 'IMAP4', return_value=box
        ), patch.object(self.mpd, 'TEMP_DIR', tmp), patch.object(
            handler, '_plain_auth_login', return_value='ref'
        ), patch.object(
            handler, '_plain_auth_password', return_value='secret'
        ):
            handler.poll_external_imap(task)
        handler._deliver_to_local_smtp.assert_called_once()
        gate.release()
        gate.release()


if __name__ == '__main__':
    logging.basicConfig(level=logging.DEBUG)
    unittest.main()