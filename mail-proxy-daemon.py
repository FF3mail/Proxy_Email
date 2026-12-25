#!/usr/bin/env python3
# -*- coding: utf-8 --*-
import os
import re
import sys
import time
import base64
import queue
import threading
import hashlib
import configparser
import logging
import logging.handlers
import smtplib
import imaplib
import email
import errno
import fcntl
import signal
import socket
import ssl
import ipaddress
import tempfile
import mysql.connector
from mysql.connector import pooling
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Any, Optional
from urllib.parse import urlparse
# Сторонние зависимости (устанавливаются delta-transit-install.sh из requirements.txt)
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.backends import default_backend
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

# PROMPT-58: RelationshipLookup for live relationship resolution (inbound/outbound).
# relationship_lookup.py has no top-level side effects beyond class/function defs.
from relationship_lookup import (
    RELATIONSHIP_WORKING_PREDICATE,
    RelationshipLookup,
    STATUS_INACTIVE,
    STATUS_NO_MATCH,
)
from supervisor_db import (
    SUPERVISOR_MAX_STATEMENT_TIME_SEC,
    SupervisorQueryFailed,
    format_set_statement_select,
    is_mariadb_statement_timeout,
    poller_db_permitted,
    poller_statement_cap,
    release_mysql_connection,
    rollback_connection_quietly,
    supervisor_max_statement_seconds,
)
from relationship_routing import (
    InboundDeliveryPlan,
    InboundProcessResult,
    InboundRoutingMode,
    OutboundRoutingMode,
    OutboundWatchMode,
    SKIP_NO_RELATIONSHIP,
    SKIP_RELATIONSHIP_INACTIVE,
    account_dict_from_relationship,
    disposal_reason_for_skip,
    extract_header_email_addresses,
    extract_message_from_address,
    extract_outbound_identity_from_message,
    finalize_inbound_process_result,
    outbound_local_pair_matches,
    parse_inbound_routing_mode,
    parse_outbound_routing_mode,
    parse_outbound_watch_mode,
    plan_inbound_delivery,
    plan_outbound_delivery,
)
from message_rebuild import (
    rebuild_inbound_fanout,
    rebuild_inbound_subject_template,
    rebuild_outbound_message,
)
from subject_templates import (
    PASSTHROUGH_DELIVERED,
    PASSTHROUGH_NO_MATCH,
    PASSTHROUGH_RETRY,
    PASSTHROUGH_TEMPLATE_DB_ERROR,
    SubjectTemplateLoadError,
    SubjectTemplateStore,
)
from attachment_policy import (
    classify_inbound_attachments,
    validate_single_archive_attachment,
)
from mail_passage_journal import (
    DIRECTION_INBOUND,
    DIRECTION_OUTBOUND,
    DISPOSAL_SUBJECT_TEMPLATE,
    MailPassageJournal,
    utc_now_naive,
)
from mail_disposal import (
    journal_delivered,
    journal_disposed,
    journal_skipped,
    maybe_notify_outbound_disposal,
    unlink_maildir_file,
)
from large_message_gate import (
    build_large_message_gate,
    emit_pending_configuration_warnings,
)
from mail_store_path import (
    DEFAULT_MAIL_STORE_PATH,
    MAIL_STORE_CONF_FILE,
    resolve_maildir_base,
)

# Константы конфигурации
CRYPTO_KEY_FILE = '/etc/mail-proxy/crypto.key'
DB_CONF_FILE = '/etc/mail-proxy/db.conf'
LOG_FILE = '/var/log/mail-proxy/mail-proxy-daemon.log'
# Written for panel monitor.php (PHP-FPM cannot call systemctl/shell_exec).
PID_FILE = '/run/mail-proxy/mail-proxy.pid'
# Single-instance lock (DMN-11). Override for tests via MAIL_PROXY_LOCK_FILE only.
LOCK_FILE = os.environ.get('MAIL_PROXY_LOCK_FILE', '/run/mail-proxy/mail-proxy.lock')
EXIT_LOCK_HELD = 75
_instance_lock_fd: Optional[int] = None
# Resolved at startup from mail-store.conf (issue #256); default matches legacy installs.
MAILDIR_BASE = DEFAULT_MAIL_STORE_PATH
LOCAL_SMTP_HOST = '127.0.0.1'
LOCAL_SMTP_PORT = 25
IMAP_TIMEOUT = 60
SMTP_TIMEOUT = 300
IMAP_POLL_INTERVAL = 60
# In-flight guard: one IMAP poll task per account (queued or running).
IMAP_POLL_INFLIGHT_STALE_SEC = 1800
IMAP_POLL_SKIP_LOG_INTERVAL_SEC = 300
TOKEN_REFRESH_MARGIN = 300
RETRY_DELAY = 30
OUTGOING_QUEUE_MAXSIZE = 100
CHUNK_SIZE = 65536
INOTIFY_EVENT_TIMEOUT = 1.0
REQUIRE_TLS = True
# Допустимые значения настроек аккаунта (FIX P7), синхронизированы с ENUM в schema.sql:
#   external_accounts.auth_type           ENUM('plain','oauth2')
#   external_accounts.imap_encryption     ENUM('none','ssl','tls')
#   external_accounts.smtp_encryption     ENUM('none','ssl','tls')
VALID_AUTH_TYPES = ('plain', 'oauth2')
VALID_ENCRYPTION_MODES = ('none', 'ssl', 'tls')
# Размеры пулов воркеров
IMAP_WORKER_COUNT = 20
SMTP_WORKER_COUNT = 20
# Graceful shutdown (NFR-9, ACC-102): process stop budget from first SIGTERM/SIGINT.
SYSTEMD_TIMEOUT_STOP_SEC = 60
SHUTDOWN_BUDGET_SEC = 55
SHUTDOWN_OBSERVER_JOIN_SEC = 10
SUPERVISOR_SYNC_INTERVAL_SEC = 60
# Максимальный размер централизованных очередей задач
IMAP_QUEUE_MAXSIZE = 5000
SMTP_QUEUE_MAXSIZE = 1000
DB_POOL_SIZE = 12
# MariaDB pool socket timeouts (mysql-connector-python>=9.2.0 connect args).
# connect_timeout: TCP/handshake; read_timeout/write_timeout: per socket I/O wait
# (not guaranteed wall-clock bound for an entire multi-read SQL operation).
DB_CONNECT_TIMEOUT_SEC = 10
DB_READ_TIMEOUT_SEC = 30
DB_WRITE_TIMEOUT_SEC = 30
# NFR-7 / ACC-103: bounded reconnect backoff and identical-error log interval.
DB_OUTAGE_BACKOFF_INITIAL_SEC = 1.0
DB_OUTAGE_BACKOFF_MAX_SEC = 30.0
DB_OUTAGE_LOG_INTERVAL_SEC = 60.0
# Bound RepeatLogLimiter keys (exception text must not grow the map forever).
DB_LOG_LIMITER_MAX_KEYS = 256
# Retired pools kept so a later sweep can close connections returned after discard.
DB_RETIRED_POOL_KEEP = 16
# OUT-2 / issue #204: one mismatch log per relationship+filename (supervisor rescans).
OUTBOUND_PAIR_MISMATCH_LOG_INTERVAL_SEC = 3600.0
# NFR-2 / issue #210: cap concurrent in-memory large message processing.
LARGE_MESSAGE_DEFER_LOG_INTERVAL_SEC = 60.0
LARGE_MESSAGE_GATE = build_large_message_gate()
# DEV-56 option C: SET STATEMENT max_statement_time on supervisor + ImapPoller SELECTs.
# See supervisor_db.py (never SET SESSION — shared pool serves workers).
# Директория для временных файлов демона
TEMP_DIR = '/var/spool/mail-proxy/tmp'
# NFR-10 / DEV-57: stale temp files older than 24 h, startup + hourly cleanup.
TEMP_CLEANUP_MAX_AGE_SEC = 24 * 3600
TEMP_CLEANUP_INTERVAL_SEC = 3600
_temp_cleanup_time_fn = time.time


def cleanup_stale_temp_files(
    temp_dir: str = TEMP_DIR,
    *,
    max_age_sec: float = TEMP_CLEANUP_MAX_AGE_SEC,
    now: Optional[float] = None,
) -> int:
    """Remove regular files directly under temp_dir with mtime older than max_age_sec.

    Skips directories, does not recurse, does not follow symlinks.
    Per-file errors are logged at WARNING; the pass always completes.
    """
    if now is None:
        now = _temp_cleanup_time_fn()
    removed = 0
    try:
        entries = os.scandir(temp_dir)
    except FileNotFoundError:
        logger.warning('TEMP cleanup: directory missing: %s', temp_dir)
        return 0
    except OSError as exc:
        logger.warning(
            'TEMP cleanup: cannot scan %s: %s', temp_dir, exc,
        )
        return 0
    with entries:
        for entry in entries:
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                logger.warning(
                    'TEMP cleanup: skip %s: %s', entry.name, exc,
                )
                continue
            if now - st.st_mtime <= max_age_sec:
                continue
            try:
                os.unlink(entry.path)
                removed += 1
            except OSError as exc:
                logger.warning(
                    'TEMP cleanup: could not remove %s: %s', entry.name, exc,
                )
    logger.info(
        'TEMP cleanup: removed %d stale file(s) from %s',
        removed,
        temp_dir,
    )
    return removed
# Default maximum inbound message size in bytes.
# Aligned with configure_limits.sh (~200 MiB on the wire).
# Runtime override: MAX_INBOUND_MESSAGE_BYTES=104857600
_DEFAULT_MAX_INBOUND = 200 * 1024 * 1024
MAX_INBOUND_MESSAGE_BYTES = int(
    os.environ.get('MAX_INBOUND_MESSAGE_BYTES', _DEFAULT_MAX_INBOUND)
)
# PROMPT-79.1: process-global routing/watch (systemd drop-in, live-only).
INBOUND_ROUTING_MODE = parse_inbound_routing_mode()
OUTBOUND_ROUTING_MODE = parse_outbound_routing_mode()
OUTBOUND_WATCH_MODE = parse_outbound_watch_mode()
# After this many consecutive size skips for the same message, mark it Seen.
MAX_SIZE_SKIP_RETRIES = 3
# Hard cap on the process-local skip tracker.
MAX_SIZE_SKIP_TRACKER_ENTRIES = 10000
# INB-3: consecutive delete failures for one (account_id, uid) before the
# message is left \Seen and no longer rolled back to UNSEEN.
INBOUND_DELETE_FAILURE_MAX = 3
MAX_INBOUND_DELETE_FAILURE_ENTRIES = 10000
# Legacy local_* columns may still be loaded for display/collision diagnostics only.
# Normal relationship routing must not use them as mailbox owners.
_REFERENT_ROW_COLUMNS = 'id, username, local_inbox, local_outbox'
GCM_PREFIX = 'gcm:'
GCM_NONCE_LENGTH = 12
GCM_TAG_LENGTH = 16
EXPECTED_KEY_HEX_LENGTH = 64


class _UtcOffsetLogFormatter(logging.Formatter):
    """UTC log timestamps with explicit +00:00 offset (NFR-12 / ACC-100)."""

    def formatTime(
        self, record: logging.LogRecord, datefmt: str | None = None
    ) -> str:
        dt = datetime.fromtimestamp(record.created, tz=timezone.utc)
        return dt.strftime('%Y-%m-%dT%H:%M:%S+00:00')


# Настройка логирования
def setup_logging() -> logging.Logger:
    log_dir = os.path.dirname(LOG_FILE)
    os.makedirs(log_dir, mode=0o750, exist_ok=True)
    fmt = _UtcOffsetLogFormatter(
        '%(asctime)s [%(levelname)s] (%(threadName)s) %(message)s',
    )
    handler = logging.handlers.WatchedFileHandler(LOG_FILE, encoding='utf-8')
    handler.setFormatter(fmt)
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(handler)
   
    # Также дублируем в stdout для удобства отладки через journalctl
    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setFormatter(fmt)
    root_logger.addHandler(stdout_handler)
    return logging.getLogger('mail-proxy')

# Import-safe: handlers are attached only from main() at daemon startup.
logger = logging.getLogger('mail-proxy')

def validate_oauth_endpoint(url: str, field_name: str = 'endpoint') -> None:
    """Проверка OAuth endpoint на SSRF: только публичные HTTPS-URL."""
    parsed = urlparse(url)
    if parsed.scheme != 'https':
        raise ValueError(f"{field_name} must use HTTPS")
    host = (parsed.hostname or '').lower()
    if not host:
        raise ValueError(f"{field_name} has no hostname")
    blocked_hosts = {
        'localhost',
        'metadata.google.internal',
        'metadata.google',
        '169.254.169.254',
    }
    if host in blocked_hosts or 'metadata' in host:
        raise ValueError(f"blocked hostname in {field_name}: {host}")
    try:
        for family, _, _, _, sockaddr in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(sockaddr[0])
            if (
                ip.is_loopback
                or ip.is_private
                or ip.is_link_local
                or ip.is_reserved
                or str(ip) == '169.254.169.254'
            ):
                raise ValueError(
                    f"blocked IP for {field_name} ({host} -> {ip})"
                )
    except socket.gaierror as exc:
        raise ValueError(f"cannot resolve hostname for {field_name}: {host}") from exc

class Cryptor:
    """Шифрование/дешифрование, совместимое с PHP-классом Cryptor."""
    IV_LENGTH = 16

    def __init__(self, key_file: str = CRYPTO_KEY_FILE):
        try:
            raw_key = Path(key_file).read_text(encoding='utf-8').strip()
            if not raw_key:
                raise ValueError("Crypto key file is empty")
            if len(raw_key) != EXPECTED_KEY_HEX_LENGTH or not all(
                c in '0123456789abcdefABCDEF' for c in raw_key
            ):
                raise ValueError(
                    f"crypto.key must be {EXPECTED_KEY_HEX_LENGTH} hex characters, "
                    f"got {len(raw_key)}"
                )
            self.key = hashlib.sha256(raw_key.encode('utf-8')).digest()
        except Exception as e:
            logger.critical(f"Failed to initialize Cryptor with file {key_file}: {e}")
            raise

    def encrypt(self, plain_text: str) -> str:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = os.urandom(GCM_NONCE_LENGTH)
        aesgcm = AESGCM(self.key)
        cipher_text = aesgcm.encrypt(nonce, plain_text.encode('utf-8'), None)
        tag = cipher_text[-GCM_TAG_LENGTH:]
        body = cipher_text[:-GCM_TAG_LENGTH]
        payload = nonce + tag + body
        return GCM_PREFIX + base64.b64encode(payload).decode('utf-8')

    def decrypt(self, encrypted_base64: str) -> str:
        if not encrypted_base64:
            return ""
        if encrypted_base64.startswith(GCM_PREFIX):
            return self._decrypt_gcm(encrypted_base64[len(GCM_PREFIX):])
        return self._decrypt_legacy_cbc(encrypted_base64)

    def _decrypt_gcm(self, payload_base64: str) -> str:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        try:
            data = base64.b64decode(payload_base64.encode('utf-8'), validate=True)
            min_len = GCM_NONCE_LENGTH + GCM_TAG_LENGTH + 1
            if len(data) < min_len:
                raise ValueError("GCM payload too short")
            nonce = data[:GCM_NONCE_LENGTH]
            tag = data[GCM_NONCE_LENGTH:GCM_NONCE_LENGTH + GCM_TAG_LENGTH]
            body = data[GCM_NONCE_LENGTH + GCM_TAG_LENGTH:]
            aesgcm = AESGCM(self.key)
            plain = aesgcm.decrypt(nonce, body + tag, None)
            return plain.decode('utf-8')
        except Exception as exc:
            logger.error("GCM decryption failed")
            raise ValueError("GCM decryption failed") from exc

    def _decrypt_legacy_cbc(self, encrypted_base64: str) -> str:
        try:
            data = base64.b64decode(encrypted_base64.encode('utf-8'), validate=True)
            if len(data) < self.IV_LENGTH:
                raise ValueError("CBC payload shorter than IV")
            encrypted = data[self.IV_LENGTH:]
            if not encrypted or len(encrypted) % 16 != 0:
                raise ValueError("CBC ciphertext length invalid")
            iv = data[:self.IV_LENGTH]
            cipher = Cipher(
                algorithms.AES(self.key), modes.CBC(iv), backend=default_backend()
            )
            decryptor = cipher.decryptor()
            decrypted_padded = decryptor.update(encrypted) + decryptor.finalize()
            padding_len = decrypted_padded[-1]
            if padding_len < 1 or padding_len > 16:
                raise ValueError("Invalid PKCS#7 padding")
            return decrypted_padded[:-padding_len].decode('utf-8')
        except Exception as exc:
            logger.error("CBC decryption failed")
            raise ValueError("CBC decryption failed") from exc

class DatabaseUnavailable(mysql.connector.Error):
    """MariaDB is unreachable. Callers must fail closed and retry later."""


class RepeatLogLimiter:
    """Rate-limit identical log keys; no sleep (callers keep their own cadence)."""

    def __init__(
        self,
        min_interval_sec: float = DB_OUTAGE_LOG_INTERVAL_SEC,
        clock=time.monotonic,
        max_keys: int = DB_LOG_LIMITER_MAX_KEYS,
    ):
        self._min_interval_sec = float(min_interval_sec)
        self._clock = clock
        self._max_keys = int(max_keys)
        self._lock = threading.Lock()
        self._state: Dict[str, tuple] = {}

    def allow(self, key: str) -> tuple:
        """Return (should_log, suppressed_count_since_last_emit)."""
        with self._lock:
            now = float(self._clock())
            last, suppressed = self._state.get(key, (0.0, 0))
            if key in self._state and (now - last) < self._min_interval_sec:
                self._state[key] = (last, suppressed + 1)
                return False, suppressed + 1
            if key not in self._state and len(self._state) >= self._max_keys:
                oldest = min(self._state, key=lambda item: self._state[item][0])
                del self._state[oldest]
            self._state[key] = (now, 0)
            return True, suppressed


_DB_LOOP_LOG = RepeatLogLimiter()
_OUTBOUND_PAIR_MISMATCH_LOG = RepeatLogLimiter(
    min_interval_sec=OUTBOUND_PAIR_MISMATCH_LOG_INTERVAL_SEC,
)
_LARGE_MESSAGE_DEFER_LOG = RepeatLogLimiter(
    min_interval_sec=LARGE_MESSAGE_DEFER_LOG_INTERVAL_SEC,
)
_IMAP_POLL_SKIP_LOG = RepeatLogLimiter(
    min_interval_sec=IMAP_POLL_SKIP_LOG_INTERVAL_SEC,
)
_IMAP_POLL_STALE_LOG = RepeatLogLimiter(
    min_interval_sec=IMAP_POLL_SKIP_LOG_INTERVAL_SEC,
)


def _log_large_message_deferred(key: str, msg: str, *args: Any) -> None:
    should, suppressed = _LARGE_MESSAGE_DEFER_LOG.allow(key)
    if not should:
        return
    extra = f' (repeated {suppressed} times)' if suppressed else ''
    logger.info(msg + extra, *args)


def log_db_loop_error(log_fn, key: str, msg: str, *args: Any) -> None:
    should, suppressed = _DB_LOOP_LOG.allow(key)
    if not should:
        return
    extra = f' (repeated {suppressed} times)' if suppressed else ''
    log_fn(msg + extra, *args)


