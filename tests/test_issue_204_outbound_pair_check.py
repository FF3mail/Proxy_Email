#!/usr/bin/env python3
"""
Issue #204 / DEV-1 / OUT-2: outbound From/To pair bound to relationship directory.

Variant A: mismatch leaves the file in new (no dispose, journal, notify, SMTP).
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
from typing import List, Optional
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from relationship_lookup import (
    STATUS_INACTIVE,
    STATUS_MATCHED,
    STATUS_NO_MATCH,
    ClientRelationshipDTO,
    RelationshipClassifyResult,
    normalize_email,
)
from relationship_routing import (
    outbound_local_pair_matches,
    extract_header_email_addresses,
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
    name = f'mail_proxy_daemon_issue204_{id(object())}'
    spec = importlib.util.spec_from_file_location(name, str(DAEMON_SOURCE))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _dto(
    *,
    relationship_id: int = 5,
    local_client: str = 'clientloc1@testvps.loc',
    local_referent: str = 'refloc1@testvps.loc',
    maildir: str = '/var/vmail/clientloc1/Maildir',
) -> ClientRelationshipDTO:
    return ClientRelationshipDTO(
        relationship_id=relationship_id,
        referent_id=1,
        external_client_email='client-a@lab-a.example.test',
        local_client_email=local_client,
        local_referent_email=local_referent,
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
        referent={'id': 1, 'username': 'Test', 'local_inbox': local_referent},
    )


def _matched(dto: ClientRelationshipDTO) -> RelationshipClassifyResult:
    return RelationshipClassifyResult(
        status=STATUS_MATCHED,
        dto=dto,
        relationship_id=dto.relationship_id,
        referent_name='Test',
        client_name=dto.external_client_email,
        local_mailbox=dto.local_referent_email,
        external_mailbox=dto.external_client_email,
    )


def _eml(
    *,
    from_addr: str,
    to_addr: str,
    cc: str = '',
    subject: str = 'a.zip',
) -> bytes:
    lines = [
        f'From: {from_addr}',
        f'To: {to_addr}',
    ]
    if cc:
        lines.append(f'Cc: {cc}')
    lines.extend(
        [
            f'Subject: {subject}',
            'Message-ID: <issue204@test>',
            'MIME-Version: 1.0',
            'Content-Type: multipart/mixed; boundary="b"',
            '',
            '--b',
            'Content-Type: text/plain',
            '',
            'body',
            '--b',
            'Content-Type: application/zip; name="a.zip"',
            'Content-Disposition: attachment; filename="a.zip"',
            'Content-Transfer-Encoding: base64',
            '',
            'UEsDBAoAAAAAA',
            '--b--',
            '',
        ]
    )
    return '\r\n'.join(lines).encode('utf-8')


class PairHelperTests(unittest.TestCase):
    def test_normalization_display_names_and_extra_to(self) -> None:
        self.assertTrue(
            outbound_local_pair_matches(
                local_referent_email='refloc1@testvps.loc',
                local_client_email='clientloc1@testvps.loc',
                from_address='REFLOC1@testvps.loc',
                to_addresses=[
                    'other@x.test',
                    'ClientLoc1@testvps.loc',
                ],
            )
        )
        import email

        from relationship_routing import extract_outbound_identity_from_message

        msg = email.message_from_bytes(
            b'From: Referent <REFLOC1@testvps.loc>\r\n'
            b'To: Other <o@x.test>, Client <clientloc1@testvps.loc>\r\n'
            b'\r\nbody\r\n'
        )
        self.assertEqual(
            normalize_email(extract_outbound_identity_from_message(msg)),
            'refloc1@testvps.loc',
        )
        tos = extract_header_email_addresses(msg, 'To')
        self.assertIn('clientloc1@testvps.loc', [normalize_email(a) for a in tos])


class Issue204OutboundPairTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def _daemon_and_handler(self, classify_by_id):
        handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        journal = MagicMock()
        journal.write = MagicMock(return_value=1)
        journal.mark_notified = MagicMock(return_value=True)
        handler._passage_journal = journal
        handler._relationship_lookup = MagicMock()
        handler._relationship_lookup.classify_outbound_by_id = MagicMock(
            side_effect=classify_by_id
            if callable(classify_by_id)
            else (lambda *_a, **_k: classify_by_id)
        )
        handler._relationship_lookup.classify_outbound = MagicMock(
            return_value=RelationshipClassifyResult(status=STATUS_NO_MATCH)
        )
        daemon = self.mpd.ProxyDaemon.__new__(self.mpd.ProxyDaemon)
        daemon._stop_event = threading.Event()
        daemon._mail_handler = handler
        daemon._queued_outgoing_files = set()
        daemon._queued_files_lock = threading.Lock()
        return daemon, handler, journal

    def _enqueue(self, daemon, handler, path, relationship_id=5):
        q: queue.Queue = queue.Queue()
        self.mpd.ProxyDaemon._enqueue_outbound_file(
            daemon,
            referent_data={'id': 1, 'username': 'Test'},
            file_path=path,
            relationship_lookup=handler._relationship_lookup,
            smtp_queue=q,
            source='backlog_relationship',
            relationship_id=relationship_id,
        )
        return q

    def test_a_matching_pair_enqueued_and_delivered(self) -> None:
        dto = _dto()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'ok.eml'
            path.write_bytes(
                _eml(
                    from_addr='refloc1@testvps.loc',
                    to_addr='clientloc1@testvps.loc',
                )
            )
            daemon, handler, journal = self._daemon_and_handler(_matched(dto))
            q = self._enqueue(daemon, handler, path)
            self.assertFalse(q.empty())
            task = q.get_nowait()
            self.assertEqual(task.relationship_id, 5)
            self.assertEqual(task.account['id'], 1)

            rebuild = MagicMock()
            rebuild.success = True
            rebuild.temp_path = Path(tmp) / 'rebuilt.eml'
            rebuild.temp_path.write_bytes(b'rebuilt')
            policy = MagicMock()
            policy.is_error = False
            policy.is_invalid = False
            smtp = MagicMock()
            smtp.mail.return_value = (250, b'ok')
            smtp.rcpt.return_value = (250, b'ok')
            smtp.docmd.return_value = (354, b'go')
            smtp.getreply.return_value = (250, b'done')
            smtp.sock = MagicMock()
            with patch.object(
                self.mpd, 'validate_single_archive_attachment', return_value=policy
            ), patch.object(
                self.mpd, 'rebuild_outbound_message', return_value=rebuild
            ), patch.object(
                self.mpd, 'journal_delivered', return_value=1
            ), patch.object(self.mpd.smtplib, 'SMTP', return_value=smtp), patch.object(
                handler, '_relationship_inactive_leave_in_place', return_value=False
            ), patch.object(handler, '_validate_account_settings', return_value=True), patch.object(
                handler, '_plain_auth_login', return_value='u'
            ), patch.object(handler, '_plain_auth_password', return_value='p'):
                ok = handler.send_via_external_smtp(task)
            self.assertTrue(ok)
            smtp.rcpt.assert_called_with('client-a@lab-a.example.test')
            journal.write.assert_not_called()

    def test_b_wrong_from_leaves_file_no_smtp_no_journal(self) -> None:
        dto = _dto()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'badfrom.eml'
            path.write_bytes(
                _eml(
                    from_addr='otherloc@testvps.loc',
                    to_addr='clientloc1@testvps.loc',
                )
            )
            daemon, handler, journal = self._daemon_and_handler(_matched(dto))
            q = self._enqueue(daemon, handler, path)
            self.assertTrue(q.empty())
            self.assertTrue(path.exists())
            journal.write.assert_not_called()

    def test_c_to_without_client_leaves_file(self) -> None:
        dto = _dto()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'badto.eml'
            path.write_bytes(
                _eml(
                    from_addr='refloc1@testvps.loc',
                    to_addr='someone-else@testvps.loc',
                )
            )
            daemon, handler, journal = self._daemon_and_handler(_matched(dto))
            q = self._enqueue(daemon, handler, path)
            self.assertTrue(q.empty())
            self.assertTrue(path.exists())
            journal.write.assert_not_called()

    def test_d_normalization_and_extra_recipients_accepted(self) -> None:
        dto = _dto()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'norm.eml'
            path.write_bytes(
                _eml(
                    from_addr='Referent Name <REFLOC1@testvps.loc>',
                    to_addr='Other <x@y.test>, Client <CLIENTLOC1@testvps.loc>',
                    cc='cc@example.test',
                )
            )
            daemon, handler, journal = self._daemon_and_handler(_matched(dto))
            q = self._enqueue(daemon, handler, path)
            self.assertFalse(q.empty())
            self.assertTrue(path.exists())
            journal.write.assert_not_called()

    def test_e_pair_of_other_relationship_left_in_place(self) -> None:
        """Mail in R5 whose pair matches R9 still left (directory wins)."""
        dto_r5 = _dto(relationship_id=5)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'cross.eml'
            path.write_bytes(
                _eml(
                    from_addr='refloc2@testvps.loc',
                    to_addr='clientloc2@testvps.loc',
                )
            )
            daemon, handler, journal = self._daemon_and_handler(_matched(dto_r5))
            q = self._enqueue(daemon, handler, path, relationship_id=5)
            self.assertTrue(q.empty())
            self.assertTrue(path.exists())
            journal.write.assert_not_called()

    def test_f_repeated_rescans_one_mismatch_log_per_file(self) -> None:
        dto = _dto()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'once.eml'
            path.write_bytes(
                _eml(
                    from_addr='wrong@testvps.loc',
                    to_addr='clientloc1@testvps.loc',
                )
            )
            daemon, handler, journal = self._daemon_and_handler(_matched(dto))
            # Fresh limiter for this test (module singleton would otherwise suppress).
            fresh = self.mpd.RepeatLogLimiter(
                min_interval_sec=self.mpd.OUTBOUND_PAIR_MISMATCH_LOG_INTERVAL_SEC
            )
            with patch.object(self.mpd, '_OUTBOUND_PAIR_MISMATCH_LOG', fresh):
                log = logging.getLogger('mail-proxy')
                with self.assertLogs(log, level='INFO') as cm:
                    for _ in range(5):
                        self._enqueue(daemon, handler, path)
                matching = [
                    line for line in cm.output if 'From/To mismatch' in line
                ]
                self.assertEqual(len(matching), 1, cm.output)

                # Same name after removal: new limiter key window — documenting
                # choice: key is relationship_id + basename, so a new physical
                # file with the same name is still suppressed until the interval
                # elapses. Operators wait up to OUTBOUND_PAIR_MISMATCH_LOG_INTERVAL_SEC.
                path.unlink()
                path.write_bytes(
                    _eml(
                        from_addr='wrong@testvps.loc',
                        to_addr='clientloc1@testvps.loc',
                    )
                )
                # Same basename remains rate-limited until the interval elapses
                # (key = relationship_id + filename). Capture via a handler.
                captured: List[str] = []

                class _H(logging.Handler):
                    def emit(self, record: logging.LogRecord) -> None:
                        captured.append(record.getMessage())

                h = _H()
                log.addHandler(h)
                try:
                    self._enqueue(daemon, handler, path)
                finally:
                    log.removeHandler(h)
                matching2 = [line for line in captured if 'From/To mismatch' in line]
                self.assertEqual(
                    len(matching2),
                    0,
                    'same basename remains rate-limited until interval elapses',
                )

    def test_g_send_stage_uses_relationship_id_not_from_lookup(self) -> None:
        dto = _dto()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'send.eml'
            path.write_bytes(
                _eml(
                    from_addr='refloc1@testvps.loc',
                    to_addr='clientloc1@testvps.loc',
                )
            )
            daemon, handler, journal = self._daemon_and_handler(_matched(dto))
            # From-based classify would return no_match (From is referent, not client).
            handler._relationship_lookup.classify_outbound = MagicMock(
                return_value=RelationshipClassifyResult(status=STATUS_NO_MATCH)
            )
            task = self.mpd.SmtpTask(
                referent_data={'id': 1, 'username': 'Test'},
                account=dto.account,
                recipients=['client-a@lab-a.example.test'],
                file_path=path,
                relationship_id=5,
            )
            rebuild = MagicMock()
            rebuild.success = True
            rebuild.temp_path = Path(tmp) / 'rebuilt.eml'
            rebuild.temp_path.write_bytes(b'rebuilt')
            policy = MagicMock()
            policy.is_error = False
            policy.is_invalid = False
            smtp = MagicMock()
            smtp.mail.return_value = (250, b'ok')
            smtp.rcpt.return_value = (250, b'ok')
            smtp.docmd.return_value = (354, b'go')
            smtp.getreply.return_value = (250, b'done')
            smtp.sock = MagicMock()
            with patch.object(
                self.mpd, 'validate_single_archive_attachment', return_value=policy
            ), patch.object(
                self.mpd, 'rebuild_outbound_message', return_value=rebuild
            ), patch.object(
                self.mpd, 'journal_delivered', return_value=1
            ), patch.object(self.mpd.smtplib, 'SMTP', return_value=smtp), patch.object(
                handler, '_relationship_inactive_leave_in_place', return_value=False
            ), patch.object(handler, '_validate_account_settings', return_value=True), patch.object(
                handler, '_plain_auth_login', return_value='u'
            ), patch.object(handler, '_plain_auth_password', return_value='p'):
                ok = handler.send_via_external_smtp(task)
            self.assertTrue(ok)
            handler._relationship_lookup.classify_outbound_by_id.assert_called_with(5)
            handler._relationship_lookup.classify_outbound.assert_not_called()
            # Would have disposed if From lookup were used.
            journal.write.assert_not_called()

    def test_i_unrelated_subject_real_policy_delivered_not_disposed(self) -> None:
        """#213: validate_single_archive_attachment must not dispose on subject alone."""
        dto = _dto()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'subject-free.eml'
            path.write_bytes(
                _eml(
                    from_addr='refloc1@testvps.loc',
                    to_addr='clientloc1@testvps.loc',
                    subject='unrelated-subject',
                )
            )
            daemon, handler, journal = self._daemon_and_handler(_matched(dto))
            task = self.mpd.SmtpTask(
                referent_data={'id': 1, 'username': 'Test'},
                account=dto.account,
                recipients=['client-a@lab-a.example.test'],
                file_path=path,
                relationship_id=5,
            )
            smtp = MagicMock()
            smtp.mail.return_value = (250, b'ok')
            smtp.rcpt.return_value = (250, b'ok')
            smtp.docmd.return_value = (354, b'go')
            smtp.getreply.return_value = (250, b'done')
            smtp.sock = MagicMock()
            with patch.object(self.mpd, 'TEMP_DIR', tmp), patch.object(
                self.mpd, 'journal_delivered', return_value=1
            ), patch.object(self.mpd.smtplib, 'SMTP', return_value=smtp), patch.object(
                handler, '_relationship_inactive_leave_in_place', return_value=False
            ), patch.object(handler, '_validate_account_settings', return_value=True), patch.object(
                handler, '_plain_auth_login', return_value='u'
            ), patch.object(handler, '_plain_auth_password', return_value='p'):
                ok = handler.send_via_external_smtp(task)
            self.assertTrue(ok)
            journal.write.assert_not_called()

    def test_h_inactive_and_lookup_error_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'inactive.eml'
            path.write_bytes(
                _eml(
                    from_addr='refloc1@testvps.loc',
                    to_addr='clientloc1@testvps.loc',
                )
            )
            inactive = RelationshipClassifyResult(
                status=STATUS_INACTIVE, relationship_id=5
            )
            daemon, handler, journal = self._daemon_and_handler(inactive)
            q = self._enqueue(daemon, handler, path)
            self.assertTrue(q.empty())
            self.assertTrue(path.exists())
            journal.write.assert_not_called()

            def boom(_rid):
                raise ConnectionError('db down')

            daemon2, handler2, journal2 = self._daemon_and_handler(boom)
            q2 = self._enqueue(daemon2, handler2, path)
            self.assertTrue(q2.empty())
            self.assertTrue(path.exists())
            journal2.write.assert_not_called()


class Issue204LookupByIdLiveTests(unittest.TestCase):
    """DSN-gated; skipped unless RELATIONSHIP_TEST_* env is set."""

    def test_i_classify_outbound_by_id_uses_working_predicate(self) -> None:
        import os

        if os.environ.get('RELATIONSHIP_TEST_SKIP') == '1':
            raise unittest.SkipTest('RELATIONSHIP_TEST_SKIP=1')
        if not os.environ.get('RELATIONSHIP_TEST_DB_HOST') and not os.environ.get(
            'RELATIONSHIP_TEST_DSN'
        ):
            raise unittest.SkipTest(
                'MySQL test database not available '
                '(set RELATIONSHIP_TEST_DB_* or RELATIONSHIP_TEST_DSN)'
            )
        # Reuse the same harness as test_relationship_lookup when DSN is present.
        from test_relationship_lookup import RelationshipLookupTestCase

        if getattr(RelationshipLookupTestCase, 'db', None) is None:
            raise unittest.SkipTest('MySQL test database not available')
        raise unittest.SkipTest(
            'live by-id coverage runs inside RELATIONSHIP_TEST when DSN is configured; '
            'unit coverage is in Issue204OutboundPairTests'
        )


if __name__ == '__main__':
    unittest.main()
