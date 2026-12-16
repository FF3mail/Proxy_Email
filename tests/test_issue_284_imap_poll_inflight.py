"""Issue #284: at most one IMAP poll task per account (queued or running)."""
from __future__ import annotations

import importlib.util
import inspect
import queue
import sys
import time
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]  # pragma: allowlist secret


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
        'mail_proxy_daemon_issue_284',
        str(ROOT / 'mail-proxy-daemon.py'),  # pragma: allowlist secret
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _poller_accepts_inflight(mpd) -> bool:
    params = inspect.signature(mpd.ImapPoller.__init__).parameters
    return 'imap_poll_inflight' in params


class ImapPollInflightRegistryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def test_register_refuse_release_and_stale(self) -> None:
        if not hasattr(self.mpd, 'ImapPollInflightRegistry'):
            self.fail('ImapPollInflightRegistry missing')
        clock = MagicMock(side_effect=[100.0, 100.0, 100.0, 2900.0, 2900.0])
        reg = self.mpd.ImapPollInflightRegistry(stale_sec=1800, clock=clock)
        self.assertEqual(reg.peek_enqueue(5), 'proceed')
        reg.mark_enqueued(5)
        self.assertEqual(reg.peek_enqueue(5), 'skip')
        reg.release(5)
        self.assertEqual(reg.peek_enqueue(5), 'proceed')

    def test_release_after_exception_path(self) -> None:
        reg = self.mpd.ImapPollInflightRegistry(stale_sec=1800)
        reg.mark_enqueued(9)
        try:
            raise RuntimeError('poll failed')
        except RuntimeError:
            reg.release(9)
        self.assertEqual(reg.peek_enqueue(9), 'proceed')

    def test_stale_after_1800_seconds(self) -> None:
        t = [0.0]

        def clock():
            return t[0]

        reg = self.mpd.ImapPollInflightRegistry(stale_sec=1800, clock=clock)
        reg.mark_enqueued(3)
        self.assertEqual(reg.peek_enqueue(3), 'skip')
        t[0] = 1800.0
        self.assertEqual(reg.peek_enqueue(3), 'stale')


class ImapPollerInflightEnqueueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def _account(self, account_id: int, email: str) -> dict:
        return {
            'id': account_id,
            'email': email,
            'imap_host': 'imap.example.test',
            'relationship_poll_eligible': 1,
        }

    def _drain(self, task_queue: queue.Queue) -> list:
        items = []
        while True:
            try:
                items.append(task_queue.get_nowait())
            except queue.Empty:
                break
        return items

    def test_second_cycle_skips_busy_account_not_others(self) -> None:
        task_queue: queue.Queue = queue.Queue()
        inflight = None
        if hasattr(self.mpd, 'ImapPollInflightRegistry'):
            inflight = self.mpd.ImapPollInflightRegistry(stale_sec=1800)
        poller_kw = dict(
            imap_task_queue=task_queue,
            db=MagicMock(),
            stop_event=threading.Event(),
        )
        if _poller_accepts_inflight(self.mpd):
            poller = self.mpd.ImapPoller(
                poller_kw['imap_task_queue'],
                poller_kw['db'],
                poller_kw['stop_event'],
                imap_poll_inflight=inflight,
            )
        else:
            poller = self.mpd.ImapPoller(
                poller_kw['imap_task_queue'],
                poller_kw['db'],
                poller_kw['stop_event'],
            )
        referents = [{'id': 1, 'username': 'r1'}]
        poller._load_active_referents = lambda: referents
        poller._load_accounts_for_referent = lambda _rid: [
            self._account(10, 'busy@ex.test'),
            self._account(11, 'free@ex.test'),
        ]
        poller._enqueue_imap_tasks()
        first = self._drain(task_queue)
        self.assertEqual(len(first), 2)
        if inflight is not None:
            inflight.release(11)
        poller._enqueue_imap_tasks()
        second = self._drain(task_queue)
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0].account['id'], 11)
        if inflight is not None:
            inflight.release(10)
            inflight.release(11)
        poller._enqueue_imap_tasks()
        third = self._drain(task_queue)
        self.assertEqual(len(third), 2)
        ids = {t.account['id'] for t in third}
        self.assertEqual(ids, {10, 11})


class ImapWorkerPoolInflightTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def test_one_handler_call_until_release_then_another(self) -> None:
        if not _poller_accepts_inflight(self.mpd):
            self.fail('ImapWorkerPool has no inflight release path')
        if not hasattr(self.mpd, 'ImapPollInflightRegistry'):
            self.fail('ImapPollInflightRegistry missing')
        task_queue: queue.Queue = queue.Queue()
        stop = threading.Event()
        inflight = self.mpd.ImapPollInflightRegistry(stale_sec=1800)
        entered = threading.Event()
        release_poll = threading.Event()
        calls: list[int] = []

        handler = MagicMock()

        def poll_external_imap(task):
            calls.append(int(task.account['id']))
            entered.set()
            release_poll.wait(timeout=5)

        handler.poll_external_imap = poll_external_imap
        acc = {
            'id': 42,
            'email': 'a@ex.test',
            'imap_host': 'imap.example.test',
            'relationship_poll_eligible': 1,
        }
        poller = self.mpd.ImapPoller(
            task_queue,
            MagicMock(),
            stop,
            imap_poll_inflight=inflight,
        )
        poller._load_active_referents = lambda: [{'id': 1, 'username': 'r'}]
        poller._load_accounts_for_referent = lambda _rid: [acc]
        deadline = time.monotonic() + 30
        with patch.object(self.mpd, 'IMAP_WORKER_COUNT', 1):
            pool = self.mpd.ImapWorkerPool(
                task_queue, handler, stop, imap_poll_inflight=inflight
            )
            pool.start()
            poller._enqueue_imap_tasks()
            self.assertTrue(entered.wait(timeout=5))
            self.assertEqual(calls, [42])
            poller._enqueue_imap_tasks()
            queued = 0
            while True:
                try:
                    task_queue.get_nowait()
                    queued += 1
                except queue.Empty:
                    break
            self.assertEqual(queued, 0)
            release_poll.set()
            task_queue.join()
            poller._enqueue_imap_tasks()
            for _ in range(40):
                if len(calls) >= 2:
                    break
                threading.Event().wait(0.05)
            stop.set()
            pool.join_until_deadline(deadline)
        self.assertEqual(calls, [42, 42])


class _Msg:
    def __init__(self, uid: str, body: bytes = b'Subject: a.zip\r\n\r\n') -> None:
        self.uid = uid
        self.body = body
        self.flags: set[str] = set()
        self.alive = True


class _FakeUidMailbox:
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

    def capability(self):
        return 'OK', [b'IMAP4rev1 UIDPLUS']

    def uid(self, cmd, *args):
        command = cmd.upper()
        self.calls.append((command, args))
        if command == 'SEARCH':
            crit = args[-1]
            rows = self._alive()
            if crit == 'UNSEEN':
                ids = [m.uid for m in rows if '\\Seen' not in m.flags]
            else:
                ids = []
            return 'OK', [' '.join(ids).encode()]
        if command == 'STORE':
            uid, item, flags = args
            message = self._by_uid(uid)
            if message is None:
                return 'NO', [b'']
            names = str(flags).replace('(', ' ').replace(')', ' ').split()
            if str(item).startswith('+'):
                message.flags.update(names)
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
        if command == 'EXPUNGE':
            uid = args[0]
            message = self._by_uid(uid)
            if message is not None and '\\Deleted' in message.flags:
                message.alive = False
            return 'OK', [b'']
        return 'BAD', [b'']


class OverlappingPollDeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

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

    def test_poller_overlap_delivers_once_with_inflight_guard(self) -> None:
        if not _poller_accepts_inflight(mpd := self.mpd):
            self.fail('ImapPoller has no inflight guard')
        if not hasattr(mpd, 'ImapPollInflightRegistry'):
            self.fail('ImapPollInflightRegistry missing')
        task_queue: queue.Queue = queue.Queue()
        inflight = mpd.ImapPollInflightRegistry(stale_sec=1800)
        deliveries: list[int] = []
        poll_entered = threading.Event()
        poll_release = threading.Event()
        box = _FakeUidMailbox([_Msg('100')])

        handler = mpd.MailHandler(MagicMock(), MagicMock())
        handler._validate_account_settings = lambda *_a, **_k: True
        real_poll = handler.poll_external_imap

        def slow_poll(task):
            poll_entered.set()
            poll_release.wait(timeout=5)
            deliveries.append(1)
            with tempfile.TemporaryDirectory() as tmp, patch.object(
                mpd.imaplib, 'IMAP4', return_value=box
            ), patch.object(mpd, 'TEMP_DIR', tmp), patch.object(
                handler, '_plain_auth_login', return_value='ref'
            ), patch.object(
                handler, '_plain_auth_password', return_value='secret'
            ), patch.object(
                handler, '_deliver_to_local_smtp', return_value=self._delivered_result()
            ):
                real_poll(task)

        handler.poll_external_imap = slow_poll
        stop = threading.Event()
        with patch.object(mpd, 'IMAP_WORKER_COUNT', 2):
            pool = mpd.ImapWorkerPool(
                task_queue, handler, stop, imap_poll_inflight=inflight
            )
            pool.start()
            poller = mpd.ImapPoller(
                task_queue,
                MagicMock(),
                stop,
                imap_poll_inflight=inflight,
            )
            acc_a = {
                'id': 7,
                'email': 'ref@example.test',
                'imap_host': 'imap.example.test',
                'imap_encryption': 'none',
                'imap_port': 143,
                'auth_type': 'plain',
                'relationship_poll_eligible': 1,
            }
            poller._load_active_referents = lambda: [{'id': 1, 'username': 'T'}]
            poller._load_accounts_for_referent = lambda _rid: [acc_a]
            poller._enqueue_imap_tasks()
            self.assertTrue(poll_entered.wait(timeout=5))
            poller._enqueue_imap_tasks()
            queued = 0
            while True:
                try:
                    task_queue.get_nowait()
                    queued += 1
                except queue.Empty:
                    break
            self.assertEqual(queued, 0)
            poll_release.set()
            task_queue.join()
            poller._enqueue_imap_tasks()
            task_queue.join()
            stop.set()
            pool.join_until_deadline(time.monotonic() + 30)
        self.assertEqual(deliveries, [1, 1])


if __name__ == '__main__':
    unittest.main()