class Database:
    """Пул соединений MariaDB с повторным созданием после обрыва (NFR-7)."""
    def __init__(self, conf_file: str = DB_CONF_FILE, clock=time.monotonic):
        self.conf_file = conf_file
        self._clock = clock
        self._config = self._load_config()
        self._pool = None
        self._pool_lock = threading.Lock()
        self._backoff_sec = DB_OUTAGE_BACKOFF_INITIAL_SEC
        self._next_attempt_mono = 0.0
        self._error_limiter = RepeatLogLimiter(
            DB_OUTAGE_LOG_INTERVAL_SEC, clock=clock
        )
        self._retired_pools: List[Any] = []
        try:
            with self._pool_lock:
                self._create_pool_locked()
        except DatabaseUnavailable:
            pass

    def _pool_kwargs(self) -> Dict[str, Any]:
        return {
            'pool_name': 'mail_proxy_pool',
            'pool_size': DB_POOL_SIZE,
            'pool_reset_session': True,
            'host': self._config['host'],
            'user': self._config['user'],
            'password': self._config['password'],
            'database': self._config['database'],
            'port': int(self._config['port']),
            'charset': 'utf8mb4',
            'collation': 'utf8mb4_unicode_ci',
            'autocommit': False,
            'connect_timeout': DB_CONNECT_TIMEOUT_SEC,
            'read_timeout': DB_READ_TIMEOUT_SEC,
            'write_timeout': DB_WRITE_TIMEOUT_SEC,
        }

    def _log_outage(self, where: str, exc: BaseException) -> None:
        key = f'{where}:{type(exc).__name__}:{exc}'
        should, suppressed = self._error_limiter.allow(key)
        if not should:
            return
        extra = f' (repeated {suppressed} times)' if suppressed else ''
        logger.error('MariaDB unavailable during %s%s: %s', where, extra, exc)

    def _create_pool_locked(self) -> None:
        if self._pool is not None:
            return
        now = float(self._clock())
        if now < self._next_attempt_mono:
            raise DatabaseUnavailable('MariaDB reconnect backoff')
        try:
            self._pool = pooling.MySQLConnectionPool(**self._pool_kwargs())
            self._backoff_sec = DB_OUTAGE_BACKOFF_INITIAL_SEC
            logger.info('MariaDB connection pool ready')
        except DatabaseUnavailable:
            raise
        except Exception as exc:
            self._pool = None
            self._next_attempt_mono = now + self._backoff_sec
            self._backoff_sec = min(
                self._backoff_sec * 2.0, DB_OUTAGE_BACKOFF_MAX_SEC
            )
            self._log_outage('pool_create', exc)
            raise DatabaseUnavailable(str(exc)) from exc

    def _pool_is_exhausted(self, exc: BaseException) -> bool:
        """True only for an immediate pool-queue miss, not a dead server.

        mysql-connector MySQLConnectionPool.get_connection uses
        Queue.get(block=False) and raises PoolError
        "Failed getting connection; pool exhausted" with no wait
        (pooling.py). That pool is still healthy: do not discard it.
        """
        if not isinstance(exc, pooling.PoolError):
            return False
        return 'pool exhausted' in str(exc).lower()

    def _reap_retired_pools_locked(self) -> None:
        """Close idle sockets on discarded pools. Checked-out conns stay open.

        Uses MySQLConnectionPool._remove_connections when the installed
        connector provides it (pooling.py). That method only disconnects
        connections still sitting in the pool queue. A connection that is
        checked out returns to the old pool object on close(); the next
        sweep closes it. Missing API is ignored.
        """
        if not self._retired_pools:
            return
        still: List[Any] = []
        for pool in self._retired_pools:
            remover = getattr(pool, '_remove_connections', None)
            if callable(remover):
                try:
                    remover()
                except Exception:
                    logger.debug('retired MariaDB pool cleanup failed', exc_info=True)
            still.append(pool)
        if len(still) > DB_RETIRED_POOL_KEEP:
            still = still[-DB_RETIRED_POOL_KEEP:]
        self._retired_pools = still

    def _discard_pool_locked(self) -> None:
        pool = self._pool
        self._pool = None
        if pool is not None:
            self._retired_pools.append(pool)
        self._reap_retired_pools_locked()

    def _checkout(self, pool: Any, where: str) -> Any:
        """Take one pooled connection.

        Pool exhaustion raises DatabaseUnavailable and leaves the pool in
        place (callers already fail closed and retry on their own cadence;
        no extra wait, so a stop_event still ends loops on the next check).
        Network errors discard this pool object and try one replacement.
        """
        try:
            return pool.get_connection()
        except Exception as exc:
            if self._pool_is_exhausted(exc):
                self._log_outage('pool_exhausted', exc)
                raise DatabaseUnavailable('MariaDB pool exhausted') from exc
            with self._pool_lock:
                if self._pool is pool:
                    self._discard_pool_locked()
                try:
                    self._create_pool_locked()
                except DatabaseUnavailable:
                    self._log_outage(where, exc)
                    raise DatabaseUnavailable(str(exc)) from exc
                replacement = self._pool
            try:
                return replacement.get_connection()
            except Exception as exc2:
                if self._pool_is_exhausted(exc2):
                    self._log_outage('pool_exhausted', exc2)
                    raise DatabaseUnavailable('MariaDB pool exhausted') from exc2
                with self._pool_lock:
                    if self._pool is replacement:
                        self._discard_pool_locked()
                self._log_outage(where, exc2)
                raise DatabaseUnavailable(str(exc2)) from exc2

    def _ping_connection(self, conn: Any) -> None:
        if hasattr(conn, 'is_connected') and not conn.is_connected():
            if hasattr(conn, 'reconnect'):
                conn.reconnect(attempts=1, delay=0)
                return
        if hasattr(conn, 'ping'):
            conn.ping(reconnect=True, attempts=1, delay=0)

    def _load_config(self) -> Dict[str, str]:
        if not os.path.exists(self.conf_file):
            raise FileNotFoundError(f"Database config file not found: {self.conf_file}")
        cfg = configparser.ConfigParser()
        cfg.read(self.conf_file)
        if 'db' not in cfg:
            raise KeyError(f"Missing [db] section in config file: {self.conf_file}")
        config = {
            'host': cfg.get('db', 'db_host'),
            'user': cfg.get('db', 'db_user'),
            'password': cfg.get('db', 'db_pass'),
            'database': cfg.get('db', 'db_name'),
            'port': cfg.get('db', 'db_port', fallback='3306'),
        }

        # Защита от запуска с незаполненным конфигом
        FORBIDDEN_VALUES = {'CHANGE_ME', '', 'your_password_here', 'changeme'}

        for key, value in config.items():
            if value.strip() in FORBIDDEN_VALUES:
                raise ValueError(
                    f"[db.conf] Параметр '{key}' содержит значение-заглушку '{value}'. "
                    f"Укажите реальные учётные данные в {self.conf_file}"
                )

        return config

    def get_connection(self):
        """Return a live pooled connection or raise DatabaseUnavailable.

        Never busy-waits: backoff is a timestamp gate. Dead connections are
        replaced; a broken pool is discarded and recreated. A pool that is
        only exhausted is not discarded and is not waited on.
        """
        with self._pool_lock:
            self._reap_retired_pools_locked()
            self._create_pool_locked()
            pool = self._pool
        conn = self._checkout(pool, 'get_connection')
        try:
            self._ping_connection(conn)
            return conn
        except DatabaseUnavailable:
            raise
        except Exception as exc:
            try:
                conn.close()
            except Exception:
                pass
            with self._pool_lock:
                if self._pool is pool:
                    self._discard_pool_locked()
                try:
                    self._create_pool_locked()
                except DatabaseUnavailable:
                    self._log_outage('ping', exc)
                    raise
                pool = self._pool
            try:
                conn = self._checkout(pool, 'ping')
                self._ping_connection(conn)
                return conn
            except DatabaseUnavailable:
                raise
            except Exception as exc2:
                try:
                    conn.close()
                except Exception:
                    pass
                with self._pool_lock:
                    if self._pool is pool:
                        self._discard_pool_locked()
                self._log_outage('ping', exc2)
                raise DatabaseUnavailable(str(exc2)) from exc2
# =============================================================================
# Описание задачи для централизованных очередей
# =============================================================================
class ImapTask:
    """Задача опроса входящей почты для одного аккаунта одного референта."""
    def __init__(self, referent_data: Dict[str, Any], account: Dict[str, Any]):
        # Данные референта — нужны для доставки на локальный SMTP
        self.referent_data = referent_data
        # Данные внешнего аккаунта — IMAP-сервер, учётные данные
        self.account = account


class ImapPollInflightRegistry:
    """Tracks accounts with an IMAP poll task queued or running (per account id)."""

    def __init__(
        self,
        stale_sec: float = IMAP_POLL_INFLIGHT_STALE_SEC,
        clock=time.monotonic,
    ):
        self._stale_sec = float(stale_sec)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: Dict[int, float] = {}

    def peek_enqueue(self, account_id: Any) -> str:
        """Return 'proceed', 'skip', or 'stale' before enqueueing a new task."""
        if account_id is None:
            return 'proceed'
        aid = int(account_id)
        with self._lock:
            started = self._entries.get(aid)
            if started is None:
                return 'proceed'
            age = float(self._clock()) - started
            if age >= self._stale_sec:
                return 'stale'
            return 'skip'

    def mark_enqueued(self, account_id: Any) -> None:
        """Record account as in-flight after a task was queued successfully."""
        if account_id is None:
            return
        aid = int(account_id)
        with self._lock:
            self._entries[aid] = float(self._clock())

    def release(self, account_id: Any) -> None:
        """Clear in-flight state when a worker finishes or discards a task."""
        if account_id is None:
            return
        aid = int(account_id)
        with self._lock:
            self._entries.pop(aid, None)


class SmtpTask:
    """Задача отправки исходящего письма через внешний SMTP."""
    def __init__(
        self,
        referent_data: Dict[str, Any],
        account: Dict[str, Any],
        recipients: List[str],
        file_path: Path,
        relationship_id: Optional[int] = None,
    ):
        self.referent_data = referent_data
        self.account = account
        self.recipients = recipients
        self.file_path = file_path
        # Directory-bound relationship (OUT-2); None = quarantined referent path.
        self.relationship_id = relationship_id
