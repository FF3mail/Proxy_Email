#!/usr/bin/env python3
"""Regression and batch purge behavior for mail_passage_journal (issue #208)."""

from __future__ import annotations

import configparser
import importlib.util
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.test_supervisor_db_mariadb_integration import (  # noqa: E402
    DSN_ENV,
    live_mariadb_skip_reason,
)


def _load_purge_module():
    path = ROOT / 'scripts' / 'purge_mail_passage_journal.py'
    spec = importlib.util.spec_from_file_location('purge_mail_passage_journal', path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class PurgeDbConfRegressionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.purge = _load_purge_module()

    def test_load_db_config_reads_daemon_db_section_keys(self) -> None:
        text = (
            "[db]\n"
            "db_host = 127.0.0.1\n"
            "db_port = 3306\n"
            "db_user = mailproxy\n"
            "db_pass = s3cret\n"
            "db_name = mail_proxy\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'db.conf'
            path.write_text(text, encoding='utf-8')
            cfg = self.purge.load_db_config(str(path))
        self.assertEqual(cfg['host'], '127.0.0.1')
        self.assertEqual(cfg['port'], 3306)
        self.assertEqual(cfg['user'], 'mailproxy')
        self.assertEqual(cfg['password'], 's3cret')
        self.assertEqual(cfg['database'], 'mail_proxy')

    def test_load_db_config_fallback_generic_keys(self) -> None:
        text = (
            "[database]\n"
            "host = localhost\n"
            "port = 3307\n"
            "user = u\n"
            "password = p\n"
            "database = mail_proxy\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'db.conf'
            path.write_text(text, encoding='utf-8')
            cfg = self.purge.load_db_config(str(path))
        self.assertEqual(cfg['host'], 'localhost')
        self.assertEqual(cfg['port'], 3307)
        self.assertEqual(cfg['user'], 'u')
        self.assertEqual(cfg['password'], 'p')

    def test_pre_fix_generic_keys_miss_daemon_layout(self) -> None:
        text = (
            "[db]\n"
            "db_host = 127.0.0.1\n"
            "db_user = mailproxy\n"
            "db_pass = s3cret\n"
            "db_name = mail_proxy\n"
        )
        parser = configparser.ConfigParser()
        parser.read_string(text)
        section = parser['db']
        self.assertIsNone(section.get('host'))
        self.assertIsNone(section.get('user'))
        self.assertIsNone(section.get('password'))
        self.assertEqual(section.get('db_host'), '127.0.0.1')


class _FakeCursor:
    def __init__(
        self,
        *,
        rowcounts: list[int] | None = None,
        fail_attempts: dict[int, BaseException] | None = None,
        session_calls: list[str] | None = None,
    ) -> None:
        self._rowcounts = list(rowcounts or [])
        self._fail_attempts = fail_attempts or {}
        self._attempt = 0
        self.executed: list[tuple[str, tuple | None]] = []
        self.session_calls = session_calls if session_calls is not None else []

    def execute(self, sql: str, params: tuple | None = None) -> None:
        normalized = ' '.join(sql.split())
        if normalized.startswith('SET SESSION'):
            self.session_calls.append(normalized)
            return
        if 'DELETE FROM mail_passage_journal' in normalized:
            self._attempt += 1
            if self._attempt in self._fail_attempts:
                raise self._fail_attempts[self._attempt]
            if not self._rowcounts:
                self.rowcount = 0
            else:
                self.rowcount = self._rowcounts.pop(0)
            self.executed.append((normalized, params))
            return
        raise AssertionError(f'unexpected SQL: {sql!r}')

    def close(self) -> None:
        pass


class _FakeConn:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor
        self.commits = 0
        self.rollbacks = 0

    def cursor(self) -> _FakeCursor:
        return self._cursor

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        pass


class PurgeBatchLoopTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.purge = _load_purge_module()

    def test_single_partial_batch_stops_without_pause(self) -> None:
        cur = _FakeCursor(rowcounts=[3])
        conn = _FakeConn(cur)
        sleeps: list[float] = []

        total, batches, stopped = self.purge.purge_batches(
            conn,
            '2020-01-01 00:00:00',
            batch_size=1000,
            sleep=lambda s: sleeps.append(s),
        )
        self.assertEqual((total, batches, stopped), (3, 1, False))
        self.assertEqual(conn.commits, 1)
        self.assertEqual(sleeps, [])

    def test_two_full_batches_then_partial(self) -> None:
        cur = _FakeCursor(rowcounts=[1000, 1000, 10])
        conn = _FakeConn(cur)
        sleeps: list[float] = []

        total, batches, stopped = self.purge.purge_batches(
            conn,
            '2020-01-01 00:00:00',
            batch_size=1000,
            sleep=lambda s: sleeps.append(s),
        )
        self.assertEqual((total, batches, stopped), (2010, 3, False))
        self.assertEqual(conn.commits, 3)
        self.assertEqual(sleeps, [0.2, 0.2])

    def test_zero_rows_on_first_batch(self) -> None:
        cur = _FakeCursor(rowcounts=[0])
        conn = _FakeConn(cur)
        total, batches, stopped = self.purge.purge_batches(
            conn,
            '2020-01-01 00:00:00',
        )
        self.assertEqual((total, batches, stopped), (0, 0, False))
        self.assertEqual(conn.commits, 0)

    def test_time_limit_stops_with_flag(self) -> None:
        cur = _FakeCursor(rowcounts=[1000, 1000, 1000])
        conn = _FakeConn(cur)
        clock = {'t': 0.0}

        def mono() -> float:
            clock['t'] += 600.0
            return clock['t']

        total, batches, stopped = self.purge.purge_batches(
            conn,
            '2020-01-01 00:00:00',
            max_runtime_sec=900.0,
            monotonic=mono,
            sleep=lambda _s: None,
        )
        self.assertTrue(stopped)
        self.assertEqual(batches, 1)
        self.assertEqual(total, 1000)

    def test_lock_error_retries_then_succeeds(self) -> None:
        try:
            import mysql.connector
            from mysql.connector import Error as MySQLError
        except ImportError:
            self.skipTest('mysql.connector not installed')

        err = MySQLError()
        err.errno = 1213
        cur = _FakeCursor(rowcounts=[5], fail_attempts={1: err})
        conn = _FakeConn(cur)
        total, batches, _stopped = self.purge.purge_batches(
            conn,
            '2020-01-01 00:00:00',
            batch_retries=3,
        )
        self.assertEqual(total, 5)
        self.assertEqual(batches, 1)
        self.assertGreaterEqual(conn.rollbacks, 1)

    def test_lock_error_exhausted_raises(self) -> None:
        try:
            import mysql.connector
            from mysql.connector import Error as MySQLError
        except ImportError:
            self.skipTest('mysql.connector not installed')

        err = MySQLError()
        err.errno = 1205
        cur = _FakeCursor(rowcounts=[], fail_attempts={1: err, 2: err, 3: err, 4: err})
        conn = _FakeConn(cur)
        with self.assertRaises(MySQLError):
            self.purge.purge_batches(conn, '2020-01-01 00:00:00', batch_retries=3)

    def test_configure_session_sets_isolation_and_lock_timeout(self) -> None:
        try:
            import mysql.connector
        except ImportError:
            self.skipTest('mysql.connector not installed')
        cur = _FakeCursor()
        self.purge.configure_session(cur)  # type: ignore[arg-type]
        self.assertTrue(any('READ COMMITTED' in s for s in cur.session_calls))
        self.assertTrue(any('innodb_lock_wait_timeout' in s for s in cur.session_calls))

    def test_main_database_error_exits_one_without_password_in_argv(self) -> None:
        try:
            import mysql.connector
            from mysql.connector import Error as MySQLError
        except ImportError:
            self.skipTest('mysql.connector not installed')

        purge = self.purge
        with patch.object(purge, 'purge', side_effect=MySQLError(msg='access denied')):
            code = purge.main(['--db-conf', '/etc/mail-proxy/db.conf'])
        self.assertEqual(code, 1)

    def test_delete_sql_uses_order_and_limit_params(self) -> None:
        cur = _FakeCursor(rowcounts=[1])
        conn = _FakeConn(cur)
        self.purge.purge_batches(conn, '2024-06-01 12:00:00', batch_size=50)
        self.assertEqual(len(cur.executed), 1)
        _sql, params = cur.executed[0]
        self.assertEqual(params, ('2024-06-01 12:00:00', 50))
        self.assertIn('ORDER BY event_ts', _sql)
        self.assertIn('LIMIT', _sql)


def _parse_dsn(dsn: str) -> dict:
    from urllib.parse import unquote, urlparse

    parsed = urlparse(dsn)
    database = (parsed.path or '').lstrip('/')
    return {
        'host': parsed.hostname or 'localhost',
        'port': parsed.port or 3306,
        'user': unquote(parsed.username or ''),
        'password': unquote(parsed.password or ''),
        'database': database,
    }


class PurgeLiveMariaDBTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.purge = _load_purge_module()
        cls.dsn = os.environ.get(DSN_ENV, '').strip()
        if not cls.dsn:
            cls._skip_reason = f'{DSN_ENV} not set'
        else:
            cls._skip_reason = live_mariadb_skip_reason(cls.dsn)

    def setUp(self) -> None:
        if self._skip_reason:
            self.skipTest(self._skip_reason)

    def test_live_batch_purge_and_concurrent_insert(self) -> None:
        import mysql.connector

        cfg = _parse_dsn(self.dsn)
        ddl: list[str] = []
        capture = False
        schema_path = Path(__file__).resolve().parent.parent / 'schema.sql'
        for line in schema_path.read_text(encoding='utf-8').splitlines():
            if 'CREATE TABLE IF NOT EXISTS mail_passage_journal' in line:
                capture = True
            if capture:
                ddl.append(line)
                if line.strip().startswith(') ENGINE=InnoDB'):
                    break
        create_sql = '\n'.join(ddl)

        conn = mysql.connector.connect(**cfg)
        version_row = conn.cursor()
        version_row.execute('SELECT VERSION()')
        version = version_row.fetchone()[0]
        version_row.close()

        cur = conn.cursor()
        cur.execute('DROP TABLE IF EXISTS mail_passage_journal')
        cur.execute(create_sql)
        old_ts = '2020-01-01 00:00:00'
        new_ts = '2099-01-01 00:00:00'
        for _ in range(5):
            cur.execute(
                'INSERT INTO mail_passage_journal (event_ts, event_type, direction) VALUES (%s,%s,%s)',
                (old_ts, 'delivered', 'inbound'),
            )
        cur.execute(
            'INSERT INTO mail_passage_journal (event_ts, event_type, direction) VALUES (%s,%s,%s)',
            (new_ts, 'delivered', 'inbound'),
        )
        conn.commit()

        with tempfile.TemporaryDirectory() as tmp:
            conf_path = Path(tmp) / 'db.conf'
            conf_path.write_text(
                '[db]\n'
                f'db_host = {cfg["host"]}\n'
                f'db_port = {cfg["port"]}\n'
                f'db_user = {cfg["user"]}\n'
                f'db_pass = {cfg["password"]}\n'
                f'db_name = {cfg["database"]}\n',
                encoding='utf-8',
            )
            insert_done = threading.Event()
            insert_error: list[BaseException] = []

            def inserter() -> None:
                try:
                    c2 = mysql.connector.connect(**cfg)
                    c = c2.cursor()
                    c.execute(
                        'INSERT INTO mail_passage_journal (event_ts, event_type, direction) VALUES (%s,%s,%s)',
                        (new_ts, 'skipped', 'outbound'),
                    )
                    c2.commit()
                    c2.close()
                except BaseException as exc:
                    insert_error.append(exc)
                finally:
                    insert_done.set()

            t0 = time.perf_counter()
            th = threading.Thread(target=inserter)
            th.start()
            with patch.object(self.purge, 'BATCH_SIZE', 2), patch.object(self.purge, 'BATCH_PAUSE_SEC', 0.05):
                deleted = self.purge.purge(db_conf=str(conf_path), retention_days=365)
            th.join(timeout=30)
            elapsed = time.perf_counter() - t0

        self.assertFalse(insert_error, insert_error)
        self.assertTrue(insert_done.is_set())
        self.assertGreaterEqual(deleted, 5)
        cur.execute('SELECT COUNT(*) FROM mail_passage_journal')
        remaining = int(cur.fetchone()[0])
        self.assertGreaterEqual(remaining, 2)
        cur.execute('DROP TABLE IF EXISTS mail_passage_journal')
        conn.commit()
        cur.close()
        conn.close()
        print(f'LIVE MariaDB {version!r} purge latency {elapsed:.3f}s remaining_rows={remaining}')


class EventTsConventionTest(unittest.TestCase):
    def test_daemon_and_purge_share_utc_naive_helpers(self) -> None:
        purge = _load_purge_module()
        from mail_passage_journal import utc_now_naive as daemon_utc

        self.assertEqual(purge.utc_now_naive().tzinfo, None)
        self.assertEqual(daemon_utc().tzinfo, None)


if __name__ == '__main__':
    unittest.main(verbosity=2)