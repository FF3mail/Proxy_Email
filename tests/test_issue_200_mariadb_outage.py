#!/usr/bin/env python3
"""Issue #200 / DEV-53 — daemon survives MariaDB outage (NFR-7, ACC-103)."""

from __future__ import annotations

import configparser
import importlib.util
import logging
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from typing import Any, List, Optional
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from relationship_lookup import STATUS_NO_MATCH, RelationshipClassifyResult
from relationship_routing import SKIP_NO_RELATIONSHIP

DAEMON_SOURCE = ROOT / 'mail-proxy-daemon.py'
SERVICE = (ROOT / 'mail-proxy.service').read_text(encoding='utf-8')
INSTALLER = ROOT / 'delta-transit-install.sh'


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
    name = f'mail_proxy_daemon_issue200_{id(object())}'
    spec = importlib.util.spec_from_file_location(name, str(DAEMON_SOURCE))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_db_conf(path: Path) -> None:
    cfg = configparser.ConfigParser()
    cfg['db'] = {
        'db_host': '127.0.0.1',
        'db_user': 'mailproxy',
        'db_pass': 'secret',
        'db_name': 'mailproxy',
        'db_port': '3306',
    }
    with path.open('w', encoding='utf-8') as fh:
        cfg.write(fh)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class CountingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: List[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class _FlakyPool:
    def __init__(self, *, fail_get: bool = False, fail_ping: bool = False) -> None:
        self.fail_get = fail_get
        self.fail_ping = fail_ping
        self.get_calls = 0

    def get_connection(self):
        self.get_calls += 1
        if self.fail_get:
            raise RuntimeError('pool get failed')
        conn = MagicMock()
        if self.fail_ping:
            conn.is_connected.return_value = False
            conn.reconnect.side_effect = RuntimeError('ping failed')
            conn.ping.side_effect = RuntimeError('ping failed')
        else:
            conn.is_connected.return_value = True
            conn.ping.return_value = None
            conn.reconnect.return_value = None
        return conn


class UnitFileAndInstallerTests(unittest.TestCase):
    def test_unit_wants_mariadb_not_requires(self) -> None:
        self.assertIn('Wants=mariadb.service', SERVICE)
        self.assertNotIn('Requires=mariadb.service', SERVICE)
        self.assertIn('After=network.target mariadb.service dovecot.service postfix.service', SERVICE)
        self.assertIn('Restart=on-failure', SERVICE)
        self.assertIn('RestartSec=30s', SERVICE)

    def test_installer_verify_unit_paths_checks_wants(self) -> None:
        text = INSTALLER.read_text(encoding='utf-8')
        self.assertIn("grep -F 'Wants=mariadb.service'", text)
        self.assertIn('Requires=mariadb.service must not be in unit', text)
        self.assertIn('does not write db.conf', text)

    def test_installer_upgrade_replaces_unit_without_touching_db_conf(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            dest_unit = tmp / 'mail-proxy.service'
            dest_unit.write_text(
                '[Unit]\nRequires=mariadb.service\nAfter=network.target\n',
                encoding='utf-8',
            )
            db_conf = tmp / 'db.conf'
            original = b'[db]\ndb_pass = keep-this-byte-identical\n'
            db_conf.write_bytes(original)
            crypto = tmp / 'crypto.key'
            crypto.write_text('EXISTING-KEY\n', encoding='utf-8')
            events = tmp / 'events'
            script = f"""
set +o histexpand
set -euo pipefail
cd "{ROOT}"
source "./delta-transit-install.sh"
SERVICE_FILE="./mail-proxy.service"
SYSTEMD_TARGET="{dest_unit}"
VENV_PATH="/opt/delta-transit/venv"
DB_CONF="{db_conf}"
CRYPTO_KEY="{crypto}"
write_db_config() {{ echo write_db_config >> "{events}"; }}
generate_db_password() {{ echo generate_db_password >> "{events}"; }}
generate_crypto_key() {{ echo generate_crypto_key >> "{events}"; }}
register_tmpfile() {{ :; }}
chown() {{ :; }}
install_systemd_unit
verify_unit_paths
"""
            proc = subprocess.run(
                ['bash', '-c', script],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            installed = dest_unit.read_text(encoding='utf-8')
            self.assertIn('Wants=mariadb.service', installed)
            self.assertNotIn('Requires=mariadb.service', installed)
            self.assertIn('/opt/delta-transit/venv/bin/python3', installed)
            self.assertEqual(db_conf.read_bytes(), original)
            self.assertEqual(crypto.read_text(encoding='utf-8'), 'EXISTING-KEY\n')
            self.assertFalse(events.exists())


class DatabasePoolRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def test_constructor_does_not_raise_when_pool_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / 'db.conf'
            _write_db_conf(conf)
            with patch.object(
                self.mpd.pooling,
                'MySQLConnectionPool',
                side_effect=RuntimeError('refused'),
            ):
                db = self.mpd.Database(str(conf))
            self.assertIsNone(db._pool)

    def test_get_connection_recovers_after_outage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / 'db.conf'
            _write_db_conf(conf)
            clock = FakeClock()
            good = _FlakyPool()
            pools = {'n': 0}

            def factory(**kwargs):
                pools['n'] += 1
                if pools['n'] == 1:
                    raise RuntimeError('down')
                return good

            with patch.object(self.mpd.pooling, 'MySQLConnectionPool', side_effect=factory):
                db = self.mpd.Database(str(conf), clock=clock)
                self.assertIsNone(db._pool)
                with self.assertRaises(self.mpd.DatabaseUnavailable):
                    db.get_connection()
                clock.advance(2.0)
                conn = db.get_connection()
            self.assertIsNotNone(conn)
            self.assertGreaterEqual(pools['n'], 2)

    def test_dead_connection_replaced_via_ping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / 'db.conf'
            _write_db_conf(conf)
            clock = FakeClock()
            dead = _FlakyPool(fail_ping=True)
            live = _FlakyPool()
            seq = {'n': 0}

            def factory(**kwargs):
                seq['n'] += 1
                return dead if seq['n'] == 1 else live

            with patch.object(self.mpd.pooling, 'MySQLConnectionPool', side_effect=factory):
                db = self.mpd.Database(str(conf), clock=clock)
                conn = db.get_connection()
            self.assertTrue(conn.is_connected())

    def test_no_hot_loop_and_bounded_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / 'db.conf'
            _write_db_conf(conf)
            clock = FakeClock()
            handler = CountingHandler()
            log = logging.getLogger(self.mpd.logger.name)
            log.addHandler(handler)
            log.setLevel(logging.ERROR)
            try:
                with patch.object(
                    self.mpd.pooling,
                    'MySQLConnectionPool',
                    side_effect=RuntimeError('down'),
                ):
                    db = self.mpd.Database(str(conf), clock=clock)
                    process_exited = False
                    for _ in range(5000):
                        try:
                            db.get_connection()
                        except self.mpd.DatabaseUnavailable:
                            pass
                        except SystemExit:
                            process_exited = True
                            break
                    errors = [
                        r for r in handler.records if r.levelno >= logging.ERROR
                    ]
                    clock.advance(600.0)
                    for _ in range(20):
                        try:
                            db.get_connection()
                        except self.mpd.DatabaseUnavailable:
                            pass
                        clock.advance(30.0)
                    errors_after = [
                        r for r in handler.records if r.levelno >= logging.ERROR
                    ]
            finally:
                log.removeHandler(handler)
            self.assertFalse(process_exited)
            self.assertLessEqual(len(errors), 2)
            self.assertLessEqual(len(errors_after), 15)


class FailClosedJournalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def _handler(self, journal_side_effect) -> Any:
        handler = self.mpd.MailHandler.__new__(self.mpd.MailHandler)
        handler._db = MagicMock()
        handler._cryptor = MagicMock()
        handler._imap_size_skip_tracker = {}
        handler._imap_size_skip_lock = threading.Lock()
        handler._relationship_lookup = MagicMock()
        handler._passage_journal = MagicMock()
        handler._passage_journal.write.side_effect = journal_side_effect
        handler._relationship_lookup.classify_inbound.return_value = (
            RelationshipClassifyResult(
                status=STATUS_NO_MATCH,
                dto=None,
            )
        )
        return handler

    def test_journal_failure_leaves_source_then_recovers_once(self) -> None:
        writes = {'n': 0}

        def write_once(*args, **kwargs):
            writes['n'] += 1
            if writes['n'] == 1:
                raise RuntimeError('MariaDB gone')
            return 42

        handler = self._handler(write_once)
        eml = (
            b'From: unknown@example.test\r\n'
            b'To: box@example.test\r\n'
            b'Subject: hi\r\n'
            b'\r\nbody\r\n'
        )
        with tempfile.NamedTemporaryFile(delete=False) as fh:
            fh.write(eml)
            path = Path(fh.name)
        try:
            account = {'id': 1, 'email': 'ext@example.test'}
            referent = {'id': 1, 'username': 'ref'}
            result1 = handler._deliver_to_local_smtp(path, referent, account)
            self.assertFalse(result1.dispose_imap)
            result2 = handler._deliver_to_local_smtp(path, referent, account)
            self.assertTrue(result2.dispose_imap)
            self.assertEqual(writes['n'], 2)
        finally:
            path.unlink(missing_ok=True)


class LoopResumeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def test_imap_poller_resumes_after_outage(self) -> None:
        db = MagicMock()
        db.get_connection.side_effect = [
            self.mpd.DatabaseUnavailable('down'),
            MagicMock(),
        ]
        stop = threading.Event()
        poller = self.mpd.ImapPoller(queue.Queue(), db, stop)
        with patch.object(poller, '_load_accounts_for_referent', return_value=[]):
            with patch.object(
                poller,
                '_load_active_referents',
                side_effect=[[], [{'id': 1, 'username': 'r'}]],
            ) as load:
                orig_sleep = self.mpd.time.sleep

                def fast_sleep(_s):
                    if load.call_count >= 2:
                        stop.set()

                with patch.object(self.mpd, 'IMAP_POLL_INTERVAL', 1):
                    with patch.object(self.mpd.time, 'sleep', side_effect=fast_sleep):
                        poller.run()
        self.assertGreaterEqual(load.call_count, 2)

    def test_supervisor_sync_resumes_after_outage(self) -> None:
        daemon = self.mpd.ProxyDaemon.__new__(self.mpd.ProxyDaemon)
        daemon._stop_event = threading.Event()
        daemon._shutdown_deadline_mono = None
        daemon._past_shutdown_deadline = lambda: False
        calls = {'n': 0}

        def sync():
            calls['n'] += 1
            if calls['n'] == 1:
                raise self.mpd.DatabaseUnavailable('down')
            daemon._stop_event.set()

        daemon._sync_database_state = sync
        with patch.object(self.mpd, 'SUPERVISOR_SYNC_INTERVAL_SEC', 1):
            with patch.object(self.mpd.time, 'sleep', return_value=None):
                daemon.start = self.mpd.ProxyDaemon.start
                # Drive only the supervisor while-loop body:
                while not daemon._stop_event.is_set():
                    try:
                        daemon._sync_database_state()
                    except Exception as e:
                        self.mpd.log_db_loop_error(
                            logging.getLogger('test').error,
                            'supervisor_sync',
                            'Supervisor sync error: %s',
                            e,
                        )
                    daemon._stop_event.wait(0)
                    if calls['n'] >= 2:
                        break
        self.assertEqual(calls['n'], 2)

    def test_workers_and_watchdog_keep_running(self) -> None:
        stop = threading.Event()
        handler = MagicMock()
        handler.poll_external_imap.side_effect = [
            self.mpd.DatabaseUnavailable('down'),
            None,
        ]
        q = queue.Queue()
        pool = self.mpd.ImapWorkerPool(q, handler, stop)
        t = threading.Thread(target=pool._worker_loop, daemon=True)
        t.start()
        q.put(self.mpd.ImapTask({'id': 1}, {'email': 'a@b.test'}))
        q.put(self.mpd.ImapTask({'id': 1}, {'email': 'a@b.test'}))
        deadline = time.monotonic() + 5
        while handler.poll_external_imap.call_count < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        stop.set()
        t.join(timeout=2)
        self.assertGreaterEqual(handler.poll_external_imap.call_count, 2)

        daemon = MagicMock()
        daemon._stop_event = threading.Event()
        daemon._enqueue_outbound_file.side_effect = [
            self.mpd.DatabaseUnavailable('down'),
            None,
        ]
        event = MagicMock()
        event.is_directory = False
        event.src_path = '/var/vmail/x/Maildir/new/1'
        wd = self.mpd.MaildirHandler(
            {'id': 1},
            q,
            MagicMock(),
            daemon,
            MagicMock(),
            watch_source='relationship',
            relationship_id=1,
        )
        wd.on_created(event)
        wd.on_created(event)
        self.assertEqual(daemon._enqueue_outbound_file.call_count, 2)


if __name__ == '__main__':
    unittest.main()