# =============================================================================
# Общая логика работы с почтой — вынесена из воркер-потока в отдельный класс
# =============================================================================
class MailHandler:
    """
    Содержит бизнес-логику обработки входящей и исходящей почты.
    Не является потоком — используется воркер-пулами как разделяемый объект.
    Методы потокобезопасны; исключение — process-local трекер P4 size-skip.
    """
    def __init__(self, db: Database, cryptor: Cryptor):
        self._db = db
        self._cryptor = cryptor
        self._imap_size_skip_tracker: Dict[tuple, int] = {}
        self._imap_size_skip_lock = threading.Lock()
        self._inbound_delete_failures: Dict[tuple, int] = {}
        self._inbound_delete_failures_lock = threading.Lock()
        # Live relationship graph lookups (RelationshipLookup).
        self._relationship_lookup = RelationshipLookup(db)
        self._passage_journal = MailPassageJournal(db)
        self._subject_templates = SubjectTemplateStore(db)

    def _log_left_in_place_inactive(
        self,
        *,
        direction: str,
        relationship_id: Optional[int] = None,
        **fields: Any,
    ) -> None:
        """One INFO line per leave-in-place decision (ACT-6 / DMN-6)."""
        parts = [f'{k}={v}' for k, v in fields.items() if v is not None]
        extra = (' ' + ' '.join(parts)) if parts else ''
        logger.info(
            '[MAIL_DISPOSAL] left in place, relationship inactive '
            'direction=%s relationship_id=%s%s',
            direction,
            relationship_id if relationship_id is not None else '(none)',
            extra,
        )

    def _log_outbound_pair_mismatch(
        self,
        *,
        relationship_id: int,
        file_path: Path,
        from_address: str,
        to_addresses: List[str],
        expected_from: str,
        expected_to: str,
    ) -> None:
        """One INFO line per file while it remains (OUT-2 / ACC-59 variant A)."""
        key = f'{int(relationship_id)}:{file_path.name}'
        should, suppressed = _OUTBOUND_PAIR_MISMATCH_LOG.allow(key)
        if not should:
            return
        extra = f' (repeated {suppressed} times)' if suppressed else ''
        logger.info(
            '[OUTBOUND_PAIR] left in place, From/To mismatch '
            'relationship_id=%s file=%s from=%s to=%s '
            'expected_from=%s expected_to=%s%s',
            relationship_id,
            file_path.name,
            from_address or '(empty)',
            ','.join(to_addresses) if to_addresses else '(empty)',
            expected_from or '(empty)',
            expected_to or '(empty)',
            extra,
        )

    def _relationship_inactive_leave_in_place(
        self,
        relationship_id: Optional[int],
        *,
        direction: str,
        **fields: Any,
    ) -> bool:
        """
        Re-read working state with the same predicate as poll/watch.
        True → caller must leave the message untouched (no journal, delete, send).
        """
        if relationship_id is None:
            return False
        try:
            working = self._relationship_lookup.relationship_is_working(
                int(relationship_id)
            )
        except Exception as exc:
            logger.error(
                '[MAIL_DISPOSAL] relationship working-state re-check failed '
                'direction=%s relationship_id=%s error=%s — leave in place',
                direction,
                relationship_id,
                exc,
            )
            return True
        if working:
            return False
        self._log_left_in_place_inactive(
            direction=direction,
            relationship_id=relationship_id,
            **fields,
        )
        return True

    def _plain_auth_login(self, acc: Dict[str, Any]) -> str:
        """Возвращает логин для plain-аутентификации (username или email)."""
        username = acc.get('username')
        if username is None or username == '':
            return acc['email']
        return str(username)

    @staticmethod
    def _imap_login_username_for_wire(username: str) -> str:
        """IMAP quoted string for LOGIN user (imaplib quotes password only)."""
        return '"' + username.replace('\\', '\\\\').replace('"', '\\"') + '"'

    @staticmethod
    def _imap_login_username_forbidden(username: str) -> bool:
        return '\r' in username or '\n' in username or '\x00' in username

    def _plain_auth_password(self, acc: Dict[str, Any]) -> str:
        """Расшифровывает password_enc из схемы external_accounts."""
        password_enc = acc.get('password_enc')
        if not password_enc:
            raise ValueError(f"password_enc is empty for account {acc.get('email', '?')}")
        return self._cryptor.decrypt(password_enc)

    def _validate_account_settings(
        self, acc: Dict[str, Any], encryption_field: str, protocol_label: str
    ) -> bool:
        """
        FIX P7: whitelist-проверка auth_type и encryption_field (imap_encryption
        или smtp_encryption) перед использованием значений из БД. При недопустимом
        или отсутствующем значении пишет ошибку в лог и возвращает False —
        вызывающий код обязан безопасно прервать обработку текущего аккаунта
        (return / продолжить со следующим аккаунтом), без подстановки умолчаний.
        """
        auth_type = acc.get('auth_type')
        if auth_type not in VALID_AUTH_TYPES:
            logger.error(
                f"Invalid auth_type ({auth_type!r}) for {protocol_label} "
                f"account {acc.get('email', '?')}; expected one of {VALID_AUTH_TYPES}"
            )
            return False
        encryption_value = acc.get(encryption_field)
        if encryption_value not in VALID_ENCRYPTION_MODES:
            logger.error(
                f"Invalid {encryption_field} ({encryption_value!r}) for {protocol_label} "
                f"account {acc.get('email', '?')}; expected one of {VALID_ENCRYPTION_MODES}"
            )
            return False
        return True
    # -------------------------------------------------------------------------
    # Получение OAuth2-токена (перенесено из ReferentWorkerThread без изменений)
    # -------------------------------------------------------------------------
    def get_oauth2_token(self, account_id: int) -> Optional[str]:
        """Возвращает действующий access token, при необходимости обновляет его."""
        conn = None
        cursor = None
        try:
            conn = self._db.get_connection()
            cursor = conn.cursor(dictionary=True)
            query = """
                SELECT access_token_enc, refresh_token_enc, expires_at
                FROM oauth_tokens
                WHERE account_id = %s
            """
            cursor.execute(query, (account_id,))
            token_data = cursor.fetchone()
            if not token_data:
                return None
            # Проверяем срок действия токена с защитным интервалом
            if token_data['expires_at'] and (
                datetime.now() + timedelta(seconds=TOKEN_REFRESH_MARGIN)
            ) < token_data['expires_at']:
                return self._cryptor.decrypt(token_data['access_token_enc'])
            # Токен истёк — пробуем обновить через refresh token
            if token_data['refresh_token_enc']:
                logger.info(
                    f"OAuth2 Access Token expired for account ID {account_id}, refreshing..."
                )
                return self._refresh_oauth2_token(account_id, token_data['refresh_token_enc'])
        except Exception as e:
            logger.error(f"Failed to fetch or refresh OAuth2 token: {e}")
        finally:
            if cursor: cursor.close()
            if conn: conn.close()
        return None
    def _refresh_oauth2_token(self, account_id: int, refresh_token_enc: str) -> Optional[str]:
        """Обновляет access token через refresh token и сохраняет результат в БД."""
        import requests
        conn = None
        cursor = None
        try:
            decrypted_refresh = self._cryptor.decrypt(refresh_token_enc)
            conn = self._db.get_connection()
            cursor = conn.cursor(dictionary=True)
            # Загружаем параметры провайдера для запроса обновления токена
            query = """
                SELECT ea.client_id, ea.client_secret_enc, op.token_endpoint
                FROM external_accounts ea
                JOIN oauth_providers op ON ea.provider = op.code
                WHERE ea.id = %s
            """
            cursor.execute(query, (account_id,))
            cfg = cursor.fetchone()
            if not cfg:
                return None
            decrypted_secret = self._cryptor.decrypt(cfg['client_secret_enc'])
            payload = {
                'client_id': cfg['client_id'],
                'client_secret': decrypted_secret,
                'refresh_token': decrypted_refresh,
                'grant_type': 'refresh_token'
            }
            validate_oauth_endpoint(cfg['token_endpoint'], 'token_endpoint')
            res = requests.post(cfg['token_endpoint'], data=payload, timeout=30)
            if res.status_code != 200:
                logger.error(
                    f"Token refresh HTTP error {res.status_code} for account ID {account_id}"
                )
                return None
            data = res.json()
            new_access_token = data.get('access_token')
            expires_in = data.get('expires_in', 3600)
            if not new_access_token:
                return None
            new_access_enc = self._cryptor.encrypt(new_access_token)
            new_expires_at = datetime.now() + timedelta(seconds=expires_in)
            # Обновляем токен в базе данных
            update_query = """
                UPDATE oauth_tokens
                SET access_token_enc = %s, expires_at = %s, updated_at = NOW()
                WHERE account_id = %s
            """
            cursor.execute(update_query, (new_access_enc, new_expires_at, account_id))
            conn.commit()
            logger.info(f"OAuth2 token successfully refreshed for account ID {account_id}")
            return new_access_token
        except Exception as e:
            logger.error(f"Error refreshing OAuth2 token: {e}")
        finally:
            if cursor: cursor.close()
            if conn: conn.close()
        return None

    def _decode_imap_fetch_meta(self, data: Any) -> str:
        """Извлекает метаданные из ответа imaplib.fetch()."""
        if not data or not data[0]:
            return ''
        part = data[0]
        if isinstance(part, bytes):
            return part.decode('ascii', errors='replace')
        if isinstance(part, tuple) and part[0]:
            meta = part[0]
            if isinstance(meta, bytes):
                return meta.decode('ascii', errors='replace')
            return str(meta)
        return str(part)

    def _parse_uid_and_rfc822_size(self, meta: str) -> tuple[Optional[str], Optional[int]]:
        uid_match = re.search(r'UID\s+(\d+)', meta, re.IGNORECASE)
        size_match = re.search(r'RFC822\.SIZE\s+(\d+)', meta, re.IGNORECASE)
        uid = uid_match.group(1) if uid_match else None
        size = int(size_match.group(1)) if size_match else None
        return uid, size

    def _parse_bodystructure_size(self, text: str) -> Optional[int]:
        """
        Defensive BODYSTRUCTURE size for single-part messages only.
        Example: BODYSTRUCTURE (("TEXT" "PLAIN" ("CHARSET" "US-ASCII") NIL NIL "7BIT" 1152 23))
        Octet count 1152 precedes line count 23 — unambiguous for non-multipart.
        Multipart structures have no reliable total size here → unknown.
        """
        if 'multipart' in text.lower():
            return None
        match = re.search(
            r'"(?:7BIT|8BIT|BINARY|BASE64|QUOTED-PRINTABLE)"\s+(\d+)\s+\d+\)',
            text,
            re.IGNORECASE,
        )
        return int(match.group(1)) if match else None

    def _imap_size_skip_key(
        self, account_id: int, uid: Optional[str], seq: str
    ) -> tuple:
        if uid:
            return (account_id, f'uid:{uid}')
        return (account_id, f'seq:{seq}')

    def _prune_imap_size_skip_tracker(self) -> None:
        if len(self._imap_size_skip_tracker) <= MAX_SIZE_SKIP_TRACKER_ENTRIES:
            return
        excess = len(self._imap_size_skip_tracker) - MAX_SIZE_SKIP_TRACKER_ENTRIES
        for key in list(self._imap_size_skip_tracker.keys())[:excess]:
            del self._imap_size_skip_tracker[key]

    def _clear_imap_size_skip_entry(
        self, account_id: int, uid: Optional[str], seq: str
    ) -> None:
        key = self._imap_size_skip_key(account_id, uid, seq)
        with self._imap_size_skip_lock:
            self._imap_size_skip_tracker.pop(key, None)

    def _connection_has_uidplus(self, mail: imaplib.IMAP4) -> bool:
        """Read CAPABILITY once per connection object and cache the result."""
        cached = getattr(mail, '_mail_proxy_uidplus', None)
        if cached is not None:
            return bool(cached)
        status, data = mail.capability()
        if status != 'OK':
            raise RuntimeError(f'CAPABILITY status={status!r}')
        parts = []
        for part in data or []:
            if isinstance(part, bytes):
                parts.append(part)
            elif part:
                parts.append(str(part).encode('ascii', errors='replace'))
        blob = b' '.join(parts).upper()
        has = b'UIDPLUS' in blob
        setattr(mail, '_mail_proxy_uidplus', has)
        return has

    def _uid_store(
        self, mail: imaplib.IMAP4, uid: str, item: str, flags: str
    ) -> bool:
        status, _ = mail.uid('STORE', uid, item, flags)
        return status == 'OK'

    def _expunge_uid(self, mail: imaplib.IMAP4, uid: str) -> bool:
        """
        Remove one UID. UID EXPUNGE when the server advertises UIDPLUS.
        Without UIDPLUS, plain EXPUNGE only if this UID is the sole \\Deleted
        message (a foreign \\Deleted message must not be removed).
        """
        if self._connection_has_uidplus(mail):
            status, _ = mail.uid('EXPUNGE', uid)
            return status == 'OK'
        status, data = mail.uid('SEARCH', None, 'DELETED')
        if status != 'OK':
            logger.error(
                '[MAIL_DISPOSAL] UID SEARCH DELETED failed uid=%s status=%r',
                uid,
                status,
            )
            return False
        raw = b''
        if data and data[0]:
            raw = data[0] if isinstance(data[0], bytes) else str(data[0]).encode()
        deleted = [part.decode('ascii', errors='replace') for part in raw.split()]
        if deleted != [str(uid)]:
            logger.error(
                '[MAIL_DISPOSAL] refusing plain EXPUNGE: Deleted set is %s, '
                'expected only uid=%s',
                deleted,
                uid,
            )
            return False
        status, _ = mail.expunge()
        return status == 'OK'

    def _mark_imap_message_seen(
        self, mail: imaplib.IMAP4, uid: Optional[str], num: bytes
    ) -> bool:
        if uid:
            try:
                return self._uid_store(mail, uid, '+FLAGS', '\\Seen')
            except Exception as e:
                logger.error(f"Failed UID STORE Seen for uid={uid}: {e}")
                return False
        try:
            status, _ = mail.store(num, '+FLAGS', '\\Seen')
            return status == 'OK'
        except Exception as e:
            logger.error(f"Failed STORE Seen for seq={num!r}: {e}")
            return False

    def _note_inbound_delete_failure(self, account_id: int, uid: str) -> int:
        key = (int(account_id), str(uid))
        with self._inbound_delete_failures_lock:
            count = self._inbound_delete_failures.get(key, 0) + 1
            self._inbound_delete_failures[key] = count
            if len(self._inbound_delete_failures) > MAX_INBOUND_DELETE_FAILURE_ENTRIES:
                excess = (
                    len(self._inbound_delete_failures)
                    - MAX_INBOUND_DELETE_FAILURE_ENTRIES
                )
                for old in list(self._inbound_delete_failures.keys())[:excess]:
                    del self._inbound_delete_failures[old]
            return count

    def _clear_inbound_delete_failure(self, account_id: int, uid: str) -> None:
        key = (int(account_id), str(uid))
        with self._inbound_delete_failures_lock:
            self._inbound_delete_failures.pop(key, None)

    def _rollback_inbound_delete_flags(
        self, mail: imaplib.IMAP4, uid: str
    ) -> None:
        """Best-effort: message becomes UNSEEN so the next cycle retries it."""
        for flags in ('(\\Deleted)', '\\Seen'):
            try:
                self._uid_store(mail, uid, '-FLAGS', flags)
            except Exception as exc:
                logger.error(
                    '[INB-3] rollback UID STORE -FLAGS %s failed uid=%s: %s',
                    flags,
                    uid,
                    exc,
                )

    def _delete_delivered_source(
        self,
        mail: imaplib.IMAP4,
        *,
        account_id: int,
        uid: Optional[str],
        source_message_id: Optional[str] = None,
    ) -> bool:
        """
        INB-3 after journal rows exist: \\Seen → \\Deleted → EXPUNGE by UID.
        Any failure logs ERROR and rolls flags back to UNSEEN, except after
        INBOUND_DELETE_FAILURE_MAX consecutive failures for this message:
        then the message stays \\Seen.
        """
        if not uid:
            logger.error(
                '[INB-3] no UID for delivered message account_id=%s '
                'source_message_id=%s — not deleting, leaving UNSEEN',
                account_id,
                source_message_id or '(none)',
            )
            return False
        try:
            if not self._uid_store(mail, uid, '+FLAGS', '\\Seen'):
                raise RuntimeError('UID STORE Seen failed')
            if not self._uid_store(mail, uid, '+FLAGS', '(\\Deleted)'):
                raise RuntimeError('UID STORE Deleted failed')
            if not self._expunge_uid(mail, uid):
                raise RuntimeError('EXPUNGE failed')
        except Exception as exc:
            count = self._note_inbound_delete_failure(account_id, uid)
            logger.error(
                '[INB-3] delete failed account_id=%s uid=%s '
                'attempt=%s/%s source_message_id=%s error=%s',
                account_id,
                uid,
                count,
                INBOUND_DELETE_FAILURE_MAX,
                source_message_id or '(none)',
                exc,
            )
            if count >= INBOUND_DELETE_FAILURE_MAX:
                logger.error(
                    '[INB-3] delivered but cannot be deleted, manual cleanup '
                    'needed account_id=%s uid=%s',
                    account_id,
                    uid,
                )
                return False
            self._rollback_inbound_delete_flags(mail, uid)
            return False
        self._clear_inbound_delete_failure(account_id, uid)
        logger.info(
            '[INB-3] deleted source mail account_id=%s uid=%s',
            account_id,
            uid,
        )
        return True

    def _dispose_imap_message(
        self,
        mail: imaplib.IMAP4,
        uid: Optional[str],
        num: bytes,
        *,
        account_email: Optional[str] = None,
        source_message_id: Optional[str] = None,
    ) -> bool:
        """
        INB-4 / INB-10: Seen → Deleted → EXPUNGE by UID.

        Journal INSERTs must already have succeeded before this is called.
        Seen STORE failure → WARNING, still proceed to delete.
        Delete/EXPUNGE failure → ERROR. No flag rollback (message stays
        \\Seen when Seen succeeded and is not re-polled).
        """
        if not uid:
            logger.error(
                '[MAIL_DISPOSAL] no UID — not deleting account=%s seq=%r '
                'source_message_id=%s',
                account_email or '(unknown)',
                num,
                source_message_id or '(none)',
            )
            return False
        if not self._mark_imap_message_seen(mail, uid, num):
            logger.warning(
                '[MAIL_DISPOSAL] IMAP STORE Seen failed before delete '
                'account=%s uid=%s source_message_id=%s — proceeding to delete',
                account_email or '(unknown)',
                uid,
                source_message_id or '(none)',
            )
        try:
            if not self._uid_store(mail, uid, '+FLAGS', '(\\Deleted)'):
                logger.error(
                    '[MAIL_DISPOSAL] IMAP UID STORE Deleted failed '
                    'account=%s uid=%s source_message_id=%s',
                    account_email or '(unknown)',
                    uid,
                    source_message_id or '(none)',
                )
                return False
            if not self._expunge_uid(mail, uid):
                logger.error(
                    '[MAIL_DISPOSAL] IMAP EXPUNGE failed account=%s uid=%s '
                    'source_message_id=%s',
                    account_email or '(unknown)',
                    uid,
                    source_message_id or '(none)',
                )
                return False
            return True
        except Exception as e:
            logger.error(
                '[MAIL_DISPOSAL] IMAP dispose exception account=%s uid=%s '
                'err=%s source_message_id=%s',
                account_email or '(unknown)',
                uid,
                e,
                source_message_id or '(none)',
            )
            return False

    def _probe_imap_message_size(
        self, mail: imaplib.IMAP4, uid: str
    ) -> tuple[Optional[str], Optional[int], Optional[str]]:
        """
        Returns (uid, size_bytes, probe_error).
        size_bytes is None when unknown (fail-closed). probe_error set on exception.
        """
        parsed_uid: Optional[str] = None
        try:
            status, data = mail.uid('FETCH', uid, '(RFC822.SIZE)')
            if status == 'OK':
                meta = self._decode_imap_fetch_meta(data)
                parsed_uid, size = self._parse_uid_and_rfc822_size(meta)
                uid = parsed_uid or uid
                if size is not None:
                    return uid, size, None

            status, data = mail.uid('FETCH', uid, '(BODYSTRUCTURE)')
            if status != 'OK':
                return uid or parsed_uid, None, f'BODYSTRUCTURE fetch status={status!r}'
            bodystruct_meta = self._decode_imap_fetch_meta(data)
            bodystruct_text = bodystruct_meta
            if (
                data
                and data[0]
                and isinstance(data[0], tuple)
                and len(data[0]) > 1
                and data[0][1]
            ):
                payload = data[0][1]
                if isinstance(payload, bytes):
                    bodystruct_text = payload.decode('ascii', errors='replace')
                else:
                    bodystruct_text = str(payload)
            size = self._parse_bodystructure_size(bodystruct_text)
            return uid, size, None
        except Exception as e:
            return uid or parsed_uid, None, str(e)

    def _handle_imap_size_skip(
        self,
        mail: imaplib.IMAP4,
        acc: Dict[str, Any],
        num: bytes,
        uid: Optional[str],
        size: Optional[int],
        limit: int,
        probe_error: Optional[str] = None,
    ) -> None:
        account_id = int(acc['id'])
        account_email = acc['email']
        seq = num.decode() if isinstance(num, bytes) else str(num)
        key = self._imap_size_skip_key(account_id, uid, seq)

        with self._imap_size_skip_lock:
            count = self._imap_size_skip_tracker.get(key, 0) + 1
            self._imap_size_skip_tracker[key] = count
            self._prune_imap_size_skip_tracker()

        if probe_error:
            logger.warning(
                f"IMAP size probe failed (fail-closed skip): "
                f"account={account_email} uid={uid or 'n/a'} error={probe_error}"
            )
        elif size is None:
            logger.warning(
                f"IMAP size probe failed (fail-closed skip): "
                f"account={account_email} uid={uid or 'n/a'} error=size unknown"
            )
        else:
            logger.warning(
                f"IMAP size skip: account={account_email} uid={uid or seq} "
                f"size={size} limit={limit} skip={count}/{MAX_SIZE_SKIP_RETRIES}"
            )

        if count >= MAX_SIZE_SKIP_RETRIES:
            logger.warning(
                f"IMAP size skip limit reached; marking Seen: "
                f"account={account_email} uid={uid or seq} "
                f"size={size if size is not None else 'unknown'} "
                f"limit={limit} retries={count}"
            )
            if self._mark_imap_message_seen(mail, uid, num):
                with self._imap_size_skip_lock:
                    self._imap_size_skip_tracker.pop(key, None)

    # -------------------------------------------------------------------------
    # Входящая почта: опрос внешнего IMAP и доставка на локальный SMTP
    # -------------------------------------------------------------------------
    def poll_external_imap(self, task: ImapTask) -> None:
        """Опрашивает IMAP-ящик аккаунта и доставляет новые письма на локальный SMTP."""
        acc = task.account
        referent_data = task.referent_data
        logger.info(f"Polling external IMAP account: {acc['email']}")
        try:
            if not self._validate_account_settings(acc, 'imap_encryption', 'IMAP'):
                return
            plain_login: Optional[str] = None
            if acc.get('auth_type') != 'oauth2':
                plain_login = self._plain_auth_login(acc)
                if self._imap_login_username_forbidden(plain_login):
                    logger.error(
                        'IMAP LOGIN skipped for account %s: username contains '
                        'forbidden control characters',
                        acc['email'],
                    )
                    return
            imap_encryption = acc.get('imap_encryption')
            if imap_encryption == 'ssl':
                mail = imaplib.IMAP4_SSL(
                    acc['imap_host'],
                    int(acc['imap_port']),
                    timeout=IMAP_TIMEOUT,
                    ssl_context=ssl.create_default_context(),
                )
            elif imap_encryption == 'tls':
                mail = imaplib.IMAP4(
                    acc['imap_host'], int(acc['imap_port']), timeout=IMAP_TIMEOUT
                )
                tls_context = ssl.create_default_context()
                mail.starttls(ssl_context=tls_context)
            elif imap_encryption == 'none':
                mail = imaplib.IMAP4(
                    acc['imap_host'], int(acc['imap_port']), timeout=IMAP_TIMEOUT
                )
            else:
                logger.error(
                    f"Unknown or missing imap_encryption "
                    f"({imap_encryption!r}) for account {acc['email']}"
                )
                return
            # Аутентификация: OAuth2 или plain
            if acc['auth_type'] == 'oauth2':
                token = self.get_oauth2_token(acc['id'])
                if not token:
                    logger.error(
                        f"Cannot obtain OAuth2 token for IMAP account {acc['email']}"
                    )
                    return
                mail.authenticate(
                    'XOAUTH2',
                    lambda x: (
                        f"user={acc['email']}\x01auth=Bearer {token}\x01\x01"
                    ).encode('utf-8')
                )
            else:
                assert plain_login is not None
                plain_password = self._plain_auth_password(acc)
                mail.login(
                    self._imap_login_username_for_wire(plain_login),
                    plain_password,
                )
            mail.select('INBOX')
            # UID SEARCH so later EXPUNGE cannot renumber the rest of this poll.
            status, response = mail.uid('SEARCH', None, 'UNSEEN')
            if status != 'OK':
                mail.logout()
                return
            raw_ids = b''
            if response and response[0]:
                raw_ids = (
                    response[0]
                    if isinstance(response[0], bytes)
                    else str(response[0]).encode()
                )
            msg_uids = raw_ids.split()
            logger.info(
                f"Found {len(msg_uids)} unread messages for {acc['email']}"
            )
            account_id = int(acc['id'])
            for uid_item in msg_uids:
                uid = (
                    uid_item.decode('ascii', errors='replace')
                    if isinstance(uid_item, bytes)
                    else str(uid_item)
                )
                if not uid:
                    logger.error(
                        '[INB-3] empty UID from UID SEARCH account_id=%s '
                        '— skipping message',
                        account_id,
                    )
                    continue
                seq = uid
                num = uid.encode('ascii', errors='replace')
                uid, msg_size, probe_error = self._probe_imap_message_size(
                    mail, uid
                )

                if probe_error is not None:
                    self._handle_imap_size_skip(
                        mail, acc, num, uid, None,
                        MAX_INBOUND_MESSAGE_BYTES, probe_error=probe_error,
                    )
                    continue

                if msg_size is None:
                    self._handle_imap_size_skip(
                        mail, acc, num, uid, None, MAX_INBOUND_MESSAGE_BYTES,
                    )
                    continue

                if msg_size > MAX_INBOUND_MESSAGE_BYTES:
                    self._handle_imap_size_skip(
                        mail, acc, num, uid, msg_size, MAX_INBOUND_MESSAGE_BYTES,
                    )
                    continue

                large_held = False
                if LARGE_MESSAGE_GATE.is_large(msg_size):
                    if not LARGE_MESSAGE_GATE.try_acquire():
                        _log_large_message_deferred(
                            f'large_inbound:{account_id}:{uid}',
                            (
                                '[LARGE_MESSAGE_GATE] inbound deferred (gate full): '
                                'account=%s uid=%s size=%s threshold=%s'
                            ),
                            acc.get('email'),
                            uid,
                            msg_size,
                            LARGE_MESSAGE_GATE.threshold_bytes,
                        )
                        continue
                    large_held = True
                try:
                    # BODY.PEEK[] — full message without setting \Seen (RFC 3501).
                    # FETCH (RFC822) / BODY[] marks \Seen as a side effect, which
                    # defeated mark_imap_seen=False fail-closed retry (PROMPT-77.2).
                    # imaplib response shape matches RFC822: data[0] is
                    # (header_bytes, literal_bytes); server replies as BODY[]
                    # (PEEK omitted from the untagged response). data[0][1] is safe.
                    if not uid:
                        logger.error(
                            '[INB-3] UID missing after size probe account_id=%s '
                            '— not fetching or deleting',
                            account_id,
                        )
                        continue
                    status, data = mail.uid('FETCH', uid, '(BODY.PEEK[])')
                    if status != 'OK' or not data or not data[0]:
                        continue

                    # Ограничение стандартного imaplib:
                    # метод fetch() возвращает тело письма целиком в памяти процесса.
                    # Потоковое получение письма напрямую в файл штатными
                    # средствами imaplib не поддерживается — это нижний предел
                    # без замены протокольного слоя imaplib (вне рамок патча).
                    raw_email = data[0][1]
                    # Освобождаем ссылку на весь IMAP-ответ как можно раньше:
                    # data может содержать дополнительные элементы (FLAGS и т.п.),
                    # удерживающие в памяти связанные буферы дольше необходимого.
                    data = None

                    temp_path = None
                    try:
                        fd, temp_name = tempfile.mkstemp(
                            dir=TEMP_DIR, prefix='in_'
                        )
                        os.close(fd)
                        temp_path = Path(temp_name)

                        # Запись через memoryview чанками вместо одного write()
                        # на полный буфер: не снижает пик при fetch() (это уже
                        # внутри imaplib), но уменьшает время удержания второй
                        # полной копии письма в процессе и избегает лишнего
                        # промежуточного объекта при системном вызове write().
                        view = memoryview(raw_email)
                        raw_email = None
                        with open(temp_path, 'wb') as tmp_f:
                            chunk_size = 1024 * 1024
                            for offset in range(0, len(view), chunk_size):
                                tmp_f.write(view[offset:offset + chunk_size])
                        view.release()
                        del view

                        result = self._deliver_to_local_smtp(
                            temp_path, referent_data, acc
                        )
                        if result.dispose_imap:
                            # Last-line re-check before IMAP delete (DMN-6).
                            if result.plan.skip_reason == SKIP_RELATIONSHIP_INACTIVE:
                                self._log_left_in_place_inactive(
                                    direction='inbound',
                                    relationship_id=result.plan.relationship_id,
                                    account=str(acc.get('email') or ''),
                                    uid=uid or seq,
                                )
                            elif self._relationship_inactive_leave_in_place(
                                result.plan.relationship_id,
                                direction='inbound',
                                account=str(acc.get('email') or ''),
                                uid=uid or seq,
                            ):
                                pass
                            elif result.reprocess_on_delete_failure:
                                if self._delete_delivered_source(
                                    mail,
                                    account_id=account_id,
                                    uid=uid,
                                    source_message_id=result.source_message_id,
                                ):
                                    self._clear_imap_size_skip_entry(
                                        account_id, uid, seq
                                    )
                            elif self._dispose_imap_message(
                                mail,
                                uid,
                                num,
                                account_email=str(acc.get('email') or ''),
                                source_message_id=result.source_message_id,
                            ):
                                self._clear_imap_size_skip_entry(account_id, uid, seq)
                        elif result.mark_imap_seen:
                            account_email = str(acc.get('email') or '')
                            if not uid:
                                logger.error(
                                    '[INB-3] no UID for partial delivery '
                                    'account=%s account_id=%s '
                                    'source_message_id=%s — not marking Seen',
                                    account_email,
                                    account_id,
                                    result.source_message_id or '(none)',
                                )
                            elif not self._uid_store(
                                mail, uid, '+FLAGS', '\\Seen'
                            ):
                                logger.error(
                                    '[INB-3] UID STORE Seen failed account=%s '
                                    'account_id=%s uid=%s '
                                    'source_message_id=%s — message left '
                                    'UNSEEN',
                                    account_email,
                                    account_id,
                                    uid,
                                    result.source_message_id or '(none)',
                                )
                            else:
                                self._clear_imap_size_skip_entry(
                                    account_id, uid, seq
                                )
                    finally:
                        if temp_path is not None and temp_path.exists():
                            try:
                                temp_path.unlink()
                            except OSError as unlink_err:
                                logger.warning(
                                    f"Failed to remove temp file {temp_path}: "
                                    f"{unlink_err}"
                                )
                finally:
                    if large_held:
                        LARGE_MESSAGE_GATE.release()
            # RFC 3501 CLOSE silently expunges every \Deleted message in the
            # selected mailbox, including messages this daemon did not flag.
            # _expunge_uid already removes only the processed UID (UID EXPUNGE
            # with UIDPLUS; plain EXPUNGE without UIDPLUS only when that UID
            # is the sole \Deleted message). LOGOUT ends the session without
            # CLOSE, so a foreign \Deleted message stays in the mailbox.
            mail.logout()
        except Exception as e:
            logger.error(f"IMAP session exception for {acc['email']}: {e}")
    def _deliver_to_local_smtp(
        self,
        mail_file: Path,
        referent_data: Dict[str, Any],
        account: Optional[Dict[str, Any]] = None,
    ) -> InboundProcessResult:
        """Потоковая доставка письма из временного файла на локальный SMTP Postfix."""
        smtp = None
        plan = None
        source_message_id = None
        try:
            with open(mail_file, 'rb') as header_f:
                msg = email.message_from_binary_file(header_f)
            from_addr = extract_message_from_address(msg)
            account_id = int(account['id']) if account is not None else 0
            account_email = str(account.get('email') or '') if account else ''
            try:
                source_message_id = str(msg.get('Message-ID') or '') or None
            except Exception:
                source_message_id = None
            received_at = utc_now_naive()

            plan = plan_inbound_delivery(
                classify_inbound=self._relationship_lookup.classify_inbound,
                account_id=account_id,
                account_email=account_email,
                from_address=from_addr,
            )

            if plan.lookup_error:
                logger.error(
                    '[RELATIONSHIP_LIVE] lookup/validation error '
                    'account=%s sender=%s error=%s — fail closed',
                    account_email,
                    from_addr or '(empty)',
                    plan.lookup_error,
                )
                return finalize_inbound_process_result(
                    plan, False, source_message_id=source_message_id
                )

            if plan.skip_reason == SKIP_RELATIONSHIP_INACTIVE:
                self._log_left_in_place_inactive(
                    direction='inbound',
                    relationship_id=plan.relationship_id,
                    account=account_email,
                    sender=from_addr or '(empty)',
                )
                return finalize_inbound_process_result(
                    plan, False, source_message_id=source_message_id
                )

            if plan.skip_reason == SKIP_NO_RELATIONSHIP:
                reason = disposal_reason_for_skip(plan.skip_reason)
                assert reason is not None
                logger.info(
                    '[MAIL_DISPOSAL] inbound dispose reason=%s account=%s sender=%s',
                    reason,
                    account_email,
                    from_addr or '(empty)',
                )
                try:
                    journal_disposed(
                        self._passage_journal,
                        direction=DIRECTION_INBOUND,
                        disposal_reason=reason,
                        referent_name=plan.referent_name
                        or referent_data.get('username'),
                        client_name=plan.client_name or from_addr or None,
                        local_mailbox=plan.local_mailbox,
                        external_mailbox=plan.external_mailbox or from_addr or None,
                        received_at=received_at,
                        source_message_id=source_message_id,
                    )
                except Exception as exc:
                    logger.error(
                        '[MAIL_DISPOSAL] journal write failed — not disposing: %s',
                        exc,
                    )
                    return finalize_inbound_process_result(
                        plan, False, source_message_id=source_message_id
                    )
                return finalize_inbound_process_result(
                    plan,
                    False,
                    dispose_imap=True,
                    source_message_id=source_message_id,
                )

            if not plan.local_rcpts:
                logger.error(
                    '[INBOUND_ROUTING] empty local_rcpts mode=%s account=%s',
                    plan.mode.value,
                    account_email,
                )
                return finalize_inbound_process_result(
                    plan, False, source_message_id=source_message_id
                )

            raw_bytes = mail_file.read_bytes()
            # PROMPT-79.2d: single decision point (limit → subject → extension filter)
            inbound_class = classify_inbound_attachments(raw_bytes)
            if inbound_class.is_error:
                logger.error(
                    '[ATTACHMENT_POLICY] inbound inspection error — fail closed: %s',
                    inbound_class.error,
                )
                return finalize_inbound_process_result(
                    plan,
                    False,
                    smtp_error=inbound_class.error or 'attachment_policy_error',
                    source_message_id=source_message_id,
                )
            if inbound_class.is_invalid:
                if self._relationship_inactive_leave_in_place(
                    plan.relationship_id,
                    direction='inbound',
                    account=account_email,
                    sender=from_addr or '(empty)',
                ):
                    return finalize_inbound_process_result(
                        plan, False, source_message_id=source_message_id
                    )
                reason = inbound_class.reason or 'zero_attachments'
                if reason == 'signed_or_encrypted':
                    try:
                        journal_skipped(
                            self._passage_journal,
                            direction=DIRECTION_INBOUND,
                            disposal_reason=reason,
                            referent_name=plan.referent_name
                            or referent_data.get('username'),
                            client_name=plan.client_name,
                            local_mailbox=plan.local_mailbox
                            or plan.local_target_email,
                            external_mailbox=plan.external_mailbox
                            or from_addr
                            or None,
                            received_at=received_at,
                            source_message_id=source_message_id,
                            detail=inbound_class.detail,
                        )
                    except Exception as exc:
                        logger.error(
                            '[MAIL_DISPOSAL] journal write failed — not marking Seen: %s',
                            exc,
                        )
                        return finalize_inbound_process_result(
                            plan, False, source_message_id=source_message_id
                        )
                    return finalize_inbound_process_result(
                        plan,
                        False,
                        source_message_id=source_message_id,
                        leave_seen_undelivered=True,
                    )
                if reason == 'zero_attachments':
                    passthrough_outcome = (
                        self._deliver_inbound_subject_template_passthrough(
                            smtp=None,
                            raw_bytes=raw_bytes,
                            mail_file=mail_file,
                            plan=plan,
                            account_id=account_id,
                            from_addr=from_addr,
                            referent_data=referent_data,
                            received_at=received_at,
                            source_message_id=source_message_id,
                        )
                    )
                    if passthrough_outcome in (
                        PASSTHROUGH_TEMPLATE_DB_ERROR,
                        PASSTHROUGH_RETRY,
                    ):
                        return finalize_inbound_process_result(
                            plan, False, source_message_id=source_message_id
                        )
                    if passthrough_outcome == PASSTHROUGH_DELIVERED:
                        return finalize_inbound_process_result(
                            plan,
                            True,
                            source_message_id=source_message_id,
                        )
                logger.info(
                    '[MAIL_DISPOSAL] inbound invalid attachment reason=%s account=%s '
                    'detail=%s',
                    reason,
                    account_email,
                    inbound_class.detail,
                )
                try:
                    # Skipped rows before disposed (disallowed_extension / missing_filename).
                    # too_many / subject_mismatch carry lists in disposed.detail.
                    from attachment_policy import (
                        VERDICT_SKIP,
                        inbound_invalid_writes_skipped_rows,
                        part_skip_disposal_reason,
                        part_skip_journal_detail,
                    )
                    if (
                        inbound_invalid_writes_skipped_rows(reason)
                        and inbound_class.parts
                    ):
                        for part in inbound_class.parts:
                            if part.verdict != VERDICT_SKIP:
                                continue
                            skip_reason = part_skip_disposal_reason(part)
                            detail = part_skip_journal_detail(part)
                            journal_skipped(
                                self._passage_journal,
                                direction=DIRECTION_INBOUND,
                                disposal_reason=skip_reason,
                                filename=part.filename,
                                referent_name=plan.referent_name
                                or referent_data.get('username'),
                                client_name=plan.client_name,
                                local_mailbox=plan.local_mailbox
                                or plan.local_target_email,
                                external_mailbox=plan.external_mailbox
                                or from_addr
                                or None,
                                received_at=received_at,
                                source_message_id=source_message_id,
                                detail=detail,
                            )
                    journal_disposed(
                        self._passage_journal,
                        direction=DIRECTION_INBOUND,
                        disposal_reason=reason,
                        referent_name=plan.referent_name
                        or referent_data.get('username'),
                        client_name=plan.client_name,
                        local_mailbox=plan.local_mailbox or plan.local_target_email,
                        external_mailbox=plan.external_mailbox or from_addr or None,
                        received_at=received_at,
                        source_message_id=source_message_id,
                        detail=inbound_class.detail,
                    )
                except Exception as exc:
                    logger.error(
                        '[MAIL_DISPOSAL] journal write failed — not disposing: %s',
                        exc,
                    )
                    return finalize_inbound_process_result(
                        plan, False, source_message_id=source_message_id
                    )
                return finalize_inbound_process_result(
                    plan,
                    False,
                    dispose_imap=True,
                    source_message_id=source_message_id,
                )

            # Deliver path: journal skipped parts BEFORE SMTP (write-before-delete
            # for source dispose happens only after full success; skipped rows are
            # lifecycle records and must succeed before we proceed to fan-out so a
            # later source dispose still has them — write them now; on failure
            # fail-closed without SMTP.
            try:
                from attachment_policy import (
                    VERDICT_SKIP,
                    part_skip_disposal_reason,
                    part_skip_journal_detail,
                )
                for part in inbound_class.parts:
                    if part.verdict != VERDICT_SKIP:
                        continue
                    skip_reason = part_skip_disposal_reason(part)
                    detail = part_skip_journal_detail(part)
                    journal_skipped(
                        self._passage_journal,
                        direction=DIRECTION_INBOUND,
                        disposal_reason=skip_reason,
                        filename=part.filename,
                        referent_name=plan.referent_name
                        or referent_data.get('username'),
                        client_name=plan.client_name,
                        local_mailbox=plan.local_mailbox or plan.local_target_email,
                        external_mailbox=plan.external_mailbox or from_addr or None,
                        received_at=received_at,
                        source_message_id=source_message_id,
                        detail=detail,
                    )
            except Exception as exc:
                logger.error(
                    '[MAIL_DISPOSAL] skipped journal write failed — fail closed: %s',
                    exc,
                )
                return finalize_inbound_process_result(
                    plan, False, source_message_id=source_message_id
                )

            if self._relationship_inactive_leave_in_place(
                plan.relationship_id,
                direction='inbound',
                account=account_email,
                sender=from_addr or '(empty)',
            ):
                return finalize_inbound_process_result(
                    plan, False, source_message_id=source_message_id
                )
            logger.info(
                'Delivering incoming external mail to local SMTP: %s '
                '(mode=%s relationship_id=%s target=%s maildir=%s '
                'inbound_attach=deliver count=%s indexes=%s skipped=%s)',
                plan.local_rcpts,
                plan.mode.value,
                plan.relationship_id,
                plan.local_target_email,
                plan.local_client_maildir,
                inbound_class.total_count,
                inbound_class.deliver_indexes,
                inbound_class.skipped_filenames,
            )
            smtp = smtplib.SMTP(
                LOCAL_SMTP_HOST, LOCAL_SMTP_PORT, timeout=SMTP_TIMEOUT
            )
            smtp.ehlo()
            delivered, smtp_error = self._deliver_inbound_fanout_via_smtp(
                smtp=smtp,
                mail_file=mail_file,
                plan=plan,
                account_id=account_id,
                from_addr=from_addr,
                received_at=received_at,
                source_message_id=source_message_id,
                approved_part_indexes=inbound_class.deliver_indexes,
            )
            partial_extraction = delivered and any(
                part.verdict == VERDICT_SKIP for part in inbound_class.parts
            )
            return finalize_inbound_process_result(
                plan,
                delivered,
                smtp_error=smtp_error,
                source_message_id=source_message_id,
                partial_inbound_extraction=partial_extraction,
            )
        except Exception as e:
            logger.error(f"Local SMTP delivery failed: {e}")
            if plan is None:
                plan = plan_inbound_delivery(
                    classify_inbound=self._relationship_lookup.classify_inbound,
                    account_id=int(account['id']) if account else 0,
                    account_email=str(account.get('email') or '') if account else '',
                    from_address='',
                )
            return finalize_inbound_process_result(
                plan,
                False,
                smtp_error=str(e),
                source_message_id=source_message_id,
            )
        finally:
            if smtp is not None:
                try:
                    smtp.quit()
                except Exception:
                    pass

    def _deliver_inbound_subject_template_passthrough(
        self,
        *,
        smtp: Optional[smtplib.SMTP],
        raw_bytes: bytes,
        mail_file: Path,
        plan: InboundDeliveryPlan,
        account_id: int,
        from_addr: str,
        referent_data: Dict[str, Any],
        received_at=None,
        source_message_id: Optional[str] = None,
    ) -> str:
        """
        REB-6 inbound: zero-attachment letters with matching subject template.

        Returns explicit outcome: NO_MATCH (fall through to zero_attachments
        disposal), DELIVERED, RETRY (matched but failed — leave source), or
        TEMPLATE_DB_ERROR (cannot read templates — leave source).
        """
        from subject_templates import match_subject_template

        if self._relationship_inactive_leave_in_place(
            plan.relationship_id,
            direction='inbound',
            account=plan.external_mailbox,
            sender=from_addr or '(empty)',
        ):
            return PASSTHROUGH_RETRY

        try:
            matched = match_subject_template(raw_bytes, self._subject_templates)
        except SubjectTemplateLoadError:
            return PASSTHROUGH_TEMPLATE_DB_ERROR

        if matched is None:
            return PASSTHROUGH_NO_MATCH

        classified = self._relationship_lookup.classify_inbound(
            int(account_id), from_addr
        )
        if classified.status == STATUS_INACTIVE:
            self._log_left_in_place_inactive(
                direction='inbound',
                relationship_id=classified.relationship_id or plan.relationship_id,
                account_id=account_id,
                sender=from_addr or '(empty)',
            )
            return PASSTHROUGH_RETRY
        dto = classified.dto
        if dto is None:
            logger.error(
                '[SUBJECT_TEMPLATES] inbound_missing_dto relationship_id=%s',
                plan.relationship_id,
            )
            return PASSTHROUGH_RETRY

        rebuild = rebuild_inbound_subject_template(
            raw_bytes, dto, temp_dir=TEMP_DIR
        )
        if not rebuild.success or rebuild.temp_path is None:
            logger.error(
                '[SUBJECT_TEMPLATES] rebuild_failed relationship_id=%s error=%s',
                plan.relationship_id,
                rebuild.error or rebuild.reason,
            )
            return PASSTHROUGH_RETRY

        temp_path = rebuild.temp_path
        own_smtp = smtp is None
        smtp_client = smtp
        try:
            if own_smtp:
                smtp_client = smtplib.SMTP(
                    LOCAL_SMTP_HOST, LOCAL_SMTP_PORT, timeout=SMTP_TIMEOUT
                )
                smtp_client.ehlo()
            mail_from = dto.local_client_email
            ok = self._stream_file_via_smtp(
                smtp_client, mail_from, plan.local_rcpts, temp_path
            )
            if not ok:
                logger.error(
                    '[SUBJECT_TEMPLATES] smtp_failed relationship_id=%s',
                    plan.relationship_id,
                )
                return PASSTHROUGH_RETRY
            try:
                journal_delivered(
                    self._passage_journal,
                    direction=DIRECTION_INBOUND,
                    referent_name=plan.referent_name
                    or referent_data.get('username'),
                    client_name=plan.client_name or dto.external_client_email,
                    local_mailbox=plan.local_mailbox or plan.local_target_email,
                    external_mailbox=plan.external_mailbox
                    or dto.external_client_email,
                    received_at=received_at,
                    source_message_id=source_message_id,
                    disposal_reason=DISPOSAL_SUBJECT_TEMPLATE,
                    notified=False,
                )
            except Exception as exc:
                logger.error(
                    '[MAIL_PASSAGE_JOURNAL] subject_template delivered write '
                    'failed — leaving IMAP UNSEEN: %s',
                    exc,
                )
                return PASSTHROUGH_RETRY
            return PASSTHROUGH_DELIVERED
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            if own_smtp and smtp_client is not None:
                try:
                    smtp_client.quit()
                except Exception:
                    pass

    def _deliver_inbound_fanout_via_smtp(
        self,
        *,
        smtp: smtplib.SMTP,
        mail_file: Path,
        plan: InboundDeliveryPlan,
        account_id: int,
        from_addr: str,
        received_at=None,
        source_message_id: Optional[str] = None,
        approved_part_indexes: Optional[list] = None,
    ) -> tuple:
        """
        relationship_live inbound: fan-out rebuild then sequential SMTP (RD-13).
        One journal row per accepted recipient per child (PROMPT-79.2).
        Returns (delivered, smtp_error).
        """
        classified = self._relationship_lookup.classify_inbound(
            int(account_id), from_addr
        )
        if classified.status == STATUS_INACTIVE:
            self._log_left_in_place_inactive(
                direction='inbound',
                relationship_id=classified.relationship_id or plan.relationship_id,
                account_id=account_id,
                sender=from_addr or '(empty)',
            )
            return False, 'relationship_inactive'
        dto = classified.dto
        if dto is None:
            logger.error(
                '[MESSAGE_REBUILD] inbound_missing_dto relationship_id=%s',
                plan.relationship_id,
            )
            return False, 'missing_relationship_dto'

        fanout = rebuild_inbound_fanout(
            mail_file.read_bytes(),
            dto,
            temp_dir=TEMP_DIR,
            approved_part_indexes=approved_part_indexes,
        )
        if not fanout.success:
            # Rebuild/MIME errors are fail-closed (not disposal).
            return False, fanout.error or 'rebuild_failed'

        rebuild_paths: List[Path] = []
        try:
            rebuild_paths = fanout.temp_paths
            mail_from = dto.local_client_email
            delivered_count = 0
            total = len(rebuild_paths)
            for child_path in rebuild_paths:
                ok = self._stream_file_via_smtp(
                    smtp, mail_from, plan.local_rcpts, child_path
                )
                if not ok:
                    failed = total - delivered_count
                    logger.error(
                        '[MESSAGE_REBUILD] fanout_incomplete delivered=%s failed=%s '
                        'relationship_id=%s',
                        delivered_count,
                        failed,
                        plan.relationship_id,
                    )
                    return False, 'fanout_incomplete'
                # One journal row per recipient for this child message.
                for rcpt in plan.local_rcpts:
                    try:
                        journal_delivered(
                            self._passage_journal,
                            direction=DIRECTION_INBOUND,
                            referent_name=plan.referent_name
                            or (dto.referent or {}).get('username'),
                            client_name=plan.client_name or dto.external_client_email,
                            local_mailbox=rcpt,
                            external_mailbox=plan.external_mailbox
                            or dto.external_client_email,
                            received_at=received_at,
                            source_message_id=source_message_id,
                        )
                    except Exception as exc:
                        logger.error(
                            '[MAIL_PASSAGE_JOURNAL] delivered write failed '
                            'after SMTP — leaving IMAP UNSEEN for retry: %s',
                            exc,
                        )
                        return False, 'journal_write_failed'
                delivered_count += 1
            return True, None
        finally:
            for path in rebuild_paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _stream_file_via_smtp(
        self,
        server: smtplib.SMTP,
        mail_from: str,
        recipients: List[str],
        file_path: Path,
    ) -> bool:
        """Потоковая передача содержимого файла через SMTP DATA."""
        code, resp = server.mail(mail_from)
        if code != 250:
            logger.error(f"MAIL FROM rejected: {code} {resp}")
            return False
        accepted_rcpts = 0
        rejected_rcpts = []
        for rcpt in recipients:
            code, resp = server.rcpt(rcpt)
            if code not in (250, 251):
                logger.warning(f"RCPT TO <{rcpt}> rejected: {code} {resp}")
                rejected_rcpts.append((rcpt, code, resp))
            else:
                accepted_rcpts += 1
        if accepted_rcpts == 0:
            logger.error(
                f"All RCPT TO rejected for {file_path.name}, aborting "
                f"DATA (no recipients accepted): {rejected_rcpts}"
            )
            server.rset()
            return False
        code, resp = server.docmd('DATA')
        if code != 354:
            logger.error(f"DATA command rejected: {code} {resp}")
            return False

        with open(file_path, 'rb') as f:
            carry = b''
            while True:
                chunk = f.read(CHUNK_SIZE)
                if not chunk:
                    break

                data = carry + chunk

                if len(data) > 1:
                    send_data = data[:-1].replace(b'\n.', b'\n..')
                    server.sock.sendall(send_data)
                    carry = data[-1:]
                else:
                    carry = data

            if carry:
                server.sock.sendall(carry.replace(b'\n.', b'\n..'))

        server.sock.sendall(b'\r\n.\r\n')
        code, resp = server.getreply()
        if code != 250:
            logger.error(f"DATA rejected: {code} {resp}")
            return False
        return True
    def _resolve_local_recipients(
        self, msg: email.message.Message, referent_data: Dict[str, Any]
    ) -> List[str]:
        """
        Quarantined legacy helper (pre-relationship_live To/Cc → shared local_inbox).

        Normal inbound routing uses RelationshipLookup + plan_inbound_delivery and
        must never call this. Kept only so accidental call sites fail closed
        (empty list) instead of delivering to a shared referent mailbox.
        """
        logger.error(
            'Quarantined _resolve_local_recipients invoked for referent=%s — '
            'returning empty (no shared local_inbox fallback)',
            referent_data.get('id'),
        )
        return []
    # -------------------------------------------------------------------------
    # Исходящая почта: потоковая отправка через внешний SMTP
    # -------------------------------------------------------------------------
    def send_via_external_smtp(self, task: SmtpTask) -> bool:
        """
        Потоковая отправка письма через внешний SMTP.
        PROMPT-79.2: attachment policy gate, journal before Maildir delete.
        Returns True only when the source file may be deleted (sent or disposed).
        """
        acc = task.account
        file_path = task.file_path
        recipients = list(task.recipients)
        rebuild_temp: Optional[Path] = None
        try:
            with open(file_path, 'rb') as header_f:
                msg = email.message_from_binary_file(header_f)
        except Exception as exc:
            logger.error(
                '[MESSAGE_REBUILD] outbound_header_parse_failed file=%s err=%s',
                file_path.name,
                exc,
            )
            return False
        from_address = extract_outbound_identity_from_message(msg)
        to_addresses = extract_header_email_addresses(msg, 'To')
        source_message_id = None
        try:
            source_message_id = str(msg.get('Message-ID') or '') or None
        except Exception:
            source_message_id = None
        received_at = utc_now_naive()
        try:
            received_at = datetime.fromtimestamp(
                file_path.stat().st_mtime, tz=timezone.utc
            ).replace(tzinfo=None, microsecond=0)
        except Exception:
            pass

        directory_bound = task.relationship_id is not None
        try:
            if directory_bound:
                classified = self._relationship_lookup.classify_outbound_by_id(
                    int(task.relationship_id)
                )
            else:
                # Quarantined referent-level path: historical From lookup (DEV-1).
                classified = self._relationship_lookup.classify_outbound(
                    from_address
                )
        except Exception as exc:
            logger.error(
                '[MESSAGE_REBUILD] outbound_lookup_failed file=%s err=%s',
                file_path.name,
                exc,
            )
            return False

        if classified.status == STATUS_INACTIVE:
            # Race: relationship turned inactive between enqueue and send (DMN-6).
            self._log_left_in_place_inactive(
                direction='outbound',
                relationship_id=classified.relationship_id,
                file=file_path.name,
            )
            return False

        if classified.status == STATUS_NO_MATCH:
            if directory_bound:
                # Missing/incomplete directory relationship: fail closed, leave file.
                logger.error(
                    '[OUTBOUND_ROUTING] send stage: relationship_id=%s missing '
                    'or incomplete — leave in place file=%s',
                    task.relationship_id,
                    file_path.name,
                )
                return False
            # Race: From-based relationship gone between enqueue and send.
            reason = 'no_relationship'
            try:
                journal_id = journal_disposed(
                    self._passage_journal,
                    direction=DIRECTION_OUTBOUND,
                    disposal_reason=reason,
                    referent_name=classified.referent_name
                    or task.referent_data.get('username'),
                    client_name=classified.client_name,
                    local_mailbox=classified.local_mailbox or from_address,
                    external_mailbox=classified.external_mailbox,
                    received_at=received_at,
                    source_message_id=source_message_id,
                )
            except Exception as exc:
                logger.error(
                    '[MAIL_DISPOSAL] journal write failed — not deleting: %s', exc
                )
                return False
            # Notify only via relationship-local mailbox when classify provided one.
            notify_to = classified.local_mailbox
            maybe_notify_outbound_disposal(
                self._passage_journal,
                journal_id,
                direction=DIRECTION_OUTBOUND,
                referent_name=classified.referent_name
                or task.referent_data.get('username'),
                client_name=classified.client_name,
                notify_to=notify_to,
                mail_from=notify_to,
                received_at=received_at,
                smtp_host=LOCAL_SMTP_HOST,
                smtp_port=LOCAL_SMTP_PORT,
            )
            return True  # worker unlinks

        dto = classified.dto
        if dto is None:
            logger.error(
                '[MESSAGE_REBUILD] outbound_missing_dto file=%s identity=%s',
                file_path.name,
                from_address or '(empty)',
            )
            return False

        if directory_bound and not outbound_local_pair_matches(
            local_referent_email=dto.local_referent_email,
            local_client_email=dto.local_client_email,
            from_address=from_address,
            to_addresses=to_addresses,
        ):
            self._log_outbound_pair_mismatch(
                relationship_id=int(dto.relationship_id),
                file_path=file_path,
                from_address=from_address,
                to_addresses=to_addresses,
                expected_from=dto.local_referent_email,
                expected_to=dto.local_client_email,
            )
            return False

        large_held = False
        try:
            try:
                file_byte_size = file_path.stat().st_size
            except OSError as exc:
                logger.error(
                    '[LARGE_MESSAGE_GATE] outbound size stat failed file=%s err=%s',
                    file_path.name,
                    exc,
                )
                return False

            if LARGE_MESSAGE_GATE.is_large(file_byte_size):
                if not LARGE_MESSAGE_GATE.try_acquire():
                    _log_large_message_deferred(
                        f'large_outbound:{file_path.resolve()}',
                        (
                            '[LARGE_MESSAGE_GATE] outbound deferred (gate full): '
                            'file=%s size=%s threshold=%s'
                        ),
                        file_path.name,
                        file_byte_size,
                        LARGE_MESSAGE_GATE.threshold_bytes,
                    )
                    return False
                large_held = True

            raw_bytes = file_path.read_bytes()
            policy = validate_single_archive_attachment(raw_bytes)
            if policy.is_error:
                logger.error(
                    '[ATTACHMENT_POLICY] outbound inspection error — fail closed: %s',
                    policy.error,
                )
                return False
            if policy.is_invalid:
                if self._relationship_inactive_leave_in_place(
                    dto.relationship_id,
                    direction='outbound',
                    file=file_path.name,
                ):
                    return False
                reason = policy.reason or 'zero_attachments'
                try:
                    journal_id = journal_disposed(
                        self._passage_journal,
                        direction=DIRECTION_OUTBOUND,
                        disposal_reason=reason,
                        referent_name=(dto.referent or {}).get('username')
                        or task.referent_data.get('username'),
                        client_name=dto.external_client_email or dto.local_client_email,
                        local_mailbox=dto.local_client_email,
                        external_mailbox=dto.external_client_email,
                        received_at=received_at,
                        source_message_id=source_message_id,
                    )
                except Exception as exc:
                    logger.error(
                        '[MAIL_DISPOSAL] journal write failed — not deleting: %s', exc
                    )
                    return False
                notify_to = dto.local_referent_email
                maybe_notify_outbound_disposal(
                    self._passage_journal,
                    journal_id,
                    direction=DIRECTION_OUTBOUND,
                    referent_name=(dto.referent or {}).get('username')
                    or task.referent_data.get('username'),
                    client_name=dto.external_client_email or dto.local_client_email,
                    notify_to=notify_to,
                    mail_from=notify_to,
                    received_at=received_at,
                    smtp_host=LOCAL_SMTP_HOST,
                    smtp_port=LOCAL_SMTP_PORT,
                )
                return True  # worker unlinks after dispose

            rebuild_result = rebuild_outbound_message(
                raw_bytes,
                dto,
                temp_dir=TEMP_DIR,
            )
            if not rebuild_result.success or rebuild_result.temp_path is None:
                return False
            rebuild_temp = rebuild_result.temp_path
            file_path_send = rebuild_temp
            recipients = [dto.external_client_email]
            server = None

            try:
                if self._relationship_inactive_leave_in_place(
                    dto.relationship_id,
                    direction='outbound',
                    file=file_path.name,
                ):
                    return False
                if not self._validate_account_settings(acc, 'smtp_encryption', 'SMTP'):
                    return False
                logger.info(
                    f"Connecting to external SMTP {acc['smtp_host']}:{acc['smtp_port']} "
                    f"for {acc['email']}"
                )
                # Шаг 1: Соединение — implicit TLS (ssl), STARTTLS (tls), или plain (none)
                smtp_encryption = acc.get('smtp_encryption')
                if smtp_encryption == 'ssl':
                    server = smtplib.SMTP_SSL(
                        acc['smtp_host'],
                        int(acc['smtp_port']),
                        timeout=SMTP_TIMEOUT,
                        context=ssl.create_default_context(),
                    )
                    server.ehlo()
                elif smtp_encryption == 'tls':
                    server = smtplib.SMTP(
                        acc['smtp_host'], int(acc['smtp_port']), timeout=SMTP_TIMEOUT
                    )
                    server.ehlo()
                    if REQUIRE_TLS:
                        if not server.has_extn('STARTTLS'):
                            logger.error(
                                f"STARTTLS required but not offered by "
                                f"{acc['smtp_host']}:{acc['smtp_port']} for {acc['email']}"
                            )
                            server.quit()
                            return False
                    if server.has_extn('STARTTLS'):
                        server.starttls(context=ssl.create_default_context())
                        server.ehlo()
                elif smtp_encryption == 'none':
                    server = smtplib.SMTP(
                        acc['smtp_host'], int(acc['smtp_port']), timeout=SMTP_TIMEOUT
                    )
                    server.ehlo()
                else:
                    logger.error(
                        f"Unknown or missing smtp_encryption "
                        f"({smtp_encryption!r}) for account {acc['email']}"
                    )
                    return False
                # Шаг 2: Аутентификация
                if acc['auth_type'] == 'oauth2':
                    token = self.get_oauth2_token(acc['id'])
                    if not token:
                        logger.error(
                            f"Cannot obtain OAuth2 token for SMTP account {acc['email']}"
                        )
                        server.quit()
                        return False
                    auth_str = f"user={acc['email']}\x01auth=Bearer {token}\x01\x01"
                    code, resp = server.docmd(
                        'AUTH',
                        'XOAUTH2 ' + base64.b64encode(
                            auth_str.encode('utf-8')
                        ).decode('utf-8')
                    )
                    if code != 235:
                        logger.error(
                            f"XOAUTH2 AUTH failed for {acc['email']}: {code} {resp}"
                        )
                        server.quit()
                        return False
                else:
                    login = self._plain_auth_login(acc)
                    decrypted_pass = self._plain_auth_password(acc)
                    server.login(login, decrypted_pass)
                # Шаг 3: MAIL FROM + RCPT TO
                code, resp = server.mail(acc['email'])
                if code != 250:
                    logger.error(f"MAIL FROM rejected: {code} {resp}")
                    server.rset()
                    server.quit()
                    return False
                accepted_rcpts = 0
                rejected_rcpts = []
                for rcpt in recipients:
                    code, resp = server.rcpt(rcpt)
                    if code not in (250, 251):
                        logger.warning(f"RCPT TO <{rcpt}> rejected: {code} {resp}")
                        rejected_rcpts.append((rcpt, code, resp))
                    else:
                        accepted_rcpts += 1
                if accepted_rcpts == 0:
                    logger.error(
                        f"All RCPT TO rejected for {file_path_send.name}, aborting "
                        f"DATA (no recipients accepted): {rejected_rcpts}"
                    )
                    server.rset()
                    server.quit()
                    return False
                # Шаг 4: Потоковая передача DATA чанками
                code, resp = server.docmd('DATA')
                if code != 354:
                    logger.error(f"DATA command rejected: {code} {resp}")
                    server.rset()
                    server.quit()
                    return False
                file_size = file_path_send.stat().st_size
                sent_bytes = 0

                with open(file_path_send, 'rb') as f:
                    carry = b''
                    while True:
                        chunk = f.read(CHUNK_SIZE)
                        if not chunk:
                            break

                        data = carry + chunk

                        if len(data) > 1:
                            send_data = data[:-1].replace(b'\n.', b'\n..')
                            server.sock.sendall(send_data)
                            sent_bytes += len(send_data)
                            carry = data[-1:]
                        else:
                            carry = data

                    if carry:
                        final_data = carry.replace(b'\n.', b'\n..')
                        server.sock.sendall(final_data)
                        sent_bytes += len(final_data)

                server.sock.sendall(b'\r\n.\r\n')
                code, resp = server.getreply()
                if code != 250:
                    logger.error(
                        f"DATA rejected: {code} {resp} "
                        f"(sent {sent_bytes}/{file_size} bytes)"
                    )
                    server.quit()
                    return False
                server.quit()
                logger.info(
                    f"Email {file_path_send.name} sent via external SMTP "
                    f"({sent_bytes} bytes)"
                )
                # Journal before Maildir unlink (worker deletes source on True).
                try:
                    journal_delivered(
                        self._passage_journal,
                        direction=DIRECTION_OUTBOUND,
                        referent_name=(dto.referent or {}).get('username')
                        or task.referent_data.get('username'),
                        client_name=dto.external_client_email or dto.local_client_email,
                        local_mailbox=dto.local_client_email,
                        external_mailbox=dto.external_client_email,
                        received_at=received_at,
                        source_message_id=source_message_id,
                    )
                except Exception as exc:
                    logger.error(
                        '[MAIL_PASSAGE_JOURNAL] delivered write failed after SMTP '
                        '— not deleting source (retry risk): %s',
                        exc,
                    )
                    return False
                return True
            except Exception as e:
                logger.error(f"SMTP delivery error for {acc['email']}: {e}")
                if server:
                    try:
                        server.quit()
                    except Exception:
                        pass
                return False
            finally:
                if rebuild_temp is not None:
                    try:
                        rebuild_temp.unlink(missing_ok=True)
                    except OSError:
                        pass
        finally:
            if large_held:
                LARGE_MESSAGE_GATE.release()
