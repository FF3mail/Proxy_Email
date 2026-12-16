"""SEC-7: daemon verifies TLS certificates for external IMAP in implicit SSL mode."""
from __future__ import annotations

import importlib.util
import logging
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_REPO = Path(__file__).resolve().parent.parent  # pragma: allowlist secret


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
        'mail_proxy_daemon_sec7',
        str(_REPO / 'mail-proxy-daemon.py'),
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _ssl_account(*, encryption: str, host: str = 'imap.example.test', port: int = 993) -> dict:
    return {
        'id': 42,
        'email': 'acc@example.test',
        'imap_encryption': encryption,
        'imap_host': host,
        'imap_port': port,
        'auth_type': 'plain',
        'login': 'acc',
        'password_enc': b'',
    }


class Sec7ImapSslContextUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def setUp(self) -> None:
        self.handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        self.handler._validate_account_settings = lambda *_a, **_k: True

    def test_imap_ssl_passes_verifying_ssl_context(self) -> None:
        fake_mail = MagicMock()
        fake_mail.uid.return_value = ('OK', [b''])
        with patch.object(self.mpd.imaplib, 'IMAP4_SSL', return_value=fake_mail) as ssl_ctor, patch.object(
            self.handler, '_plain_auth_login', return_value='acc'
        ), patch.object(
            self.handler, '_plain_auth_password', return_value='pw'
        ):
            task = self.mpd.ImapTask(
                {'id': 1, 'username': 'T'},
                _ssl_account(encryption='ssl'),
            )
            self.handler.poll_external_imap(task)
        ssl_ctor.assert_called_once()
        _args, kwargs = ssl_ctor.call_args
        self.assertEqual(_args[0], 'imap.example.test')
        self.assertEqual(_args[1], 993)
        self.assertIn('timeout', kwargs)
        ctx = kwargs.get('ssl_context')
        self.assertIsNotNone(ctx, 'ssl_context must be passed to IMAP4_SSL')
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)


class Sec7ImapSslHandshakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()
        cls.openssl = shutil.which('openssl')

    def setUp(self) -> None:
        self.handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        self.handler._validate_account_settings = lambda *_a, **_k: True

    def _free_port(self) -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(('127.0.0.1', 0))
            return int(sock.getsockname()[1])

    def _wait_for_listen(self, host: str, port: int, timeout: float = 10.0) -> None:
        deadline = timeout + __import__('time').monotonic()
        while __import__('time').monotonic() < deadline:
            try:
                with socket.create_connection((host, port), timeout=0.25):
                    return
            except OSError:
                __import__('time').sleep(0.05)
        raise AssertionError(f'timed out waiting for {host}:{port}')

    @unittest.skipIf(not shutil.which('openssl'), 'openssl not available')
    def test_self_signed_imap_ssl_rejected_and_logged(self) -> None:
        port = self._free_port()
        with tempfile.TemporaryDirectory() as tmp:
            cert = Path(tmp) / 'cert.pem'
            key = Path(tmp) / 'key.pem'
            subprocess.run(
                [
                    self.openssl,
                    'req',
                    '-x509',
                    '-newkey',
                    'rsa:2048',
                    '-nodes',
                    '-keyout',
                    str(key),
                    '-out',
                    str(cert),
                    '-days',
                    '1',
                    '-subj',
                    '/CN=localhost',
                ],
                check=True,
                capture_output=True,
            )
            server = subprocess.Popen(
                [
                    self.openssl,
                    's_server',
                    '-accept',
                    str(port),
                    '-cert',
                    str(cert),
                    '-key',
                    str(key),
                    '-quiet',
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                self._wait_for_listen('127.0.0.1', port)
                task = self.mpd.ImapTask(
                    {'id': 1, 'username': 'T'},
                    _ssl_account(
                        encryption='ssl',
                        host='127.0.0.1',
                        port=port,
                    ),
                )
                with self.assertLogs('mail-proxy', level='ERROR') as logs:
                    self.handler.poll_external_imap(task)
                joined = '\n'.join(logs.output)
                self.assertIn('IMAP session exception', joined)
                self.assertIn('CERTIFICATE_VERIFY_FAILED', joined)
            finally:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()


class Sec7ImapStartTlsPlainUnchangedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def setUp(self) -> None:
        self.handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        self.handler._validate_account_settings = lambda *_a, **_k: True

    def test_starttls_still_uses_imap4_and_starttls(self) -> None:
        fake_mail = MagicMock()
        fake_mail.uid.return_value = ('OK', [b''])
        with patch.object(self.mpd.imaplib, 'IMAP4_SSL') as ssl_ctor, patch.object(
            self.mpd.imaplib, 'IMAP4', return_value=fake_mail
        ) as imap_ctor, patch.object(
            self.mpd.ssl, 'create_default_context', wraps=ssl.create_default_context
        ) as ctx_factory, patch.object(
            self.handler, '_plain_auth_login', return_value='acc'
        ), patch.object(
            self.handler, '_plain_auth_password', return_value='pw'
        ):
            task = self.mpd.ImapTask(
                {'id': 1, 'username': 'T'},
                _ssl_account(encryption='tls', port=143),
            )
            self.handler.poll_external_imap(task)
        ssl_ctor.assert_not_called()
        imap_ctor.assert_called_once()
        fake_mail.starttls.assert_called_once()
        (_args, stls_kwargs) = fake_mail.starttls.call_args
        self.assertIn('ssl_context', stls_kwargs)
        self.assertIsInstance(stls_kwargs['ssl_context'], ssl.SSLContext)
        ctx_factory.assert_called()

    def test_plain_none_still_uses_imap4_without_ssl(self) -> None:
        fake_mail = MagicMock()
        fake_mail.uid.return_value = ('OK', [b''])
        with patch.object(self.mpd.imaplib, 'IMAP4_SSL') as ssl_ctor, patch.object(
            self.mpd.imaplib, 'IMAP4', return_value=fake_mail
        ) as imap_ctor, patch.object(
            self.handler, '_plain_auth_login', return_value='acc'
        ), patch.object(
            self.handler, '_plain_auth_password', return_value='pw'
        ):
            task = self.mpd.ImapTask(
                {'id': 1, 'username': 'T'},
                _ssl_account(encryption='none', port=143),
            )
            self.handler.poll_external_imap(task)
        ssl_ctor.assert_not_called()
        imap_ctor.assert_called_once()
        fake_mail.starttls.assert_not_called()


if __name__ == '__main__':
    unittest.main()