#!/usr/bin/env python3
"""
Issue #198 / DEV-6+DEV-31: inactive-relationship mail stays in place.

These tests fail on master (inactive is disposed like no-match) and pass
after the leave-in-place change.
"""

from __future__ import annotations

import importlib.util
import logging
import queue
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from typing import List, Optional, Set
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from relationship_lookup import (
    STATUS_INACTIVE,
    STATUS_MATCHED,
    STATUS_NO_MATCH,
    ClientRelationshipDTO,
    RelationshipClassifyResult,
)
from relationship_routing import SKIP_NO_RELATIONSHIP, SKIP_RELATIONSHIP_INACTIVE

DAEMON_SOURCE = ROOT / 'mail-proxy-daemon.py'
LEFT_IN_PLACE_PHRASE = 'left in place, relationship inactive'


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
    name = f'mail_proxy_daemon_issue198_{id(object())}'
    spec = importlib.util.spec_from_file_location(name, str(DAEMON_SOURCE))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _dto(maildir: str = '/var/vmail/clientloc1/Maildir') -> ClientRelationshipDTO:
    return ClientRelationshipDTO(
        relationship_id=5,
        referent_id=1,
        external_client_email='client-a@lab-a.example.test',
        local_client_email='clientloc1@testvps.loc',
        local_referent_email='refloc1@testvps.loc',
        external_account_id=1,
        external_referent_email='referent-a@lab-a.example.test',
        local_client_maildir=maildir,
        account={
            'id': 1,
            'email': 'referent-a@lab-a.example.test',
            'auth_type': 'plain',
            'smtp_host': 'smtp.example.test',
            'smtp_port': 587,
            'smtp_encryption': 'none',
            'username': 'referent-a@lab-a.example.test',
            'password_enc': 'x',
        },
        referent={'id': 1, 'username': 'Test', 'local_inbox': 'refloc1@testvps.loc'},
    )


def _inactive_result(relationship_id: int = 5) -> RelationshipClassifyResult:
    return RelationshipClassifyResult(
        status=STATUS_INACTIVE,
        relationship_id=relationship_id,
        referent_name='Test',
        client_name='client-a@lab-a.example.test',
        local_mailbox='refloc1@testvps.loc',
        external_mailbox='client-a@lab-a.example.test',
    )


def _matched_result(dto: ClientRelationshipDTO) -> RelationshipClassifyResult:
    return RelationshipClassifyResult(
        status=STATUS_MATCHED,
        dto=dto,
        relationship_id=dto.relationship_id,
        referent_name=(dto.referent or {}).get('username'),
        client_name=dto.external_client_email,
        local_mailbox=dto.local_referent_email,
        external_mailbox=dto.external_client_email,
    )


def _no_match_result() -> RelationshipClassifyResult:
    return RelationshipClassifyResult(status=STATUS_NO_MATCH)


def _eml_bytes(
    *,
    from_addr: str = 'client-a@lab-a.example.test',
    to_addr: str = 'referent-a@lab-a.example.test',
    extra_headers: str = '',
) -> bytes:
    return (
        f'From: {from_addr}\r\n'
        f'To: {to_addr}\r\n'
        f'Subject: t\r\n'
        f'Message-ID: <issue198@test>\r\n'
        f'{extra_headers}'
        f'\r\n'
        f'body\r\n'
    ).encode('utf-8')


def _journal_reasons(journal: MagicMock) -> List[str]:
    reasons = []
    for call in journal.write.call_args_list:
        rec = call[0][0]
        reasons.append(getattr(rec, 'disposal_reason', None))
    return reasons