def _shutdown_remaining_seconds(deadline: float) -> float:
    """Seconds left until monotonic shutdown deadline (0 if expired)."""
    return max(0.0, deadline - time.monotonic())


def daemon_supervisor_sql_permitted(daemon: Any) -> bool:
    """Whether the supervisor may start a new MariaDB statement (works on stubs)."""
    stop = getattr(daemon, '_stop_event', None)
    if stop is not None and stop.is_set():
        return False
    if getattr(daemon, '_shutdown_signaled_mono', None) is not None:
        return False
    past = getattr(daemon, '_past_shutdown_deadline', None)
    if callable(past) and past():
        return False
    return True


def daemon_supervisor_statement_cap(daemon: Any) -> float:
    return supervisor_max_statement_seconds(
        SUPERVISOR_MAX_STATEMENT_TIME_SEC,
        getattr(daemon, '_shutdown_deadline_mono', None),
        _shutdown_remaining_seconds,
    )


def daemon_supervisor_db_abort_no_retry(daemon: Any, exc: BaseException) -> bool:
    if is_mariadb_statement_timeout(exc):
        return True
    if getattr(daemon, '_shutdown_signaled_mono', None) is not None:
        return True
    return False


def _join_threads_until_deadline(
    threads: List[threading.Thread],
    deadline: float,
    label: str,
) -> None:
    """
  Wait for threads to exit until deadline (parallel join, NFR-9).

  Uses a single wall-clock budget shared across all threads instead of
  applying a per-thread timeout sequentially (DEV-56).
    """
    for t in threads:
        if not t.is_alive():
            continue
        remaining = _shutdown_remaining_seconds(deadline)
        if remaining <= 0:
            break
        t.join(timeout=remaining)
    alive = [t.name for t in threads if t.is_alive()]
    if alive:
        logger.warning(
            "Shutdown deadline reached for %s: %d thread(s) still alive: %s",
            label,
            len(alive),
            ", ".join(alive[:10]) + ("..." if len(alive) > 10 else ""),
        )


