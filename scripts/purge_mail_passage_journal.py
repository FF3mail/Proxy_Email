#!/usr/bin/env python3
"""
Daily purge of mail_passage_journal rows older than 1 year (PROMPT-79.2 / ADR-001).

Timestamps in the table are application-UTC naive DATETIME values. Comparison
uses an application-computed UTC cutoff (not MySQL NOW()).

Usage:
  python3 scripts/purge_mail_passage_journal.py

Production schedule: systemd timer ``mail-proxy-journal-purge.timer`` (installer).

Reads DB credentials from /etc/mail-proxy/db.conf ([db] section, same as the daemon).
"""

from __future__ import annotations

import argparse
import configparser
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol

try:
    import mysql.connector
    from mysql.connector import Error as MySQLError
except ImportError:
    print('mysql-connector-python is required', file=sys.stderr)
    sys.exit(2)

logger = logging.getLogger(__name__)

DEFAULT_DB_CONF = '/etc/mail-proxy/db.conf'
RETENTION_DAYS = 365
BATCH_SIZE = 1000
BATCH_PAUSE_SEC = 0.2
LOCK_WAIT_TIMEOUT_SEC = 5
MAX_RUNTIME_SEC = 1800
BATCH_RETRIES = 3

DELETE_BATCH_SQL = (
    'DELETE FROM mail_passage_journal WHERE event_ts < %s ORDER BY event_ts LIMIT %s'
)
COUNT_SQL = 'SELECT COUNT(*) FROM mail_passage_journal WHERE event_ts < %s'

_LOCK_RETRY_ERRNOS = frozenset({1205, 1213})


class _MonotonicClock(Protocol):
    def __call__(self) -> float:
        ...


class _Sleeper(Protocol):
    def __call__(self, seconds: float) -> None:
        ...


def utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def load_db_config(path: str) -> dict:
    """Load /etc/mail-proxy/db.conf ([db] db_host/db_user/db_pass/db_name)."""
    parser = configparser.ConfigParser()
    if not parser.read(path):
        raise FileNotFoundError(f'Cannot read DB conf: {path}')
    if 'db' in parser:
        section = parser['db']
        return {
            'host': section.get('db_host', 'localhost'),
            'port': int(section.get('db_port', '3306')),
            'user': section.get('db_user'),
            'password': section.get('db_pass'),
            'database': section.get('db_name', 'mail_proxy'),
        }
    section_name = 'database' if parser.has_section('database') else parser.sections()[0]
    cfg = parser[section_name]
    return {
        'host': cfg.get('host', 'localhost'),
        'port': int(cfg.get('port', '3306')),
        'user': cfg.get('user'),
        'password': cfg.get('password'),
        'database': cfg.get('database', 'mail_proxy'),
    }


def configure_session(cursor: mysql.connector.cursor.MySQLCursor) -> None:
    cursor.execute('SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED')
    cursor.execute(
        'SET SESSION innodb_lock_wait_timeout = %s',
        (LOCK_WAIT_TIMEOUT_SEC,),
    )
    try:
        cursor.execute(
            'SET SESSION lock_wait_timeout = %s',
            (LOCK_WAIT_TIMEOUT_SEC,),
        )
    except MySQLError:
        pass


def is_lock_retry_error(exc: BaseException) -> bool:
    errno = getattr(exc, 'errno', None)
    return errno in _LOCK_RETRY_ERRNOS


def execute_batch_delete(
    cursor: mysql.connector.cursor.MySQLCursor,
    cutoff_s: str,
    batch_size: int,
) -> int:
    cursor.execute(DELETE_BATCH_SQL, (cutoff_s, batch_size))
    return int(cursor.rowcount)


