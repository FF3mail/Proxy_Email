"""SEC-7: daemon verifies TLS for external IMAP (SSL) and SMTP (STARTTLS)."""
from __future__ import annotations

import importlib.util
import logging
from contextlib import ExitStack
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_REPO = Path(__file__).resolve().parent.parent  # pragma: allowlist secret
sys.path.insert(0, str(_REPO))

from relationship_lookup import (  # noqa: E402
    STATUS_MATCHED,
    ClientRelationshipDTO,
    RelationshipClassifyResult,
)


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


def _smtp_account(
    *,
    encryption: str,
    host: str = 'smtp.example.test',
    port: int = 587,
) -> dict:
    return {
        'id': 1,
        'email': 'acc@example.test',
        'auth_type': 'plain',
        'smtp_host': host,
        'smtp_port': port,
        'smtp_encryption': encryption,
        'username': 'acc@example.test',
        'password_enc': b'x',
    }


def _outbound_eml() -> bytes:
    lines = [
        'From: refloc1@testvps.loc',
        'To: clientloc1@testvps.loc',
        'Subject: a.zip',
        'Message-ID: <sec7-smtp@test>',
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
    return '\r\n'.join(lines).encode('utf-8')


def _matched_outbound_dto(account: dict) -> RelationshipClassifyResult:
    dto = ClientRelationshipDTO(
        relationship_id=5,
        referent_id=1,
        external_client_email='client-a@lab-a.example.test',
        local_client_email='clientloc1@testvps.loc',
        local_referent_email='refloc1@testvps.loc',
        external_account_id=1,
        external_referent_email='acc@example.test',
        local_client_maildir='/var/vmail/clientloc1/Maildir',
        account=account,
        referent={'id': 1, 'username': 'Test', 'local_inbox': 'refloc1@testvps.loc'},
    )
    return RelationshipClassifyResult(
        status=STATUS_MATCHED,
        dto=dto,
        relationship_id=5,
        referent_name='Test',
        client_name=dto.external_client_email,
        local_mailbox=dto.local_referent_email,
        external_mailbox=dto.external_client_email,
    )


def _smtp_send_patches(mpd, handler, *, smtp_ctor, smtp_ssl_ctor):
    policy = MagicMock()
    policy.is_error = False
    policy.is_invalid = False
    rebuild = MagicMock()
    rebuild.success = True
    rebuild.temp_path = None

    def _rebuild(_raw, dto, temp_dir=None):
        tmp = Path(temp_dir or tempfile.gettempdir()) / 'rebuilt.eml'
        tmp.write_bytes(b'rebuilt')
        rebuild.temp_path = tmp
        return rebuild

    return (
        patch.object(mpd, 'validate_single_archive_attachment', return_value=policy),
        patch.object(mpd, 'rebuild_outbound_message', side_effect=_rebuild),
        patch.object(mpd, 'journal_delivered', return_value=1),
        patch.object(mpd.smtplib, 'SMTP', smtp_ctor),
        patch.object(mpd.smtplib, 'SMTP_SSL', smtp_ssl_ctor),
        patch.object(handler, '_relationship_inactive_leave_in_place', return_value=False),
        patch.object(handler, '_plain_auth_login', return_value='acc'),
        patch.object(handler, '_plain_auth_password', return_value='pw'),
    )


class _StartTlsSmtpServer(threading.Thread):
    """Minimal SMTP peer that upgrades to a self-signed TLS cert after STARTTLS."""

    def __init__(self, host: str, port: int, cert: Path, key: Path) -> None:
        super().__init__(daemon=True)
        self.host = host
        self.port = port
        self.cert = cert
        self.key = key
        self.commands: list[str] = []
        self.ready = threading.Event()
        self._sock: socket.socket | None = None

    def run(self) -> None:
        tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_ctx.load_cert_chain(str(self.cert), str(self.key))
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listen_sock:
            listen_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listen_sock.bind((self.host, self.port))
            listen_sock.listen(1)
            self.ready.set()
            conn, _addr = listen_sock.accept()
            conn.settimeout(15.0)
            self._sock = conn
            self._dialog(conn, tls_ctx)

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass

    def _dialog(self, conn: socket.socket, tls_ctx: ssl.SSLContext) -> None:
        def send(data: bytes) -> None:
            conn.sendall(data)

        send(b'220 localhost ESMTP sec7-test\r\n')
        wrapped = False
        while True:
            try:
                line = conn.recv(4096)
            except OSError:
                break
            if not line:
                break
            for part in line.split(b'\r\n'):
                if not part:
                    continue
                cmd = part.decode('ascii', errors='replace')
                self.commands.append(cmd)
                upper = cmd.upper()
                if upper.startswith('EHLO') or upper.startswith('HELO'):
                    send(b'250-localhost\r\n250-STARTTLS\r\n250 SIZE 50000000\r\n')
                elif upper.startswith('STARTTLS') and not wrapped:
                    send(b'220 2.0.0 Ready to start TLS\r\n')
                    conn = tls_ctx.wrap_socket(conn, server_side=True)
                    wrapped = True
                elif upper.startswith('AUTH'):
                    send(b'235 2.7.0 Authentication successful\r\n')
                elif upper.startswith('MAIL FROM'):
                    send(b'250 2.1.0 Sender ok\r\n')
                elif upper.startswith('RCPT TO'):
                    send(b'250 2.1.5 Recipient ok\r\n')
                elif upper.startswith('DATA'):
                    send(b'354 End data with <CR><LF>.<CR><LF>\r\n')
                elif upper.startswith('QUIT'):
                    send(b'221 2.0.0 Bye\r\n')
                    break
                else:
                    send(b'502 5.5.2 Command not recognized\r\n')


class Sec7SmtpStartTlsContextUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def setUp(self) -> None:
        self.handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        self.handler._validate_account_settings = lambda *_a, **_k: True
        self.handler._relationship_lookup = MagicMock()
        account = _smtp_account(encryption='tls')
        self.handler._relationship_lookup.classify_outbound_by_id = MagicMock(
            return_value=_matched_outbound_dto(account)
        )

    def test_smtp_starttls_passes_verifying_context(self) -> None:
        fake_smtp = MagicMock()
        fake_smtp.has_extn.return_value = True
        fake_smtp.login = MagicMock()
        fake_smtp.mail.return_value = (250, b'ok')
        fake_smtp.rcpt.return_value = (250, b'ok')
        fake_smtp.docmd.return_value = (354, b'go')
        fake_smtp.getreply.return_value = (250, b'done')
        fake_smtp.sock = MagicMock()
        patches = _smtp_send_patches(
            self.mpd,
            self.handler,
            smtp_ctor=MagicMock(return_value=fake_smtp),
            smtp_ssl_ctor=MagicMock(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            with ExitStack() as stack:
                stack.enter_context(patch.object(self.mpd, 'TEMP_DIR', tmp))
                for p in patches:
                    stack.enter_context(p)
                path = Path(tmp) / 'out.eml'
                path.write_bytes(_outbound_eml())
                task = self.mpd.SmtpTask(
                    {'id': 1, 'username': 'Test'},
                    _smtp_account(encryption='tls'),
                    [],
                    path,
                    relationship_id=5,
                )
                ok = self.handler.send_via_external_smtp(task)
        self.assertTrue(ok)
        fake_smtp.starttls.assert_called_once()
        _args, kwargs = fake_smtp.starttls.call_args
        ctx = kwargs.get('context')
        self.assertIsNotNone(ctx, 'context must be passed to SMTP.starttls')
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)


class Sec7SmtpStartTlsHandshakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()
        cls.openssl = shutil.which('openssl')

    def setUp(self) -> None:
        self.handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        self.handler._validate_account_settings = lambda *_a, **_k: True
        self.handler._relationship_lookup = MagicMock()

    def _free_port(self) -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(('127.0.0.1', 0))
            return int(sock.getsockname()[1])

    @unittest.skipIf(not shutil.which('openssl'), 'openssl not available')
    def test_self_signed_smtp_starttls_rejected_and_logged(self) -> None:
        port = self._free_port()
        account = _smtp_account(encryption='tls', host='127.0.0.1', port=port)
        self.handler._relationship_lookup.classify_outbound_by_id = MagicMock(
            return_value=_matched_outbound_dto(account)
        )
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
            server = _StartTlsSmtpServer('127.0.0.1', port, cert, key)
            server.start()
            self.assertTrue(server.ready.wait(10.0))
            path = Path(tmp) / 'out.eml'
            path.write_bytes(_outbound_eml())
            policy = MagicMock()
            policy.is_error = False
            policy.is_invalid = False
            rebuild = MagicMock()
            rebuild.success = True
            rebuild.temp_path = Path(tmp) / 'rebuilt.eml'
            rebuild.temp_path.write_bytes(b'rebuilt')
            task = self.mpd.SmtpTask(
                {'id': 1, 'username': 'Test'},
                account,
                [],
                path,
                relationship_id=5,
            )
            try:
                with patch.object(
                    self.mpd, 'validate_single_archive_attachment', return_value=policy
                ), patch.object(
                    self.mpd, 'rebuild_outbound_message', return_value=rebuild
                ), patch.object(
                    self.mpd, 'TEMP_DIR', tmp
                ), self.assertLogs('mail-proxy', level='ERROR') as logs:
                    ok = self.handler.send_via_external_smtp(task)
                self.assertFalse(ok)
                joined = '\n'.join(logs.output)
                self.assertIn('SMTP delivery error', joined)
                self.assertIn('CERTIFICATE_VERIFY_FAILED', joined)
                upper_cmds = [c.upper() for c in server.commands]
                self.assertFalse(any(c.startswith('AUTH') for c in upper_cmds))
                self.assertFalse(any(c.startswith('MAIL FROM') for c in upper_cmds))
                self.assertFalse(any(c.startswith('DATA') for c in upper_cmds))
            finally:
                server.close()
                server.join(timeout=5)


class Sec7SmtpSslPlainUnchangedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def setUp(self) -> None:
        self.handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        self.handler._validate_account_settings = lambda *_a, **_k: True
        self.handler._relationship_lookup = MagicMock()

    def _run_send(self, account: dict, smtp_ctor, smtp_ssl_ctor) -> None:
        self.handler._relationship_lookup.classify_outbound_by_id = MagicMock(
            return_value=_matched_outbound_dto(account)
        )
        fake = MagicMock()
        fake.has_extn.return_value = True
        fake.login = MagicMock()
        fake.mail.return_value = (250, b'ok')
        fake.rcpt.return_value = (250, b'ok')
        fake.docmd.return_value = (354, b'go')
        fake.getreply.return_value = (250, b'done')
        fake.sock = MagicMock()
        smtp_ctor.return_value = fake
        smtp_ssl_ctor.return_value = fake
        patches = _smtp_send_patches(
            self.mpd,
            self.handler,
            smtp_ctor=smtp_ctor,
            smtp_ssl_ctor=smtp_ssl_ctor,
        )
        with tempfile.TemporaryDirectory() as tmp:
            with ExitStack() as stack:
                stack.enter_context(patch.object(self.mpd, 'TEMP_DIR', tmp))
                for p in patches:
                    stack.enter_context(p)
                path = Path(tmp) / 'out.eml'
                path.write_bytes(_outbound_eml())
                task = self.mpd.SmtpTask(
                    {'id': 1, 'username': 'Test'},
                    account,
                    [],
                    path,
                    relationship_id=5,
                )
                self.assertTrue(self.handler.send_via_external_smtp(task))
        return fake

    def test_smtp_ssl_still_uses_smtp_ssl_with_context(self) -> None:
        smtp_ctor = MagicMock()
        smtp_ssl_ctor = MagicMock()
        fake = self._run_send(
            _smtp_account(encryption='ssl', port=465),
            smtp_ctor,
            smtp_ssl_ctor,
        )
        smtp_ctor.assert_not_called()
        smtp_ssl_ctor.assert_called_once()
        _args, kwargs = smtp_ssl_ctor.call_args
        ctx = kwargs.get('context')
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        fake.starttls.assert_not_called()

    def test_smtp_plain_none_does_not_call_starttls(self) -> None:
        smtp_ctor = MagicMock()
        smtp_ssl_ctor = MagicMock()
        fake = self._run_send(
            _smtp_account(encryption='none', port=25),
            smtp_ctor,
            smtp_ssl_ctor,
        )
        smtp_ssl_ctor.assert_not_called()
        smtp_ctor.assert_called_once()
        fake.starttls.assert_not_called()


if __name__ == '__main__':
    unittest.main()