# =============================================================================
# Пул IMAP-воркеров
# =============================================================================
class ImapWorkerPool:
    """
    Пул из IMAP_WORKER_COUNT потоков, обрабатывающих задачи опроса входящей почты.
    Все потоки разделяют одну очередь imap_task_queue.
    """
    def __init__(
        self,
        task_queue: queue.Queue,
        mail_handler: MailHandler,
        stop_event: threading.Event,
        imap_poll_inflight: Optional[ImapPollInflightRegistry] = None,
    ):
        self._queue = task_queue
        self._handler = mail_handler
        self._stop_event = stop_event
        self._inflight = imap_poll_inflight
        self._workers: List[threading.Thread] = []
    def start(self) -> None:
        """Запускает все воркер-потоки пула."""
        for i in range(IMAP_WORKER_COUNT):
            t = threading.Thread(
                target=self._worker_loop,
                name=f"ImapWorker-{i}",
                daemon=True
            )
            t.start()
            self._workers.append(t)
        logger.info(f"IMAP worker pool started: {IMAP_WORKER_COUNT} threads")
    def _worker_loop(self) -> None:
        """Основной цикл воркера — извлекает задачи из очереди и выполняет их."""
        while not self._stop_event.is_set():
            try:
                # Таймаут позволяет регулярно проверять флаг остановки
                task: ImapTask = self._queue.get(timeout=1.0)
                account_id = task.account.get('id')
                try:
                    if not self._stop_event.is_set():
                        self._handler.poll_external_imap(task)
                except Exception as e:
                    log_db_loop_error(
                        logger.error,
                        'imap_worker_task',
                        'IMAP task error for %s: %s',
                        task.account.get('email', '?'),
                        e,
                    )
                finally:
                    if self._inflight is not None:
                        self._inflight.release(account_id)
                    # task_done вызывается всегда — даже при ошибке
                    self._queue.task_done()
            except queue.Empty:
                continue

    def join_until_deadline(self, deadline: float) -> None:
        """Ожидает завершения воркеров до общего дедлайна остановки (NFR-9)."""
        _join_threads_until_deadline(self._workers, deadline, "IMAP worker pool")