def purge_batches(
    conn: mysql.connector.connection.MySQLConnection,
    cutoff_s: str,
    *,
    batch_size: int = BATCH_SIZE,
    batch_pause_sec: float = BATCH_PAUSE_SEC,
    max_runtime_sec: float = MAX_RUNTIME_SEC,
    batch_retries: int = BATCH_RETRIES,
    monotonic: _MonotonicClock = time.monotonic,
    sleep: _Sleeper = time.sleep,
) -> tuple[int, int, bool]:
    """
    Delete stale journal rows in batches.

    Returns (total_deleted, batches_executed, stopped_by_time_limit).
  """
    deadline = monotonic() + max_runtime_sec
    total_deleted = 0
    batch_count = 0
    stopped_by_time = False
    cursor = conn.cursor()
    try:
        configure_session(cursor)
        while True:
            if monotonic() >= deadline:
                stopped_by_time = True
                break
            deleted = _delete_batch_with_retries(
                conn,
                cursor,
                cutoff_s,
                batch_size,
                batch_retries=batch_retries,
            )
            if deleted == 0:
                break
            conn.commit()
            total_deleted += deleted
            batch_count += 1
            if deleted < batch_size:
                break
            if monotonic() >= deadline:
                stopped_by_time = True
                break
            sleep(batch_pause_sec)
    finally:
        cursor.close()
    return total_deleted, batch_count, stopped_by_time


def _delete_batch_with_retries(
    conn: mysql.connector.connection.MySQLConnection,
    cursor: mysql.connector.cursor.MySQLCursor,
    cutoff_s: str,
    batch_size: int,
    *,
    batch_retries: int,
) -> int:
    attempt = 0
    while True:
        try:
            return execute_batch_delete(cursor, cutoff_s, batch_size)
        except MySQLError as exc:
            if is_lock_retry_error(exc) and attempt < batch_retries:
                attempt += 1
                try:
                    conn.rollback()
                except MySQLError:
                    pass
                continue
            raise


def purge(
    *,
    db_conf: str,
    retention_days: int = RETENTION_DAYS,
    dry_run: bool = False,
    connect: Callable[..., mysql.connector.connection.MySQLConnection] | None = None,
    monotonic: _MonotonicClock = time.monotonic,
    sleep: _Sleeper = time.sleep,
) -> int:
    cutoff = utc_now_naive() - timedelta(days=retention_days)
    cutoff_s = cutoff.strftime('%Y-%m-%d %H:%M:%S')
    cfg = load_db_config(db_conf)
    connector = connect or mysql.connector.connect
    conn = connector(
        host=cfg['host'],
        port=cfg['port'],
        user=cfg['user'],
        password=cfg['password'],
        database=cfg['database'],
    )
    try:
        cursor = conn.cursor()
        try:
            if dry_run:
                cursor.execute(COUNT_SQL, (cutoff_s,))
                count = int(cursor.fetchone()[0])
                logger.info(
                    'dry-run: would delete %s rows older than retention cutoff',
                    count,
                )
                return count
            configure_session(cursor)
        finally:
            cursor.close()

        total_deleted, batch_count, stopped_by_time = purge_batches(
            conn,
            cutoff_s,
            monotonic=monotonic,
            sleep=sleep,
        )
        if stopped_by_time:
            logger.info('stopped by time limit, more rows remain')
        logger.info(
            'purge complete: deleted %s rows in %s batches',
            total_deleted,
            batch_count,
        )
        return total_deleted
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format='%(levelname)s %(message)s',
        stream=sys.stderr,
    )
    parser = argparse.ArgumentParser(description='Purge mail_passage_journal older than 1 year')
    parser.add_argument('--db-conf', default=DEFAULT_DB_CONF)
    parser.add_argument('--retention-days', type=int, default=RETENTION_DAYS)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    try:
        purge(db_conf=args.db_conf, retention_days=args.retention_days, dry_run=args.dry_run)
    except MySQLError as exc:
        logger.error('database error: %s', exc)
        return 1
    except Exception as exc:
        logger.error('purge failed: %s', exc)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())