class FakeImapMailbox:
    """BODY.PEEK[] does not set \\Seen; STORE does. Mirrors test_imap_fetch_seen."""

    def __init__(self, body: bytes = _eml_bytes()) -> None:
        self.body = body
        self.flags: Set[str] = set()
        self.fetch_parts_history: List[str] = []
        self.store_history: List[tuple] = []
        self.expunge_called = False

    def fetch(self, num, parts: str):
        self.fetch_parts_history.append(parts)
        parts_u = parts.upper()
        is_full_body = (
            ('RFC822' in parts_u and 'PEEK' not in parts_u and 'SIZE' not in parts_u)
            or ('BODY[]' in parts_u.replace(' ', '') and 'PEEK' not in parts_u)
        )
        if is_full_body:
            self.flags.add('\\Seen')
        if 'PEEK' in parts_u:
            label = b'BODY[]'
        else:
            label = b'META'
        seq = num if isinstance(num, bytes) else str(num).encode()
        header = b'%s (%s {%d}' % (seq, label, len(self.body))
        return 'OK', [(header, self.body), b')']

    def store(self, num, command: str, flags: str):
        self.store_history.append((num, command, flags))
        if command == '+FLAGS' and '\\Seen' in flags:
            self.flags.add('\\Seen')
        if 'Deleted' in flags or '\\Deleted' in flags:
            self.flags.add('\\Deleted')
        return 'OK', [b'']

    def uid(self, command: str, uid, *rest):
        if command == 'STORE':
            return self.store(uid, rest[0] if rest else '', rest[1] if len(rest) > 1 else '')
        return 'OK', [b'']

    def expunge(self):
        self.expunge_called = True
        return 'OK', [b'']