# =============================================================================
# Пул SMTP-воркеров
# =============================================================================
class SmtpWorkerPool:
    """
    Пул из SMTP_WORKER_COUNT потоков, обрабатывающих задачи отправки исходящей почты.
    Все потоки разделяют одну очередь smtp_task_queue.
    """
    def __init__(self, task_queue: queue.Queue, mail_handler: MailHandler,
                 stop_event: threading.Event):
        self._queue = task_queue
        self._handler = mail_handler
        self._stop_event = stop_event
        self._workers: List[threading.Thread] = []
    def start(self) -> None:
        """Запускает все воркер-потоки пула."""
        for i in range(SMTP_WORKER_COUNT):
            t = threading.Thread(
                target=self._worker_loop,
                name=f"SmtpWorker-{i}",
                daemon=True
            )
            t.start()
            self._workers.append(t)
        logger.info(f"SMTP worker pool started: {SMTP_WORKER_COUNT} threads")
    def _worker_loop(self) -> None:
        """Основной цикл воркера — извлекает задачи из очереди и выполняет их."""
        while not self._stop_event.is_set():
            try:
                task: SmtpTask = self._queue.get(timeout=1.0)
                try:
                    success = self._handler.send_via_external_smtp(task)
                    if not success:
                        logger.warning(
                            f"SMTP task failed for {task.file_path.name}, "
                            f"will retry in next scan cycle"
                        )
                    else:
                        # Удаляем файл только после подтверждённой отправки
                        self._safe_delete_file(task.file_path)
                except Exception as e:
                    log_db_loop_error(
                        logger.error,
                        'smtp_worker_task',
                        'SMTP task error for %s: %s',
                        task.file_path.name,
                        e,
                    )
                finally:
                    # Освобождаем файл из реестра "в очереди/обрабатывается".
                    daemon = getattr(self._handler, "_daemon", None)
                    if daemon is not None:
                        daemon._release_outgoing_file(task.file_path)
                    self._queue.task_done()
            except queue.Empty:
                continue
    def _safe_delete_file(self, file_path: Path) -> None:
        """Безопасное удаление обработанного файла из Maildir/new."""
        try:
            if file_path.exists():
                file_path.unlink()
                logger.info(f"Deleted processed file: {file_path.name}")
        except Exception as e:
            logger.error(f"Failed to delete file {file_path}: {e}")

    def join_until_deadline(self, deadline: float) -> None:
        """Ожидает завершения воркеров до общего дедлайна остановки (NFR-9)."""
        _join_threads_until_deadline(self._workers, deadline, "SMTP worker pool")

# =============================================================================
# Планировщик IMAP-опроса
# =============================================================================
class ImapPoller(threading.Thread):
    """
    Фоновый поток-планировщик.
    Раз в IMAP_POLL_INTERVAL секунд создаёт задачи ImapTask
    для всех активных референтов и их аккаунтов и помещает в imap_task_queue.
    """
    def __init__(
        self,
        imap_task_queue: queue.Queue,
        db: Database,
        stop_event: threading.Event,
        referent_enricher=None,
        daemon_ref: Optional[Any] = None,
        imap_poll_inflight: Optional[ImapPollInflightRegistry] = None,
    ):
        super().__init__(name='ImapPoller', daemon=True)
        self._queue = imap_task_queue
        self._db = db
        self._stop_event = stop_event
        self._referent_enricher = referent_enricher
        self._daemon_ref = daemon_ref
        self._inflight = imap_poll_inflight
        self._skipped_tasks = 0
    def run(self) -> None:
        logger.info("ImapPoller started")
        while not self._stop_event.is_set():
            try:
                self._enqueue_imap_tasks()
            except Exception as e:
                log_db_loop_error(
                    logger.error,
                    'imap_poller_run',
                    'ImapPoller error: %s',
                    e,
                )
            # Ожидаем следующий интервал опроса, проверяя флаг остановки
            for _ in range(IMAP_POLL_INTERVAL):
                if self._stop_event.is_set():
                    break
                time.sleep(1)
        logger.info("ImapPoller stopped")
    def _enqueue_imap_tasks(self) -> None:
        """Загружает активных референтов и их аккаунты, создаёт задачи для пула."""
        if self._stop_event.is_set():
            return
        referents = self._load_active_referents()
        if self._stop_event.is_set():
            return
        task_count = 0
        for ref in referents:
            if self._stop_event.is_set():
                break
            if self._referent_enricher is not None:
                ref = self._referent_enricher(ref)
            accounts = self._load_accounts_for_referent(ref['id'])
            for acc in accounts:
                if self._stop_event.is_set():
                    break
                poll_eligible = int(
                    acc.get('relationship_poll_eligible', 1) or 0
                ) == 1
                if not poll_eligible:
                    # One account row appears once in this polling cycle. DEBUG
                    # avoids a routine 60-second INFO line while inactive.
                    logger.debug(
                        'ImapPoller skipped account: relationship not working '
                        'referent_id=%s account_id=%s email=%s',
                        ref['id'],
                        acc.get('id'),
                        acc.get('email'),
                    )
                    continue
                if not acc.get('imap_host'):
                    continue
                account_id = acc.get('id')
                if self._inflight is not None:
                    status = self._inflight.peek_enqueue(account_id)
                    if status == 'skip':
                        log_key = f'imap_poll_skip:{account_id}'
                        should_log, suppressed = _IMAP_POLL_SKIP_LOG.allow(log_key)
                        if should_log:
                            extra = (
                                f' (repeated {suppressed} times)'
                                if suppressed
                                else ''
                            )
                            logger.info(
                                'IMAP poll skipped: previous poll of account %s'
                                ' still running%s',
                                account_id,
                                extra,
                            )
                        continue
                    if status == 'stale':
                        log_key = f'imap_poll_stale:{account_id}'
                        should_log, suppressed = _IMAP_POLL_STALE_LOG.allow(log_key)
                        if should_log:
                            extra = (
                                f' (repeated {suppressed} times)'
                                if suppressed
                                else ''
                            )
                            logger.warning(
                                'IMAP poll inflight entry stale for account %s; '
                                'enqueueing new poll%s',
                                account_id,
                                extra,
                            )
                task_account = dict(acc)
                task_account.pop('relationship_poll_eligible', None)
                task = ImapTask(referent_data=ref, account=task_account)
                try:
                    self._queue.put_nowait(task)
                    if self._inflight is not None:
                        self._inflight.mark_enqueued(account_id)
                    task_count += 1
                except queue.Full:
                    self._skipped_tasks += 1
                    logger.warning(
                        f"IMAP task queue full, skipping account {acc['email']}"
                    )
        if self._skipped_tasks:
            logger.warning(
                f"IMAP poller skipped {self._skipped_tasks} tasks due to full queue"
            )
            self._skipped_tasks = 0
        if task_count:
            logger.info(f"ImapPoller enqueued {task_count} IMAP tasks")

    def _poller_shutdown_signaled_mono(self) -> Optional[float]:
        daemon = self._daemon_ref
        if daemon is None:
            return None
        return getattr(daemon, '_shutdown_signaled_mono', None)

    def _poller_shutdown_deadline_mono(self) -> Optional[float]:
        daemon = self._daemon_ref
        if daemon is None:
            return None
        return getattr(daemon, '_shutdown_deadline_mono', None)

    def _poller_statement_cap(self) -> float:
        return poller_statement_cap(
            self._poller_shutdown_deadline_mono(),
            self._poller_shutdown_signaled_mono(),
            self._stop_event,
            _shutdown_remaining_seconds,
        )

    def _poller_discard_connection(self) -> bool:
        return self._stop_event.is_set() or self._poller_shutdown_signaled_mono() is not None

    def _load_active_referents(self) -> List[Dict[str, Any]]:
        """Загружает список активных референтов из БД."""
        if not poller_db_permitted(
            self._stop_event, self._poller_shutdown_signaled_mono()
        ):
            return []
        conn = None
        cursor = None
        cap = self._poller_statement_cap()
        discard = False
        try:
            conn = self._db.get_connection()
            cursor = conn.cursor(dictionary=True)
            base_sql = (
                f'SELECT {_REFERENT_ROW_COLUMNS} '
                'FROM referents WHERE active = 1'
            )
            sql = format_set_statement_select(base_sql, cap)
            cursor.execute(sql)
            return cursor.fetchall()
        except mysql.connector.Error as exc:
            discard = self._poller_discard_connection()
            if is_mariadb_statement_timeout(exc):
                logger.warning(
                    'ImapPoller referent list hit max_statement_time (%ss)',
                    cap,
                )
                rollback_connection_quietly(conn)
                return []
            log_db_loop_error(
                logger.error,
                'imap_poller_referents',
                'ImapPoller: failed to load referents: %s',
                exc,
            )
            rollback_connection_quietly(conn)
            return []
        except Exception as e:
            log_db_loop_error(
                logger.error,
                'imap_poller_referents_exc',
                'ImapPoller: failed to load referents: %s',
                e,
            )
            return []
        finally:
            if cursor is not None:
                cursor.close()
            if conn is not None:
                release_mysql_connection(
                    conn, discard=discard or self._poller_discard_connection()
                )

    def _load_accounts_for_referent(self, referent_id: int) -> List[Dict[str, Any]]:
        """Загружает активные аккаунты референта из БД."""
        if not poller_db_permitted(
            self._stop_event, self._poller_shutdown_signaled_mono()
        ):
            return []
        conn = None
        cursor = None
        cap = self._poller_statement_cap()
        discard = False
        try:
            conn = self._db.get_connection()
            cursor = conn.cursor(dictionary=True)
            base_sql = f"""
                SELECT ea.id, ea.email, ea.auth_type, ea.imap_host, ea.imap_port,
                       ea.username, ea.password_enc, ea.imap_encryption,
                       ea.smtp_host, ea.smtp_port, ea.smtp_encryption,
                       ea.provider, ea.client_id, ea.client_secret_enc,
                       CASE
                           WHEN c.id IS NULL
                                OR ({RELATIONSHIP_WORKING_PREDICATE})
                           THEN 1 ELSE 0
                       END AS relationship_poll_eligible
                FROM external_accounts ea
                LEFT JOIN clients c ON c.external_account_id = ea.id
                LEFT JOIN referents r ON r.id = c.referent_id
                WHERE ea.referent_id = %s AND ea.active = 1
            """
            sql = format_set_statement_select(base_sql, cap)
            cursor.execute(sql, (referent_id,))
            return cursor.fetchall()
        except mysql.connector.Error as exc:
            discard = self._poller_discard_connection()
            if is_mariadb_statement_timeout(exc):
                logger.warning(
                    'ImapPoller account list hit max_statement_time '
                    '(%ss, referent_id=%s)',
                    cap,
                    referent_id,
                )
                rollback_connection_quietly(conn)
                return []
            log_db_loop_error(
                logger.error,
                f'imap_poller_accounts:{referent_id}',
                'ImapPoller: failed to load accounts for referent %s: %s',
                referent_id,
                exc,
            )
            rollback_connection_quietly(conn)
            return []
        except Exception as e:
            log_db_loop_error(
                logger.error,
                f'imap_poller_accounts_exc:{referent_id}',
                'ImapPoller: failed to load accounts for referent %s: %s',
                referent_id,
                e,
            )
            return []
        finally:
            if cursor is not None:
                cursor.close()
            if conn is not None:
                release_mysql_connection(
                    conn, discard=discard or self._poller_discard_connection()
                )

# =============================================================================
# Обработчик watchdog для отслеживания новых файлов в Maildir/new
# =============================================================================
class MaildirHandler(FileSystemEventHandler):
    """
    Обработчик событий watchdog.
    При появлении нового файла в Maildir/new создаёт SmtpTask
    и помещает в централизованную smtp_task_queue.
    """
    def __init__(
        self,
        referent_data: Dict[str, Any],
        smtp_task_queue: queue.Queue,
        db: Database,
        daemon,
        relationship_lookup: RelationshipLookup,
        watch_source: str = 'referent',
        relationship_id: Optional[int] = None,
    ):
        self.referent_data = referent_data
        self._smtp_queue = smtp_task_queue
        self._db = db
        self._daemon = daemon
        self._relationship_lookup = relationship_lookup
        self.watch_source = watch_source
        self.relationship_id = relationship_id

    def on_created(self, event) -> None:
        try:
            if event.is_directory:
                return
            file_path = Path(event.src_path)
            # Обрабатываем только файлы непосредственно в директории new
            if file_path.parent.name != 'new':
                return
            if self._daemon._stop_event.is_set():
                return
            if self.watch_source == 'relationship':
                logger.info(
                    f"Watchdog: new email file for relationship "
                    f"{self.relationship_id} (referent {self.referent_data['id']}): "
                    f"{file_path.name}"
                )
                source = 'watchdog_relationship'
            else:
                logger.info(
                    f"Watchdog: new email file for referent "
                    f"{self.referent_data['id']}: {file_path.name}"
                )
                source = 'watchdog'
            self._daemon._enqueue_outbound_file(
                referent_data=self.referent_data,
                file_path=file_path,
                relationship_lookup=self._relationship_lookup,
                smtp_queue=self._smtp_queue,
                source=source,
                relationship_id=self.relationship_id,
            )
        except Exception as exc:
            log_db_loop_error(
                logger.error,
                'watchdog_on_created',
                'Watchdog on_created error: %s',
                exc,
            )
# =============================================================================
# Главный управляющий класс демона (замена)
# =============================================================================
class ProxyDaemon:
    """
    Главный управляющий класс демона почтового прокси.
    Управляет жизненным циклом пулов воркеров, планировщика и watchdog-наблюдателя.
    """
    def __init__(self):
        self._ensure_temp_dir()
        self._last_temp_cleanup_at: float = 0.0
        self._db = Database()
        self._cryptor = Cryptor()
        self._stop_event = threading.Event()
        # Централизованные очереди задач
        self._imap_task_queue: queue.Queue = queue.Queue(maxsize=IMAP_QUEUE_MAXSIZE)
        self._smtp_task_queue: queue.Queue = queue.Queue(maxsize=SMTP_QUEUE_MAXSIZE)
        # Разделяемый обработчик бизнес-логики почты
        self._mail_handler = MailHandler(self._db, self._cryptor)
        self._mail_handler._daemon = self
        self._imap_poll_inflight = ImapPollInflightRegistry()
        # Пулы воркеров
        self._imap_pool = ImapWorkerPool(
            self._imap_task_queue,
            self._mail_handler,
            self._stop_event,
            self._imap_poll_inflight,
        )
        self._smtp_pool = SmtpWorkerPool(
            self._smtp_task_queue, self._mail_handler, self._stop_event
        )
        # Referents with relationship-level watches registered (PROMPT-79.1).
        self._watch_registered_referent_ids: set = set()
        # Планировщик IMAP-опроса
        self._imap_poller = ImapPoller(
            self._imap_task_queue,
            self._db,
            self._stop_event,
            daemon_ref=self,
            imap_poll_inflight=self._imap_poll_inflight,
        )
        # Watchdog-наблюдатель за Maildir/new
        self._observer: Optional[Observer] = None
        # Явный флаг фактического запуска потока Observer (Observer.start()
        # был вызван). Объект Observer() всегда truthy после конструктора,
        # независимо от того, запущен ли внутренний поток — поэтому
        # "if self._observer:" недостаточно для безопасного join() при
        # остановке. См. shutdown() и _setup_watchdog_for_referent().
        self._observer_started: bool = False

        # Реестр referent_id, для которых уже зарегистрирован watchdog.
        # Используется в _sync_database_state() для определения новых и деактивированных референтов.
        # Защищён блокировкой — _sync_database_state() вызывается из главного потока,
        # но в будущем может вызываться из отдельного потока-супервизора.
        self._watched_lock = threading.Lock()
        self._referent_path_registry: Dict[int, str] = {}

        # PROMPT-66: relationship-level outbound watch registries (dedup by path).
        self._watched_relationship_ids: set = set()
        self._relationship_id_to_watch_path: Dict[int, str] = {}
        self._relationship_referent_id: Dict[int, int] = {}
        self._watch_path_relationship_ids: Dict[str, set] = {}
        # Paths where a relationship-level Observer watch was scheduled (not
        # referent-covered collisions).
        self._relationship_observer_paths: set = set()

        # Файлы, уже находящиеся в SMTP-очереди либо обрабатываемые SMTP-воркером.
        # Используется для защиты от дублей при watchdog-событиях и периодическом
        # backlog-rescan.
        self._queued_outgoing_files: set = set()
        self._queued_files_lock = threading.Lock()

        # Защита от двойного вызова _shutdown()
        self._shutdown_lock = threading.Lock()
        self._is_shutdown = False
        # Monotonic instant of first stop signal (ACC-102 measurement).
        self._shutdown_signaled_mono: Optional[float] = None
        self._shutdown_deadline_mono: Optional[float] = None
        # Регистрация сигналов POSIX для graceful shutdown
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

        # Регистрация SIGUSR1 для переоткрытия лог-файла после ротации logrotate.
        # Стандартный механизм: logrotate переименовывает файл, создаёт новый,
        # затем посылает SIGUSR1 — демон переоткрывает дескриптор на новый файл.
        signal.signal(signal.SIGUSR1, self._handle_log_reopen)

    def _run_temp_cleanup_pass(self) -> None:
        """NFR-10: remove stale files in TEMP_DIR; updates last-cleanup timestamp."""
        cleanup_stale_temp_files(TEMP_DIR)
        self._last_temp_cleanup_at = _temp_cleanup_time_fn()

    def _maybe_run_hourly_temp_cleanup(self) -> None:
        now = _temp_cleanup_time_fn()
        if now - self._last_temp_cleanup_at < TEMP_CLEANUP_INTERVAL_SEC:
            return
        self._run_temp_cleanup_pass()

    def start(self) -> None:
        """Запускает все компоненты демона и входит в главный цикл супервизора."""
        logger.info("Initializing ProxyDaemon components...")
        self._run_temp_cleanup_pass()
        # Шаг 1: Запускаем пулы воркеров
        self._imap_pool.start()
        self._smtp_pool.start()
        # Шаг 2: Запускаем планировщик IMAP
        self._imap_poller.start()
        # Шаг 3: watchdog per referent effective watch mode (PROMPT-73)
        self._observer = Observer()
        referent_load_deferred = False
        try:
            referents = self._load_referents()
        except SupervisorQueryFailed as exc:
            logger.warning(
                'Startup: referent list unavailable (%s); watches deferred', exc
            )
            referents = []
            referent_load_deferred = True
        if not referents and not referent_load_deferred:
            logger.warning("No active referents found in database.")
        for ref in referents:
            if self._stop_event.is_set() or self._past_shutdown_deadline():
                break
            self._register_watches_for_referent(ref)
        if self._watched_relationship_ids and not self._observer_started:
            self._observer.start()
            self._observer_started = True
            logger.info("Watchdog file system observer started")
        logger.info(
            f"ProxyDaemon operational: "
            f"{IMAP_WORKER_COUNT} IMAP workers, "
            f"{SMTP_WORKER_COUNT} SMTP workers, "
            f"OUTBOUND_WATCH_MODE={OUTBOUND_WATCH_MODE.value}, "
            f"{len(self._watch_path_relationship_ids)} relationship maildir paths"
        )
        # Главный цикл супервизора: синхронизирует список референтов с БД
        while not self._stop_event.is_set():
            if self._past_shutdown_deadline():
                break
            self._maybe_run_hourly_temp_cleanup()
            try:
                self._sync_database_state()
            except Exception as e:
                log_db_loop_error(
                    logger.error,
                    'supervisor_sync',
                    'Supervisor sync error: %s',
                    e,
                )
            for _ in range(SUPERVISOR_SYNC_INTERVAL_SEC):
                if self._stop_event.is_set() or self._past_shutdown_deadline():
                    break
                time.sleep(1)
    def _register_watches_for_referent(self, ref: Dict[str, Any]) -> None:
        """Register relationship-level outbound watches for one referent."""
        ref_id = int(ref['id'])
        if not daemon_supervisor_sql_permitted(self):
            return
        cap = daemon_supervisor_statement_cap(self)
        try:
            targets = (
                self._mail_handler._relationship_lookup.list_watch_targets_for_referent(
                    ref_id,
                    max_statement_time=cap,
                )
            )
        except SupervisorQueryFailed as exc:
            logger.warning(
                'Register watches skipped for referent %s (%s)', ref_id, exc
            )
            return
        for target in targets:
            self._setup_watchdog_for_relationship(target)
            self._scan_existing_outgoing_for_relationship(target)
        self._watch_registered_referent_ids.add(ref_id)

    def _referent_handler_data(self, referent_id: int) -> Dict[str, Any]:
        """Minimal referent row for Maildir handlers (id + username).

        local_inbox / local_outbox may be present as legacy nullable fields but
        must not be used for relationship routing or disposal notify addresses.
        """
        data: Dict[str, Any] = {'id': int(referent_id)}
        if not daemon_supervisor_sql_permitted(self):
            return data
        conn = None
        cursor = None
        cap = daemon_supervisor_statement_cap(self)
        try:
            conn = self._db.get_connection()
            cursor = conn.cursor(dictionary=True)
            base_sql = (
                f'SELECT {_REFERENT_ROW_COLUMNS} FROM referents WHERE id = %s'
            )
            sql = format_set_statement_select(base_sql, cap)
            cursor.execute(sql, (int(referent_id),))
            row = cursor.fetchone()
            if row:
                data.update(dict(row))
        except mysql.connector.Error as exc:
            rollback_connection_quietly(conn)
            if is_mariadb_statement_timeout(exc):
                logger.warning(
                    'Supervisor referent handler data hit max_statement_time '
                    '(%ss, referent_id=%s)',
                    cap,
                    referent_id,
                )
            elif not daemon_supervisor_db_abort_no_retry(self, exc):
                logger.error(
                    'Failed to load referent %s for handler data: %s',
                    referent_id,
                    exc,
                )
        except Exception as exc:
            logger.error(
                'Failed to load referent %s for handler data: %s',
                referent_id,
                exc,
            )
        finally:
            if cursor is not None:
                cursor.close()
            if conn is not None:
                conn.close()
        return data

    def _referent_allows_relationship_watch(self, referent_id: int) -> bool:
        return int(referent_id) in self._watch_registered_referent_ids

    def _validate_relationship_maildir_for_watch(
        self, maildir: str, relationship_id: int
    ) -> Optional[Path]:
        """
        Verify local_client_maildir exists and is usable by the daemon user.
        Never auto-creates paths (client data isolation).
        """
        base = Path(maildir)
        if not base.exists():
            logger.error(
                'OUTBOUND_WATCH: local_client_maildir does not exist for '
                'relationship %s: %s — skipped',
                relationship_id,
                maildir,
            )
            return None
        if not base.is_dir():
            logger.error(
                'OUTBOUND_WATCH: local_client_maildir is not a directory for '
                'relationship %s: %s — skipped',
                relationship_id,
                maildir,
            )
            return None
        if not os.access(str(base), os.R_OK | os.W_OK):
            logger.error(
                'OUTBOUND_WATCH: local_client_maildir not readable/writable for '
                'relationship %s: %s — skipped',
                relationship_id,
                maildir,
            )
            return None
        maildir_new = base / 'new'
        if not maildir_new.exists():
            logger.error(
                'OUTBOUND_WATCH: Maildir/new does not exist for relationship %s: '
                '%s — skipped (not auto-created)',
                relationship_id,
                maildir_new,
            )
            return None
        if not maildir_new.is_dir():
            logger.error(
                'OUTBOUND_WATCH: Maildir/new is not a directory for relationship '
                '%s: %s — skipped',
                relationship_id,
                maildir_new,
            )
            return None
        if not os.access(str(maildir_new), os.R_OK | os.W_OK):
            logger.error(
                'OUTBOUND_WATCH: Maildir/new not readable/writable for relationship '
                '%s: %s — skipped',
                relationship_id,
                maildir_new,
            )
            return None
        return maildir_new

    def _ensure_observer_started(self) -> None:
        if not self._observer_started and self._observer is not None:
            self._observer.start()
            self._observer_started = True
            logger.info("Watchdog file system observer started (lazy)")

    def _referent_id_for_watch_path(self, path_str: str) -> Optional[int]:
        """Return referent_id if path_str is a registered referent outbox/new."""
        for ref_id, reg_path in self._referent_path_registry.items():
            if reg_path == path_str:
                return int(ref_id)
        return None

    def _register_relationship_watch_coverage(
        self,
        relationship_id: int,
        path_str: str,
        *,
        observer_scheduled: bool,
        referent_id: int,
    ) -> None:
        with self._watched_lock:
            self._watched_relationship_ids.add(relationship_id)
            self._relationship_id_to_watch_path[relationship_id] = path_str
            self._relationship_referent_id[relationship_id] = int(referent_id)
            self._watch_path_relationship_ids.setdefault(path_str, set()).add(
                relationship_id
            )
            if observer_scheduled:
                self._relationship_observer_paths.add(path_str)

    def _setup_watchdog_for_relationship(self, target: Dict[str, Any]) -> None:
        """Register watchdog on local_client_maildir/new (deduped by path)."""
        rel = target['relationship']
        relationship_id = int(rel['relationship_id'])
        referent_id = int(rel['referent_id'])
        maildir_new = self._validate_relationship_maildir_for_watch(
            target['local_client_maildir'], relationship_id
        )
        if maildir_new is None:
            return

        path_str = str(maildir_new)
        with self._watched_lock:
            if relationship_id in self._watched_relationship_ids:
                return
            if path_str in self._watch_path_relationship_ids:
                self._watch_path_relationship_ids[path_str].add(relationship_id)
                self._watched_relationship_ids.add(relationship_id)
                self._relationship_id_to_watch_path[relationship_id] = path_str
                self._relationship_referent_id[relationship_id] = referent_id
                logger.info(
                    'Watchdog relationship %s shares existing path: %s',
                    relationship_id,
                    path_str,
                )
                return

        referent_id_for_path = self._referent_id_for_watch_path(path_str)
        if referent_id_for_path is not None:
            logger.warning(
                'OUTBOUND_WATCH: relationship %s local_client_maildir/new equals '
                'referent %s local_outbox/new (%s) — not registering duplicate '
                'Observer watch; covered by referent-level handler',
                relationship_id,
                referent_id_for_path,
                path_str,
            )
            self._register_relationship_watch_coverage(
                relationship_id, path_str, observer_scheduled=False, referent_id=referent_id
            )
            return

        referent_data = self._referent_handler_data(referent_id)
        handler = MaildirHandler(
            referent_data,
            self._smtp_task_queue,
            self._db,
            self,
            self._mail_handler._relationship_lookup,
            watch_source='relationship',
            relationship_id=relationship_id,
        )
        self._observer.schedule(handler, path=path_str, recursive=False)
        self._ensure_observer_started()
        self._register_relationship_watch_coverage(
            relationship_id, path_str, observer_scheduled=True, referent_id=referent_id
        )

        logger.info(
            'Watchdog configured for relationship %s: %s',
            relationship_id,
            path_str,
        )


    def _enqueue_outbound_file(
        self,
        *,
        referent_data: Dict[str, Any],
        file_path: Path,
        relationship_lookup: RelationshipLookup,
        smtp_queue: queue.Queue,
        source: str,
        relationship_id: Optional[int] = None,
    ) -> None:
        """Parse outbound message, plan account routing, enqueue SmtpTask if allowed.

        When relationship_id is set (watchdog/backlog on local_client_maildir),
        the relationship comes from the directory and OUT-2 From/To pair is
        checked. Pair mismatch leaves the file in place (no journal/notify/unlink).
        """
        if self._stop_event.is_set():
            return
        try:
            from email.parser import BytesHeaderParser

            with open(file_path, 'rb') as f:
                msg = BytesHeaderParser().parse(f)
        except Exception as e:
            logger.error(f"Failed to parse headers from {file_path.name}: {e}")
            return

        to_header = msg.get('To', '')
        cc_header = msg.get('Cc', '')
        all_rcpts = email.utils.getaddresses([to_header, cc_header])
        recipients = [addr for _, addr in all_rcpts if addr]
        from_address = extract_outbound_identity_from_message(msg)
        to_addresses = extract_header_email_addresses(msg, 'To')

        if relationship_id is not None:
            try:
                classified = relationship_lookup.classify_outbound_by_id(
                    int(relationship_id)
                )
            except Exception as exc:
                logger.warning(
                    '[OUTBOUND_ROUTING] %s referent=%s file=%s '
                    'relationship_id=%s lookup_error=%s — not enqueued (retryable)',
                    source,
                    referent_data['id'],
                    file_path.name,
                    relationship_id,
                    exc,
                )
                return

            if classified.status == STATUS_INACTIVE:
                self._mail_handler._log_left_in_place_inactive(
                    direction='outbound',
                    relationship_id=classified.relationship_id,
                    referent=referent_data['id'],
                    file=file_path.name,
                )
                return

            if classified.status == STATUS_NO_MATCH or classified.dto is None:
                logger.warning(
                    '[OUTBOUND_ROUTING] %s referent=%s file=%s '
                    'relationship_id=%s missing or incomplete — leave in place',
                    source,
                    referent_data['id'],
                    file_path.name,
                    relationship_id,
                )
                return

            dto = classified.dto
            if not outbound_local_pair_matches(
                local_referent_email=dto.local_referent_email,
                local_client_email=dto.local_client_email,
                from_address=from_address,
                to_addresses=to_addresses,
            ):
                self._mail_handler._log_outbound_pair_mismatch(
                    relationship_id=int(dto.relationship_id),
                    file_path=file_path,
                    from_address=from_address,
                    to_addresses=to_addresses,
                    expected_from=dto.local_referent_email,
                    expected_to=dto.local_client_email,
                )
                return

            account = account_dict_from_relationship(dto)
            logger.info(
                '[OUTBOUND_ROUTING] relationship_live referent=%s file=%s '
                'from=%s relationship_id=%s external_account_id=%s',
                referent_data['id'],
                file_path.name,
                from_address or '(empty)',
                dto.relationship_id,
                dto.external_account_id,
            )
            task = SmtpTask(
                referent_data=referent_data,
                account=account,
                recipients=recipients or [dto.external_client_email],
                file_path=file_path,
                relationship_id=int(dto.relationship_id),
            )
            if not self._reserve_outgoing_file(file_path):
                return
            try:
                smtp_queue.put_nowait(task)
            except queue.Full:
                self._release_outgoing_file(file_path)
                logger.warning(
                    f"SMTP task queue full, file {file_path.name} "
                    f"will be picked up on next scan cycle"
                )
            return

        # Quarantined referent-level path: historical From==local_client_email
        # lookup (DEV-1). Relationship watches always pass relationship_id.
        if not recipients:
            logger.warning(f"No recipients in {file_path.name}, skipping")
            return

        plan = plan_outbound_delivery(
            classify_outbound=relationship_lookup.classify_outbound,
            from_address=from_address,
        )

        if plan.lookup_error:
            logger.warning(
                '[OUTBOUND_ROUTING] %s referent=%s file=%s identity=%s '
                'lookup_error=%s — not enqueued (retryable)',
                source,
                referent_data['id'],
                file_path.name,
                plan.outbound_identity or '(empty)',
                plan.lookup_error,
            )
            return

        if plan.skip_reason == SKIP_RELATIONSHIP_INACTIVE:
            self._mail_handler._log_left_in_place_inactive(
                direction='outbound',
                relationship_id=plan.relationship_id,
                referent=referent_data['id'],
                file=file_path.name,
            )
            return

        if plan.skip_reason == SKIP_NO_RELATIONSHIP:
            reason = disposal_reason_for_skip(plan.skip_reason)
            assert reason is not None
            logger.info(
                '[MAIL_DISPOSAL] outbound dispose reason=%s referent=%s file=%s',
                reason,
                referent_data['id'],
                file_path.name,
            )
            received_at = utc_now_naive()
            try:
                mtime = datetime.fromtimestamp(
                    file_path.stat().st_mtime, tz=timezone.utc
                ).replace(tzinfo=None, microsecond=0)
                received_at = mtime
            except Exception:
                pass
            source_message_id = None
            try:
                source_message_id = str(msg.get('Message-ID') or '') or None
            except Exception:
                pass
            try:
                journal_id = journal_disposed(
                    self._mail_handler._passage_journal,
                    direction=DIRECTION_OUTBOUND,
                    disposal_reason=reason,
                    referent_name=plan.referent_name
                    or referent_data.get('username'),
                    client_name=plan.client_name,
                    local_mailbox=plan.local_mailbox or plan.outbound_identity,
                    external_mailbox=plan.external_mailbox,
                    received_at=received_at,
                    source_message_id=source_message_id,
                )
            except Exception as exc:
                logger.error(
                    '[MAIL_DISPOSAL] journal write failed — not deleting file: %s',
                    exc,
                )
                return
            # Relationship-local notify only (plan.local_mailbox = local_referent_email).
            notify_to = plan.local_mailbox
            maybe_notify_outbound_disposal(
                self._mail_handler._passage_journal,
                journal_id,
                direction=DIRECTION_OUTBOUND,
                referent_name=plan.referent_name or referent_data.get('username'),
                client_name=plan.client_name,
                notify_to=notify_to,
                mail_from=notify_to,
                received_at=received_at,
                smtp_host=LOCAL_SMTP_HOST,
                smtp_port=LOCAL_SMTP_PORT,
            )
            unlink_maildir_file(file_path)
            return

        if plan.account is None:
            logger.warning(
                '[OUTBOUND_ROUTING] %s referent=%s file=%s identity=%s '
                'reason=%s — not enqueued (retryable)',
                source,
                referent_data['id'],
                file_path.name,
                plan.outbound_identity or '(empty)',
                plan.skip_reason or 'no_account',
            )
            return

        logger.info(
            '[OUTBOUND_ROUTING] relationship_live referent=%s file=%s '
            'identity=%s relationship_id=%s external_account_id=%s',
            referent_data['id'],
            file_path.name,
            plan.outbound_identity,
            plan.relationship_id,
            plan.external_account_id,
        )

        task = SmtpTask(
            referent_data=referent_data,
            account=plan.account,
            recipients=recipients,
            file_path=file_path,
            relationship_id=plan.relationship_id,
        )

        if not self._reserve_outgoing_file(file_path):
            return

        try:
            smtp_queue.put_nowait(task)
        except queue.Full:
            self._release_outgoing_file(file_path)
            logger.warning(
                f"SMTP task queue full, file {file_path.name} "
                f"will be picked up on next scan cycle"
            )

    def _reserve_outgoing_file(self, file_path: Path) -> bool:
        """
        Атомарно резервирует файл для постановки в SMTP-очередь.
        Возвращает False, если файл уже находится в очереди или обработке.
        """
        key = str(file_path.resolve())
        with self._queued_files_lock:
            if key in self._queued_outgoing_files:
                return False
            self._queued_outgoing_files.add(key)
            return True

    def _release_outgoing_file(self, file_path: Path) -> None:
        """Удаляет файл из реестра очереди/обработки."""
        key = str(file_path.resolve())
        with self._queued_files_lock:
            self._queued_outgoing_files.discard(key)

    def _scan_existing_outgoing(self, ref: Dict[str, Any]) -> None:
        """
        Quarantined: referent-level local_outbox backlog scan.

        Outbound watch uses relationship-local local_client_maildir via
        _scan_existing_outgoing_for_relationship / _register_watches_for_referent.
        Do not revive shared referent outbox watching.
        """
        logger.error(
            'Quarantined _scan_existing_outgoing invoked for referent=%s — '
            'ignored (use relationship local_client_maildir backlog)',
            ref.get('id'),
        )
        return

    def _scan_existing_outgoing_for_relationship(
        self, target: Dict[str, Any]
    ) -> None:
        """Backlog scan for relationship-level local_client_maildir/new."""
        rel = target['relationship']
        relationship_id = int(rel['relationship_id'])
        referent_id = int(rel['referent_id'])
        maildir_new = self._validate_relationship_maildir_for_watch(
            target['local_client_maildir'], relationship_id
        )
        if maildir_new is None:
            return
        try:
            files = [f for f in maildir_new.iterdir() if f.is_file()]
            if not files:
                return
            logger.info(
                'Found %s backlog files for relationship %s',
                len(files),
                relationship_id,
            )
            referent_data = {'id': referent_id}
            for f in files:
                if self._stop_event.is_set():
                    break
                try:
                    self._enqueue_outbound_file(
                        referent_data=referent_data,
                        file_path=f,
                        relationship_lookup=self._mail_handler._relationship_lookup,
                        smtp_queue=self._smtp_task_queue,
                        source='backlog_relationship',
                        relationship_id=relationship_id,
                    )
                except queue.Full:
                    logger.warning(
                        'SMTP queue full during relationship backlog scan, '
                        'will retry later: %s',
                        f.name,
                    )
                except Exception as e:
                    logger.error(
                        'Error processing relationship backlog file %s: %s',
                        f.name,
                        e,
                    )
        except Exception as e:
            logger.error(
                'Error scanning relationship backlog for %s: %s',
                relationship_id,
                e,
            )

    def _load_referents(self) -> List[Dict[str, Any]]:
        """Загружает список активных референтов из БД."""
        if not daemon_supervisor_sql_permitted(self):
            return []
        conn = None
        cursor = None
        cap = daemon_supervisor_statement_cap(self)
        try:
            conn = self._db.get_connection()
            cursor = conn.cursor(dictionary=True)
            base_sql = (
                f'SELECT {_REFERENT_ROW_COLUMNS} '
                'FROM referents WHERE active = 1'
            )
            sql = format_set_statement_select(base_sql, cap)
            cursor.execute(sql)
            return cursor.fetchall()
        except mysql.connector.Error as exc:
            rollback_connection_quietly(conn)
            if is_mariadb_statement_timeout(exc):
                logger.warning(
                    'Supervisor referent list hit max_statement_time (%ss)',
                    cap,
                )
                raise SupervisorQueryFailed(
                    'supervisor referent list max_statement_time'
                ) from exc
            if daemon_supervisor_db_abort_no_retry(self, exc):
                raise SupervisorQueryFailed(
                    'supervisor referent list aborted during shutdown'
                ) from exc
            if isinstance(exc, DatabaseUnavailable):
                log_db_loop_error(
                    logger.warning,
                    'supervisor_referents_unavailable',
                    'Failed to load referents: MariaDB unavailable: %s',
                    exc,
                )
            else:
                log_db_loop_error(
                    logger.error,
                    'supervisor_referents',
                    'Failed to load referents: %s',
                    exc,
                )
            raise SupervisorQueryFailed('supervisor referent list failed') from exc
        except SupervisorQueryFailed:
            raise
        except Exception as e:
            log_db_loop_error(
                logger.error,
                'supervisor_referents_exc',
                'Failed to load referents: %s',
                e,
            )
            raise SupervisorQueryFailed('supervisor referent list failed') from e
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()
    def _sync_database_state(self) -> None:
        """
        Периодическая синхронизация конфигурации демона с актуальным состоянием БД.
        Вызывается раз в 60 секунд из главного цикла start().

        Логика:
        - Новые активные референты: добавляем watchdog, сканируем backlog.
        - Деактивированные референты: останавливаем watchdog (задачи уже
          в очереди пулов — они будут обработаны, новые не поступят).
        - Пулы воркеров не пересоздаются — они обслуживают общие очереди задач
          и не зависят от количества референтов.
        """
        if not daemon_supervisor_sql_permitted(self):
            return
        try:
            current_refs = self._load_referents()
        except SupervisorQueryFailed as exc:
            logger.warning(
                'Sync skipped: referent list unavailable (%s)', exc
            )
            return
        if self._stop_event.is_set():
            return
        current_ids = {int(r['id']) for r in current_refs}
        current_refs_by_id = {int(r['id']): r for r in current_refs}

        registered = set(self._watch_registered_referent_ids)
        new_ref_ids = current_ids - registered
        for ref_id in new_ref_ids:
            if self._stop_event.is_set():
                break
            ref = current_refs_by_id[ref_id]
            logger.info(
                f"Sync: new active referent detected (ID={ref_id}, "
                f"username={ref['username']}), registering watches"
            )
            self._register_watches_for_referent(ref)

        removed_ref_ids = registered - current_ids
        for ref_id in removed_ref_ids:
            if self._stop_event.is_set():
                break
            logger.info(
                f"Sync: referent ID={ref_id} is no longer active, "
                f"removing relationship watches"
            )
            self._unschedule_watches_for_referent(ref_id)
            self._watch_registered_referent_ids.discard(ref_id)

        if new_ref_ids or removed_ref_ids:
            logger.info(
                f"Sync complete: +{len(new_ref_ids)} referents added, "
                f"-{len(removed_ref_ids)} referents removed, "
                f"{len(current_ids)} total active referents"
            )

        if self._stop_event.is_set():
            return
        self._sync_relationship_watches()
    def _unschedule_watches_for_referent(self, referent_id: int) -> None:
        """Remove all relationship-level watches owned by a referent."""
        rel_ids = [
            rid
            for rid, ref_id in self._relationship_referent_id.items()
            if ref_id == int(referent_id)
        ]
        for relationship_id in rel_ids:
            self._unschedule_watchdog_for_relationship(relationship_id)

    def _unschedule_watchdog_for_referent(self, referent_id: int) -> None:
        """Legacy hook: referent outbox watches removed in PROMPT-79.1."""
        self._unschedule_watches_for_referent(referent_id)
        self._referent_path_registry.pop(referent_id, None)

    def _sync_relationship_watches(self) -> None:
        """Reconcile relationship watches for all active referents."""
        if not daemon_supervisor_sql_permitted(self):
            return
        try:
            active_refs = self._load_referents()
        except SupervisorQueryFailed as exc:
            logger.warning(
                'Relationship sync skipped: referent list unavailable (%s)', exc
            )
            return
        targets: List[Dict[str, Any]] = []
        failed_referent_ids: set = set()
        for ref in active_refs:
            if not daemon_supervisor_sql_permitted(self):
                # Shutdown path: do not reconcile partial listings (NFR-9).
                return
            ref_id = int(ref['id'])
            cap = daemon_supervisor_statement_cap(self)
            try:
                targets.extend(
                    self._mail_handler._relationship_lookup.list_watch_targets_for_referent(
                        ref_id,
                        max_statement_time=cap,
                    )
                )
            except SupervisorQueryFailed as exc:
                failed_referent_ids.add(ref_id)
                logger.warning(
                    'Relationship sync skipped for referent %s (%s)',
                    ref_id,
                    exc,
                )
        current_by_id = {
            int(t['relationship']['relationship_id']): t for t in targets
        }
        current_ids = set(current_by_id.keys())

        with self._watched_lock:
            watched_snapshot = set(self._watched_relationship_ids)

        new_ids = current_ids - watched_snapshot
        for relationship_id in new_ids:
            if self._stop_event.is_set():
                break
            target = current_by_id[relationship_id]
            logger.info(
                'Sync: new valid relationship detected (ID=%s), '
                'adding relationship watchdog',
                relationship_id,
            )
            self._setup_watchdog_for_relationship(target)
            self._scan_existing_outgoing_for_relationship(target)

        removed_ids = watched_snapshot - current_ids
        for relationship_id in removed_ids:
            if self._stop_event.is_set():
                break
            owner_ref = self._relationship_referent_id.get(relationship_id)
            if owner_ref is not None and int(owner_ref) in failed_referent_ids:
                continue
            logger.info(
                'Sync: relationship ID=%s no longer valid, '
                'removing from relationship watchdog',
                relationship_id,
            )
            self._unschedule_watchdog_for_relationship(relationship_id)

        for relationship_id in current_ids & watched_snapshot:
            if self._stop_event.is_set():
                break
            target = current_by_id[relationship_id]
            maildir_new = self._validate_relationship_maildir_for_watch(
                target['local_client_maildir'], relationship_id
            )
            if maildir_new is None:
                continue
            expected_path = str(maildir_new)
            current_path = self._relationship_id_to_watch_path.get(relationship_id)
            if current_path and current_path != expected_path:
                logger.info(
                    'Sync: relationship %s maildir path changed %s -> %s, '
                    're-registering watchdog',
                    relationship_id,
                    current_path,
                    expected_path,
                )
                self._unschedule_watchdog_for_relationship(relationship_id)
                self._setup_watchdog_for_relationship(target)

        for relationship_id in current_ids:
            if self._stop_event.is_set():
                break
            self._scan_existing_outgoing_for_relationship(
                current_by_id[relationship_id]
            )

        if new_ids or removed_ids:
            logger.info(
                'Sync complete: +%s relationships added, -%s relationships removed, '
                '%s total valid relationship watches',
                len(new_ids),
                len(removed_ids),
                len(current_ids),
            )

    def _unschedule_watchdog_for_relationship(self, relationship_id: int) -> None:
        """Remove relationship from path registry; unschedule watch if path unused."""
        path_str = self._relationship_id_to_watch_path.pop(relationship_id, None)
        with self._watched_lock:
            self._watched_relationship_ids.discard(relationship_id)
            self._relationship_referent_id.pop(relationship_id, None)
            if not path_str:
                return
            rel_ids = self._watch_path_relationship_ids.get(path_str)
            if rel_ids is not None:
                rel_ids.discard(relationship_id)
                if rel_ids:
                    return
                self._watch_path_relationship_ids.pop(path_str, None)

        if (
            not self._observer
            or not path_str
            or path_str not in self._relationship_observer_paths
        ):
            return
        try:
            for emitter in list(self._observer.emitters):
                if str(emitter.watch.path) == path_str:
                    self._observer.unschedule(emitter.watch)
                    self._relationship_observer_paths.discard(path_str)
                    logger.info(
                        'Watchdog unscheduled for relationship path %s '
                        '(relationship %s removed)',
                        path_str,
                        relationship_id,
                    )
                    break
        except Exception as e:
            logger.error(
                'Error unscheduling relationship watchdog for %s: %s',
                relationship_id,
                e,
            )

    def _supervisor_sql_permitted(self) -> bool:
        """False after stop signal — do not start new supervisor DB statements."""
        return daemon_supervisor_sql_permitted(self)

    def _supervisor_max_statement_seconds(self) -> float:
        return daemon_supervisor_statement_cap(self)

    def _supervisor_db_abort_no_retry(self, exc: BaseException) -> bool:
        return daemon_supervisor_db_abort_no_retry(self, exc)

    def _initiate_shutdown_schedule(self) -> float:
        """
        Arm first-signal deadline without locks or logging (signal-safe).

        Idempotent: repeated signals keep the earliest timestamp/deadline.
        """
        now = time.monotonic()
        if self._shutdown_signaled_mono is None:
            self._shutdown_signaled_mono = now
        if self._shutdown_deadline_mono is None:
            self._shutdown_deadline_mono = now + SHUTDOWN_BUDGET_SEC
        self._stop_event.set()
        return self._shutdown_deadline_mono

    def _ensure_shutdown_deadline(self) -> float:
        """Deadline for _shutdown() when no signal was received (exception path)."""
        if self._shutdown_deadline_mono is None:
            self._shutdown_deadline_mono = (
                time.monotonic() + SHUTDOWN_BUDGET_SEC
            )
        return self._shutdown_deadline_mono

    def _past_shutdown_deadline(self) -> bool:
        deadline = self._shutdown_deadline_mono
        if deadline is None:
            return False
        return time.monotonic() >= deadline

    def _handle_signal(self, signum, frame) -> None:
        """Обработчик POSIX-сигналов — инициирует graceful shutdown."""
        self._initiate_shutdown_schedule()
        try:
            logger.info(
                f"Received signal {signum}, initiating graceful shutdown..."
            )
        except Exception:
            pass

    def _handle_log_reopen(self, signum, frame) -> None:
        """
        Обработчик SIGUSR1: переоткрывает все файловые обработчики логгера.
        Вызывается logrotate после ротации лог-файлов.
        Операция атомарна с точки зрения Python logging — записи не теряются.
        """
        logger.info("SIGUSR1 received: reopening log file handlers after logrotate")

        root_logger = logging.getLogger()

        for handler in root_logger.handlers[:]:
            # Переоткрываем только файловые обработчики
            if isinstance(handler, logging.FileHandler):
                try:
                    # Закрываем старый дескриптор (указывает на переименованный файл)
                    handler.close()
                    # Открываем новый дескриптор (указывает на свежесозданный файл)
                    handler.stream = open(handler.baseFilename, handler.mode)
                    logger.info(
                        f"Log file handler reopened: {handler.baseFilename}"
                    )
                except Exception as e:
                    # Логируем в stderr — основной файл может быть временно недоступен
                    import sys
                    print(
                        f"ERROR: failed to reopen log handler "
                        f"{handler.baseFilename}: {e}",
                        file=sys.stderr
                    )

    def _ensure_temp_dir(self) -> None:
        """Создаёт директорию временных файлов с правами 0700."""
        temp_path = Path(TEMP_DIR)
        temp_path.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(TEMP_DIR, 0o700)

    def _shutdown(self) -> None:
        """
        Корректная остановка всех компонентов демона.
        Защищён от двойного вызова через _shutdown_lock.
        """
        with self._shutdown_lock:
            if self._is_shutdown:
                return
            self._is_shutdown = True
        self._stop_event.set()
        deadline = self._ensure_shutdown_deadline()
        logger.info("Graceful shutdown: stopping all components...")
        # Шаг 1: Останавливаем watchdog — прекращаем поступление новых SMTP-задач
        if self._observer:
            try:
                self._observer.stop()
                if self._observer_started:
                    observer_wait = min(
                        SHUTDOWN_OBSERVER_JOIN_SEC,
                        _shutdown_remaining_seconds(deadline),
                    )
                    if observer_wait > 0:
                        self._observer.join(timeout=observer_wait)
                logger.info("Watchdog observer stopped")
            except Exception as e:
                logger.error(f"Error stopping watchdog: {e}")
        # Шаг 2: IMAP poller — прекращаем постановку новых IMAP-задач в очередь
        poller_wait = _shutdown_remaining_seconds(deadline)
        if poller_wait > 0 and self._imap_poller.is_alive():
            self._imap_poller.join(timeout=poller_wait)
        # Шаг 3: Ожидаем завершения активных воркеров (единый дедлайн, DMN-5)
        all_workers = self._imap_pool._workers + self._smtp_pool._workers
        _join_threads_until_deadline(all_workers, deadline, "IMAP+SMTP worker pools")
        logger.info("ProxyDaemon shutdown complete")