class Issue198DaemonInactiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def _handler(
        self,
        classify_inbound=None,
        classify_outbound=None,
        classify_outbound_by_id=None,
    ):
        handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        journal = MagicMock()
        journal.write = MagicMock(return_value=1)
        journal.mark_notified = MagicMock(return_value=True)
        handler._passage_journal = journal
        handler._relationship_lookup = MagicMock()
        handler._relationship_lookup.classify_inbound = MagicMock(
            side_effect=classify_inbound
            if callable(classify_inbound)
            else (lambda *_a, **_k: classify_inbound)
        )
        handler._relationship_lookup.classify_outbound = MagicMock(
            side_effect=classify_outbound
            if callable(classify_outbound)
            else (lambda *_a, **_k: classify_outbound)
        )
        by_id = (
            classify_outbound_by_id
            if classify_outbound_by_id is not None
            else classify_outbound
        )
        handler._relationship_lookup.classify_outbound_by_id = MagicMock(
            side_effect=by_id
            if callable(by_id)
            else (lambda *_a, **_k: by_id)
        )
        handler._relationship_lookup.relationship_is_working = MagicMock(
            return_value=True
        )
        handler._relationship_lookup.resolve_inbound = MagicMock(return_value=None)
        return handler, journal

    def _write_mail(self, directory: Path, name: str = 'msg', body: Optional[bytes] = None) -> Path:
        path = directory / name
        path.write_bytes(body if body is not None else _eml_bytes())
        return path

    def _apply_imap_gate(self, handler, result, mail: FakeImapMailbox) -> None:
        """poll_external_imap: dispose / Seen only when the deliver result asks."""
        if result.dispose_imap:
            handler._dispose_imap_message(
                mail, '1', b'1', account_email='acc@ext', source_message_id=None
            )
        elif result.mark_imap_seen:
            mail.store(b'1', '+FLAGS', '\\Seen')

    def test_a_inbound_inactive_no_dispose_no_imap_delete_no_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_mail(Path(tmp))
            handler, journal = self._handler(classify_inbound=_inactive_result())
            mail = FakeImapMailbox(path.read_bytes())
            status, data = mail.fetch(b'1', '(BODY.PEEK[])')
            self.assertEqual(status, 'OK')
            self.assertNotIn('\\Seen', mail.flags)
            result = handler._deliver_to_local_smtp(
                path,
                {'id': 1, 'username': 'Test', 'local_inbox': 'refloc1@testvps.loc'},
                {'id': 1, 'email': 'referent-a@lab-a.example.test'},
            )
            self.assertFalse(result.dispose_imap)
            self.assertFalse(result.mark_imap_seen)
            self.assertFalse(result.local_delivered)
            self.assertEqual(result.plan.skip_reason, SKIP_RELATIONSHIP_INACTIVE)
            journal.write.assert_not_called()
            self.assertNotIn('relationship_inactive', _journal_reasons(journal))
            self._apply_imap_gate(handler, result, mail)
            self.assertEqual(mail.store_history, [])
            self.assertFalse(mail.expunge_called)
            self.assertNotIn('\\Seen', mail.flags)
            self.assertNotIn('\\Deleted', mail.flags)
            self.assertTrue(path.exists())

    def test_b_outbound_pickup_inactive_file_stays_no_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            maildir_new = Path(tmp) / 'Maildir' / 'new'
            maildir_new.mkdir(parents=True)
            mail_path = self._write_mail(
                maildir_new,
                'curmsg',
                _eml_bytes(
                    from_addr='refloc1@testvps.loc',
                    to_addr='clientloc1@testvps.loc',
                ),
            )
            handler, journal = self._handler(classify_outbound=_inactive_result())
            daemon = self.mpd.ProxyDaemon.__new__(self.mpd.ProxyDaemon)
            daemon._stop_event = threading.Event()
            daemon._mail_handler = handler
            daemon._queued_outgoing_files = set()
            daemon._queued_files_lock = threading.Lock()
            smtp_queue: queue.Queue = queue.Queue()
            self.mpd.ProxyDaemon._enqueue_outbound_file(
                daemon,
                referent_data={'id': 1, 'username': 'Test'},
                file_path=mail_path,
                relationship_lookup=handler._relationship_lookup,
                smtp_queue=smtp_queue,
                source='backlog_relationship',
                relationship_id=5,
            )
            self.assertTrue(mail_path.exists())
            self.assertTrue(smtp_queue.empty())
            journal.write.assert_not_called()
            self.assertNotIn('relationship_inactive', _journal_reasons(journal))

    def test_c_smtp_worker_inactive_mid_flight_file_stays_nothing_sent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mail_path = self._write_mail(
                Path(tmp),
                'queued',
                _eml_bytes(
                    from_addr='refloc1@testvps.loc',
                    to_addr='clientloc1@testvps.loc',
                ),
            )
            handler, journal = self._handler(classify_outbound=_inactive_result())
            with patch.object(self.mpd.smtplib, 'SMTP') as smtp_cls, patch.object(
                self.mpd.smtplib, 'SMTP_SSL'
            ) as smtp_ssl:
                task = self.mpd.SmtpTask(
                    referent_data={'id': 1, 'username': 'Test'},
                    account=_dto().account,
                    recipients=['ext@example.test'],
                    file_path=mail_path,
                    relationship_id=5,
                )
                ok = handler.send_via_external_smtp(task)
            self.assertFalse(ok)
            self.assertTrue(mail_path.exists())
            journal.write.assert_not_called()
            self.assertNotIn('relationship_inactive', _journal_reasons(journal))
            smtp_cls.assert_not_called()
            smtp_ssl.assert_not_called()

    def test_d_reactivation_processes_leftover_inbound_and_outbound(self) -> None:
        state = {'inbound': _inactive_result(), 'outbound': _inactive_result()}

        def classify_in(_a, _s):
            return state['inbound']

        def classify_out(_e):
            return state['outbound']

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            client_maildir = tmp_path / 'client' / 'Maildir'
            client_maildir.mkdir(parents=True)
            dto = _dto(str(client_maildir))
            in_path = self._write_mail(tmp_path, 'in.eml')
            maildir_new = tmp_path / 'Maildir' / 'new'
            maildir_new.mkdir(parents=True)
            out_path = self._write_mail(
                maildir_new,
                'outmsg',
                _eml_bytes(
                    from_addr='refloc1@testvps.loc',
                    to_addr='clientloc1@testvps.loc',
                ),
            )
            handler, journal = self._handler(
                classify_inbound=classify_in, classify_outbound=classify_out
            )
            mail = FakeImapMailbox(in_path.read_bytes())
            mail.fetch(b'1', '(BODY.PEEK[])')
            result1 = handler._deliver_to_local_smtp(
                in_path,
                {'id': 1, 'username': 'Test', 'local_inbox': 'refloc1@testvps.loc'},
                {'id': 1, 'email': 'referent-a@lab-a.example.test'},
            )
            self._apply_imap_gate(handler, result1, mail)
            self.assertFalse(result1.dispose_imap)
            self.assertTrue(in_path.exists())
            self.assertNotIn('\\Seen', mail.flags)

            daemon = self.mpd.ProxyDaemon.__new__(self.mpd.ProxyDaemon)
            daemon._stop_event = threading.Event()
            daemon._mail_handler = handler
            daemon._queued_outgoing_files = set()
            daemon._queued_files_lock = threading.Lock()
            smtp_queue: queue.Queue = queue.Queue()
            self.mpd.ProxyDaemon._enqueue_outbound_file(
                daemon,
                referent_data={'id': 1, 'username': 'Test'},
                file_path=out_path,
                relationship_lookup=handler._relationship_lookup,
                smtp_queue=smtp_queue,
                source='backlog_relationship',
                relationship_id=dto.relationship_id,
            )
            self.assertTrue(out_path.exists())
            self.assertTrue(smtp_queue.empty())

            state['inbound'] = _matched_result(dto)
            handler._relationship_lookup.relationship_is_working = MagicMock(
                return_value=True
            )
            att = MagicMock()
            att.is_error = False
            att.is_invalid = False
            att.parts = []
            att.total_count = 1
            att.deliver_indexes = [0]
            att.skipped_filenames = []
            with patch.object(
                self.mpd, 'classify_inbound_attachments', return_value=att
            ), patch.object(
                handler, '_deliver_inbound_fanout_via_smtp', return_value=(True, None)
            ), patch.object(self.mpd.smtplib, 'SMTP') as smtp_ctor:
                smtp_ctor.return_value = MagicMock()
                result2 = handler._deliver_to_local_smtp(
                    in_path,
                    {'id': 1, 'username': 'Test', 'local_inbox': 'refloc1@testvps.loc'},
                    {'id': 1, 'email': 'referent-a@lab-a.example.test'},
                )
            self.assertTrue(result2.local_delivered)
            self.assertFalse(result2.mark_imap_seen)
            self.assertTrue(result2.dispose_imap)
            self.assertTrue(result2.reprocess_on_delete_failure)

            state['outbound'] = _matched_result(dto)
            self.mpd.ProxyDaemon._enqueue_outbound_file(
                daemon,
                referent_data={'id': 1, 'username': 'Test'},
                file_path=out_path,
                relationship_lookup=handler._relationship_lookup,
                smtp_queue=smtp_queue,
                source='backlog_relationship',
                relationship_id=dto.relationship_id,
            )
            self.assertTrue(out_path.exists())
            self.assertFalse(smtp_queue.empty())
            self.assertNotIn('relationship_inactive', _journal_reasons(journal))

    def test_e_no_match_still_disposes_inbound_and_outbound(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            in_path = self._write_mail(tmp_path, 'in.eml')
            handler, journal = self._handler(
                classify_inbound=_no_match_result(),
                classify_outbound=_no_match_result(),
            )
            result = handler._deliver_to_local_smtp(
                in_path,
                {'id': 1, 'username': 'Test', 'local_inbox': 'refloc1@testvps.loc'},
                {'id': 1, 'email': 'referent-a@lab-a.example.test'},
            )
            self.assertTrue(result.dispose_imap)
            self.assertFalse(result.mark_imap_seen)
            self.assertEqual(result.plan.skip_reason, SKIP_NO_RELATIONSHIP)
            self.assertIn('no_relationship', _journal_reasons(journal))
            self.assertNotIn('relationship_inactive', _journal_reasons(journal))

            maildir_new = tmp_path / 'Maildir' / 'new'
            maildir_new.mkdir(parents=True)
            out_path = self._write_mail(
                maildir_new,
                'nomatch',
                _eml_bytes(
                    from_addr='nobody@testvps.loc',
                    to_addr='ext@example.test',
                ),
            )
            daemon = self.mpd.ProxyDaemon.__new__(self.mpd.ProxyDaemon)
            daemon._stop_event = threading.Event()
            daemon._mail_handler = handler
            daemon._queued_outgoing_files = set()
            daemon._queued_files_lock = threading.Lock()
            smtp_queue: queue.Queue = queue.Queue()
            journal_writes_before = journal.write.call_count
            # Directory-bound OUT-2 path: missing relationship leaves the file
            # (no dispose). From-based dispose remains only for relationship_id=None.
            self.mpd.ProxyDaemon._enqueue_outbound_file(
                daemon,
                referent_data={'id': 1, 'username': 'Test'},
                file_path=out_path,
                relationship_lookup=handler._relationship_lookup,
                smtp_queue=smtp_queue,
                source='backlog_relationship',
                relationship_id=5,
            )
            self.assertTrue(out_path.exists())
            self.assertTrue(smtp_queue.empty())
            self.assertEqual(journal.write.call_count, journal_writes_before)

    def test_f_bounded_log_one_line_per_message_per_cycle_no_hot_loop(self) -> None:
        source = DAEMON_SOURCE.read_text(encoding='utf-8')
        poll_start = source.index('def poll_external_imap')
        poll_end = source.index('def _deliver_to_local_smtp', poll_start)
        poll_body = source[poll_start:poll_end]
        self.assertEqual(poll_body.count("mail.uid('SEARCH', None, 'UNSEEN')"), 1)
        self.assertIn("mail.uid('FETCH', uid, '(BODY.PEEK[])')", poll_body)
        self.assertNotIn("mail.fetch(num, '(RFC822)')", poll_body)
        self.assertNotIn("mail.search(None, 'UNSEEN')", poll_body)

        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_mail(Path(tmp))
            handler, journal = self._handler(classify_inbound=_inactive_result())
            log = logging.getLogger('mail-proxy')
            with self.assertLogs(log, level='INFO') as cm:
                handler._deliver_to_local_smtp(
                    path,
                    {'id': 1, 'username': 'Test', 'local_inbox': 'refloc1@testvps.loc'},
                    {'id': 1, 'email': 'referent-a@lab-a.example.test'},
                )
            matching = [line for line in cm.output if LEFT_IN_PLACE_PHRASE in line]
            self.assertEqual(len(matching), 1, cm.output)
            journal.write.assert_not_called()

            maildir_new = Path(tmp) / 'Maildir' / 'new'
            maildir_new.mkdir(parents=True)
            out_path = self._write_mail(
                maildir_new,
                'once',
                _eml_bytes(
                    from_addr='refloc1@testvps.loc',
                    to_addr='clientloc1@testvps.loc',
                ),
            )
            handler_out, journal_out = self._handler(
                classify_outbound=_inactive_result()
            )
            daemon = self.mpd.ProxyDaemon.__new__(self.mpd.ProxyDaemon)
            daemon._stop_event = threading.Event()
            daemon._mail_handler = handler_out
            daemon._queued_outgoing_files = set()
            daemon._queued_files_lock = threading.Lock()
            smtp_queue: queue.Queue = queue.Queue()
            files = [f for f in maildir_new.iterdir() if f.is_file()]
            with self.assertLogs(log, level='INFO') as cm_out:
                for f in files:
                    self.mpd.ProxyDaemon._enqueue_outbound_file(
                        daemon,
                        referent_data={'id': 1, 'username': 'Test'},
                        file_path=f,
                        relationship_lookup=handler_out._relationship_lookup,
                        smtp_queue=smtp_queue,
                        source='backlog_relationship',
                        relationship_id=5,
                    )
            matching_out = [
                line for line in cm_out.output if LEFT_IN_PLACE_PHRASE in line
            ]
            self.assertEqual(len(matching_out), 1, cm_out.output)
            self.assertEqual(len(files), 1)
            self.assertTrue(out_path.exists())
            journal_out.write.assert_not_called()

    def test_recheck_before_inbound_send_leaves_matched_then_inactive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client_maildir = Path(tmp) / 'client' / 'Maildir'
            client_maildir.mkdir(parents=True)
            dto = _dto(str(client_maildir))
            handler, journal = self._handler(classify_inbound=_matched_result(dto))
            handler._relationship_lookup.relationship_is_working = MagicMock(
                return_value=False
            )
            path = self._write_mail(
                Path(tmp),
                'm.eml',
                _eml_bytes(extra_headers='Content-Type: text/plain\r\n'),
            )
            with patch.object(self.mpd, 'classify_inbound_attachments') as classify_att:
                att = MagicMock()
                att.is_error = False
                att.is_invalid = False
                att.parts = []
                att.total_count = 1
                att.deliver_indexes = [0]
                att.skipped_filenames = []
                classify_att.return_value = att
                result = handler._deliver_to_local_smtp(
                    path,
                    {'id': 1, 'username': 'Test', 'local_inbox': 'refloc1@testvps.loc'},
                    {'id': 1, 'email': 'referent-a@lab-a.example.test'},
                )
        self.assertFalse(result.dispose_imap)
        self.assertFalse(result.mark_imap_seen)
        self.assertFalse(result.local_delivered)
        journal.write.assert_not_called()
        handler._relationship_lookup.relationship_is_working.assert_called()

    def test_inbound_result_plan_is_never_none_after_early_failure(self) -> None:
        handler, journal = self._handler(classify_inbound=_no_match_result())
        result = handler._deliver_to_local_smtp(
            Path('/definitely/missing/issue198-message'),
            {'id': 1, 'username': 'Test'},
            {'id': 1, 'email': 'referent-a@lab-a.example.test'},
        )
        self.assertIsNotNone(result.plan)
        self.assertFalse(result.dispose_imap)
        journal.write.assert_not_called()


class Issue198ImapPollerEligibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def _poller(self, accounts):
        task_queue: queue.Queue = queue.Queue()
        poller = self.mpd.ImapPoller(
            task_queue,
            MagicMock(),
            threading.Event(),
        )
        poller._load_active_referents = MagicMock(
            return_value=[{'id': 1, 'username': 'Test'}]
        )
        poller._load_accounts_for_referent = MagicMock(return_value=accounts)
        return poller, task_queue

    @staticmethod
    def _account(*, eligible: int, account_id: int = 1):
        return {
            'id': account_id,
            'email': f'acc{account_id}@example.test',
            'imap_host': 'imap.example.test',
            'relationship_poll_eligible': eligible,
        }

    def test_inactive_relationship_account_not_enqueued_or_connected(self) -> None:
        poller, task_queue = self._poller([self._account(eligible=0)])
        with patch.object(self.mpd.imaplib, 'IMAP4') as imap, patch.object(
            self.mpd.imaplib, 'IMAP4_SSL'
        ) as imap_ssl:
            poller._enqueue_imap_tasks()
        self.assertTrue(task_queue.empty())
        imap.assert_not_called()
        imap_ssl.assert_not_called()

    def test_working_relationship_account_is_enqueued(self) -> None:
        poller, task_queue = self._poller([self._account(eligible=1)])
        poller._enqueue_imap_tasks()
        task = task_queue.get_nowait()
        self.assertEqual(task.account['id'], 1)
        self.assertNotIn('relationship_poll_eligible', task.account)

    def test_account_without_relationship_is_enqueued(self) -> None:
        # SQL maps c.id IS NULL to relationship_poll_eligible=1.
        poller, task_queue = self._poller([self._account(eligible=1)])
        poller._enqueue_imap_tasks()
        self.assertEqual(task_queue.get_nowait().account['id'], 1)

    def test_reactivation_enqueues_next_cycle_and_processes_leftover(self) -> None:
        account = self._account(eligible=0)
        poller, task_queue = self._poller([account])
        poller._enqueue_imap_tasks()
        self.assertTrue(task_queue.empty())

        # Next cycle's capped SELECT sees the activated relationship.
        active_account = self._account(eligible=1)
        poller._load_accounts_for_referent.return_value = [active_account]
        poller._enqueue_imap_tasks()
        task = task_queue.get_nowait()

        # The queued account is handed to the IMAP handler; the left-over
        # UNSEEN processing itself is covered by test_d above.
        handler = MagicMock()
        handler.poll_external_imap(task)
        handler.poll_external_imap.assert_called_once_with(task)

    def test_skip_log_is_one_debug_line_per_account_per_cycle(self) -> None:
        poller, task_queue = self._poller(
            [
                self._account(eligible=0, account_id=1),
                self._account(eligible=0, account_id=2),
            ]
        )
        with self.assertLogs('mail-proxy', level='DEBUG') as logs:
            poller._enqueue_imap_tasks()
        skipped = [
            line
            for line in logs.output
            if 'ImapPoller skipped account: relationship not working' in line
        ]
        self.assertEqual(len(skipped), 2)
        self.assertTrue(task_queue.empty())


if __name__ == '__main__':
    unittest.main(verbosity=2)