def write_pid_file(path: str = PID_FILE) -> None:
    """Best-effort PID file for panel monitor (no shell). Failures are logged only."""
    try:
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, mode=0o755, exist_ok=True)
        with open(path, 'w', encoding='ascii') as fh:
            fh.write(str(os.getpid()) + '\n')
        try:
            os.chmod(path, 0o644)
        except OSError:
            pass
        logger.info(f"Wrote pid file {path}")
    except OSError as e:
        logger.warning(f"Could not write pid file {path}: {e}")


def acquire_single_instance_lock(lock_path: str = LOCK_FILE) -> int:
    """Take a non-blocking exclusive flock on lock_path; keep the fd open for process life."""
    global _instance_lock_fd
    directory = os.path.dirname(lock_path)
    if directory:
        try:
            os.makedirs(directory, mode=0o755, exist_ok=True)
        except OSError as e:
            logger.critical(
                "Cannot create runtime directory %s for instance lock %s: %s",
                directory,
                lock_path,
                e,
            )
            sys.exit(1)
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as e:
        logger.critical(
            "Cannot open instance lock file %s: %s",
            lock_path,
            e,
        )
        sys.exit(1)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        os.close(fd)
        if e.errno in (errno.EAGAIN, errno.EACCES):
            logger.error(
                "Another mail-proxy daemon instance is already running "
                "(instance lock held): %s",
                lock_path,
            )
            sys.exit(EXIT_LOCK_HELD)
        logger.critical(
            "Cannot acquire instance lock on %s: %s",
            lock_path,
            e,
        )
        sys.exit(1)
    _instance_lock_fd = fd
    return fd


def remove_pid_file(path: str = PID_FILE) -> None:
    """Remove PID file if it belongs to this process."""
    try:
        if not os.path.isfile(path):
            return
        with open(path, 'r', encoding='ascii') as fh:
            raw = fh.read().strip()
        if raw.isdigit() and int(raw) == os.getpid():
            os.unlink(path)
    except OSError as e:
        logger.warning(f"Could not remove pid file {path}: {e}")


# Главная точка входа в приложение
def main():
    global MAILDIR_BASE
    setup_logging()
    emit_pending_configuration_warnings(logger)
    try:
        MAILDIR_BASE = resolve_maildir_base(MAIL_STORE_CONF_FILE, logger=logger)
    except ValueError as exc:
        logger.critical('%s', exc)
        sys.exit(1)
    logger.info('MAILDIR_BASE=%s (from %s)', MAILDIR_BASE, MAIL_STORE_CONF_FILE)
    logger.info("=" * 60)
    logger.info("DELTA-transit mail-proxy-daemon service starting")
    logger.info(
        "INBOUND_ROUTING_MODE=%s OUTBOUND_ROUTING_MODE=%s OUTBOUND_WATCH_MODE=%s",
        INBOUND_ROUTING_MODE.value,
        OUTBOUND_ROUTING_MODE.value,
        OUTBOUND_WATCH_MODE.value,
    )
    logger.info("=" * 60)
    acquire_single_instance_lock()
    daemon = None
    write_pid_file()
    try:
        daemon = ProxyDaemon()
        daemon.start()
    except Exception as e:
        logger.critical(f"Fatal crash inside daemon runtime execution branch: {e}", exc_info=True)
        sys.exit(1)
    finally:
        # _shutdown() вызывается гарантированно — как при нормальном завершении
        # (SIGTERM/SIGINT → _stop_event → выход из while → finally),
        # так и при аварийном (исключение в start()).
        # Внутренний _shutdown_lock исключает двойной вызов.
        if daemon:
            daemon._shutdown()
        remove_pid_file()
if __name__ == '__main__':
    main()